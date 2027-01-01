from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, Integer, select, text
from sqlalchemy.pool import StaticPool
from sqlalchemy.orm import sessionmaker

from app.config import settings
from app.db import get_db, get_db_tx
from app.deps import get_current_user
from app.models import Order, Payment, Product, ProductGrant, WebhookLog
from app.models.chat import Conversation, Message
from app.models.consultation import ConsultationPass, ReadingEntry
from app.routers import consultations, orders, payments, webhooks, membership, products
from app.services import reading_sales as sales


@pytest.fixture
def shop(monkeypatch):
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    monkeypatch.setattr(Order.__table__.c.id, "type", Integer())
    for model in (Product, ProductGrant, Order, Payment, Conversation, Message, ConsultationPass, ReadingEntry, WebhookLog):
        model.__table__.create(engine)
    sessions = sessionmaker(engine)
    with sessions.begin() as db:
        db.execute(text("CREATE TABLE app_config (cfg_key TEXT, value_json TEXT, is_active INT, version INT)"))
        db.execute(text("INSERT INTO app_config VALUES ('reading_first_prompt', :value, 1, 1)"), {"value": '{"content":"test-instructions"}'})
        db.add(Product(code=sales.CODE, name="单问题深度解读", kind="consultation", price_cents=990,
            features={"consultation": {"duration_hours": 24, "reply_limit": 6}}))
        db.add(Conversation(id=1, title="岗位", user_id=1, bazi_chart_snapshot={"four_pillars": {"day": ["甲","午"]}}))
        db.add(Conversation(id=2, title="其他账号", user_id=2))
        db.add(Conversation(id=3, title="无命盘", user_id=1))
    def dependency():
        with sessions.begin() as db:
            yield db
    for key in ("reading_native_approved", "reading_jsapi_approved"):
        monkeypatch.setattr(settings, key, False)
    monkeypatch.setattr(settings, "consultation_enabled", True)
    monkeypatch.setattr(settings, "wechat_pay_mode", "prod")
    app = FastAPI()
    for module in (consultations, payments, orders, webhooks, membership, products):
        app.include_router(module.router)
    def session_only():
        with sessions() as db:
            yield db
    app.dependency_overrides[get_db] = session_only
    app.dependency_overrides[get_db_tx] = dependency
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=1)
    with TestClient(app) as client:
        yield client, sessions
    engine.dispose()


def test_closed_channels_and_legacy_checkout(shop):
    client, sessions = shop
    assert client.get("/consultations/offer").json()["channels"] == []
    assert client.get("/consultations/catalog/products").json() == []
    for endpoint in ("/membership/plans", "/membership/topup-packages", "/products"):
        assert client.get(endpoint).json() == []
    payload = dict(product_code=sales.CODE, conversation_id=1)
    assert client.post("/orders", json=payload).status_code == 410
    assert client.post("/payments/prepay", json={"order_id":1,"channel":"WECHAT_NATIVE"}).status_code == 410
    assert client.post("/payments/wechat/native", json=payload).status_code == 403
    assert client.post("/payments/wechat/jsapi/authorize", json={**payload, "redirect_uri":"https://fateinsight.site/reading/1"}).status_code == 403
    with sessions() as db:
        assert not db.scalar(select(Order))


def test_order_bound_before_payment_and_retry(shop, monkeypatch):
    client, sessions = shop
    monkeypatch.setattr(sales, "channels", lambda: ["native"])
    def fake(db, *, order):
        payment = Payment(order_id=order.id, channel="WECHAT_NATIVE", status="PENDING", pay_url="test")
        db.add(payment)
        db.flush()
        return payment
    monkeypatch.setattr(payments.pay_service, "create_wechat_native_prepay", fake)
    def buy(cid, code=sales.CODE):
        return client.post("/payments/wechat/native", json={"product_code":code, "conversation_id":cid, "expected_price_cents":990})
    assert buy(1, "monthly_3990").status_code == 403
    assert buy(2).status_code == 404
    assert buy(3).status_code == 409
    assert client.get("/consultations/offer").json()["channels"] == ["native"]
    first = buy(1)
    assert first.status_code == 201, first.text
    assert buy(1).json()["order"]["id"] == first.json()["order"]["id"]
    monkeypatch.setattr(webhooks, "PAY_MODE", "prod")
    monkeypatch.setattr(settings, "wechat_pay_mchid", "merchant")
    monkeypatch.setattr(webhooks, "_verify_signature", lambda *_: None)
    monkeypatch.setattr(webhooks, "_decrypt_resource", lambda resource: resource)
    notification = {"event_type":"TRANSACTION.SUCCESS", "resource":{
        "out_trade_no":first.json()["order"]["out_trade_no"], "transaction_id":"test_tx",
        "mchid":"merchant", "amount":{"total":990, "currency":"CNY"}}}
    for _ in range(2):
        assert client.post("/webhooks/wechatpay", json=notification).status_code == 200
    with sessions.begin() as db:
        order = db.scalars(select(Order)).one()
        assert order.status == "PAID"
        reading = db.scalars(select(ConsultationPass)).one()
        assert reading.status == "ACTIVE"
        monkeypatch.setattr('app.chat.utils.load_system_prompt_from_db', lambda: 'configured')
        monkeypatch.setattr('app.chat.utils.build_full_system_prompt', lambda *a, **kw: 'configured')
        monkeypatch.setattr('app.chat.rag.retrieve_kb', lambda *a, **kw: [])
        def prompt():
            return consultations.build_messages(db, db.get(Conversation, 1), "工作", reading.id)
        assert prompt()[-2]["content"] == "test-instructions"
        reading.replies_used = 1
        assert all(m["content"] != "test-instructions" for m in prompt())
        assert (reading.conversation_id, reading.reply_limit, reading.duration_hours) == (1, 6, 24)
    assert buy(1).status_code == 409
    monkeypatch.setattr(sales, "channels", lambda: [])
    assert client.get("/consultations/1").json()["passes"][0]["available"]
    assert client.get("/orders/my").json()[0]["status"] == "PAID"


def test_stale_terms_prevent_sale(shop, monkeypatch):
    client, sessions = shop
    monkeypatch.setattr(sales, "channels", lambda: ["native"])
    with sessions.begin() as db:
        db.scalar(select(Product)).price_cents = 1990
    assert client.get("/consultations/offer").json()["price_cents"] == 1990
    assert client.post("/payments/wechat/native", json={"product_code":sales.CODE, "conversation_id":1, "expected_price_cents":990}).status_code == 409

def test_unverified_notifications_cannot_grant(shop, monkeypatch):
    client, _ = shop
    monkeypatch.setattr(webhooks, "PAY_MODE", "dev")
    monkeypatch.setattr(settings, "allow_simulated_payments", False)
    for path in ("alipay", "wechatpay", "wechatpay/refund"):
        assert client.post("/webhooks/" + path, json={}).status_code == 404

def test_channel_approval_is_separate_from_old_feature_flags(shop, monkeypatch):
    client, _ = shop
    monkeypatch.setattr(sales.wechat_jsapi, "require_config", lambda: "approved-app")
    assert client.get("/consultations/offer").json()["channels"] == []
    monkeypatch.setattr(settings, "reading_jsapi_approved", True)
    assert client.get("/consultations/offer").json()["channels"] == ["jsapi"]
    assert client.post("/payments/wechat/native", json={
        "product_code": sales.CODE, "conversation_id": 1, "expected_price_cents": 990
    }).status_code == 403
    monkeypatch.setattr(settings, "consultation_enabled", False)
    assert client.get("/consultations/offer").json()["channels"] == []


def test_offer_seed_is_repeatable_without_overwriting_price(shop):
    from pathlib import Path
    _, sessions = shop
    sql = (Path(__file__).parents[2] / "scripts/2026-12-19_reading_offer.sql").read_text()
    with sessions.begin() as db:
        db.execute(text("DELETE FROM products"))
        db.execute(text("DELETE FROM app_config"))
        for price in (990, 1290):
            for stmt in sql.split(";"):
                if stmt.strip():
                    db.execute(text(stmt))
            product = db.scalars(select(Product)).one()
            assert product.price_cents == price
            assert sales.listed_product(db) == product
            assert "核心观察" in sales.first_prompt(db)
            product.price_cents = 1290
            db.flush()


@pytest.fixture
def tiers(shop, monkeypatch):
    from pathlib import Path
    from app.models.consultation import ReadingReport
    from app.routers import admin_products
    from app.deps import get_admin_user
    client, sessions = shop
    client.app.include_router(admin_products.router)
    client.app.dependency_overrides[get_admin_user] = lambda: SimpleNamespace(id=10)
    sql = (Path(__file__).parents[2] / "scripts/2026-12-19_reading_tiers.sql").read_text()
    chart = {"four_pillars": {k: ["甲", "午"] for k in ("year", "month", "day", "hour")},
             "dayun": [{"year": 2027}], "name": "private"}
    def seed():
        with sessions.begin() as db:
            for stmt in sql.split(";")[1:]:
                if stmt.strip():
                    db.execute(text(stmt))
    with sessions.begin() as db:
        ReadingReport.__table__.create(db.get_bind())
        db.get(Conversation, 1).bazi_chart_snapshot = chart
        db.get(Conversation, 2).bazi_chart_snapshot = chart
        db.add(Conversation(id=4, title="第二份命盘", user_id=1, bazi_chart_snapshot={"mingpan": chart}))
    seed()
    def fake(db, *, order):
        payment = Payment(order_id=order.id, channel="WECHAT_NATIVE", status="PENDING", pay_url="test")
        db.add(payment)
        db.flush()
        return payment
    monkeypatch.setattr(payments.pay_service, "create_wechat_native_prepay", fake)
    monkeypatch.setattr(webhooks, "PAY_MODE", "prod")
    monkeypatch.setattr(settings, "wechat_pay_mchid", "merchant")
    monkeypatch.setattr(webhooks, "_verify_signature", lambda *_: None)
    monkeypatch.setattr(webhooks, "_decrypt_resource", lambda resource: resource)
    return client, sessions, seed


def test_all_admin_prices_preserved_and_visible_while_closed(tiers, monkeypatch):
    client, sessions, seed = tiers
    items = client.get("/consultations/offer").json()["offers"]
    assert [p["price_cents"] for p in items] == [990, 1690, 1690, 1990, 2990, 3990]
    assert len(client.get("/admin/products").json()) == 7
    for i, p in enumerate(items):
        path = f"/admin/products/{p['product_id']}/price"
        assert client.patch(path, json={"price_cents": 0}).status_code == 422
        assert client.patch(path, json={"price_cents": 500 + i}).status_code == 200
    seed()
    assert [p["price_cents"] for p in client.get("/consultations/offer").json()["offers"]] == list(range(500, 506))
    monkeypatch.setattr(sales, "channels", lambda: ["native"])
    assert len(client.get("/products").json()) == 6
    for item in items:
        assert client.post("/payments/wechat/native", json=dict(product_code=item["code"],
            conversation_id=1, expected_price_cents=item["price_cents"])).status_code == 409


@pytest.mark.parametrize("code", (sales.QUICK, *sales.REPORTS))
def test_tier_delivery(tiers, monkeypatch, code):
    from app.services import reading_reports, refunds
    client, sessions, seed = tiers
    monkeypatch.setattr(sales, "channels", lambda: ["native"])
    with sessions() as db:
        product = db.scalar(select(Product).where(Product.code == code))
        amount, features = product.price_cents, product.features
    def buy():
        return client.post("/payments/wechat/native", json=dict(product_code=code,
            conversation_id=1, expected_price_cents=amount))
    if code == sales.QUICK:
        # Construct the pre-existing order directly, before a late payment notification.
        with sessions.begin() as db:
            product = db.scalar(select(Product).where(Product.code == code))
            existing = payments.order_service._create_order(db, user=SimpleNamespace(id=1), product=product, conversation_id=1)
            payments.pay_service.create_wechat_native_prepay(db, order=existing)
            order = {"id": existing.id, "out_trade_no": existing.out_trade_no}
    else:
        response = buy()
        assert response.status_code == 201, response.text
        order = response.json()["order"]
        assert buy().json()["order"]["id"] == order["id"]
    oid = order["id"]
    url = f"/consultations/reports/{oid}"
    assert client.get(url).status_code == 404
    notification = {"event_type":"TRANSACTION.SUCCESS", "resource":{
        "out_trade_no":order["out_trade_no"], "transaction_id":"test_tx",
        "mchid":"merchant", "amount":{"total":amount, "currency":"CNY"}}}
    for _ in range(2):
        assert client.post("/webhooks/wechatpay", json=notification).status_code == 200
    assert buy().status_code == (410 if code == sales.QUICK else 409)
    if code == sales.QUICK:
        assert client.get("/consultations/1").json()["passes"][0]["remaining"] == 3
        from app.models.consultation import ConsultationRequest
        from app.services import consultation_passes as passes
        with sessions.begin() as db:
            assert "简明解读" in sales.first_prompt(db, code)
            ConsultationRequest.__table__.create(db.get_bind(), checkfirst=True)
            reading = db.scalars(select(ConsultationPass)).one()
            assert (reading.duration_hours, reading.reply_limit) == (24, 3)
            request = passes.reserve(db, 1, 1, reading.id, "old-first", "换工作？")
            assert passes.finish(db, request.id, "已保存的简答")
            assert passes.finish(db, request.id, "不重复扣次")
        assert client.get("/consultations/1").json()["passes"][0]["remaining"] == 2
        with sessions.begin() as db:
            assert refunds.finalize_successful_refund(db, refund=SimpleNamespace(order_id=oid, order=db.get(Order, oid), status="SUCCESS"))
        with sessions.begin() as db:
            reading = db.scalars(select(ConsultationPass)).one()
            assert reading.status == "REVOKED"
            with pytest.raises(passes.ReadingError):
                passes.reserve(db, 1, 1, reading.id, "old-after", "追问")
        return
    assert client.get("/consultations/1").json()["passes"] == []
    assert client.get("/consultations/reports/my/list").json()[0]["code"] == code
    body = {}
    if code == sales.PAIR:
        assert [p["id"] for p in client.get(url).json()["partners"]] == [4]
        assert client.post(url, json={"partner_id": 4}).status_code == 422
        assert client.post(url, json={"partner_id": 2, "consent": True}).status_code == 404
        body = {"partner_id": 4, "consent": True}
    calls = []
    def provider(messages, **kwargs):
        calls.append(messages)
        sections = features["sections"]
        if len(calls) == 1:
            sections = [s for s in sections if s != '12月'] if code == "REPORT_YEAR_2027" else sections[:-1]
        return "\n".join("### " + s + "\n" + "具体分析" * 25 for s in sections)
    monkeypatch.setattr(reading_reports, "call_deepseek", provider)
    if code == sales.PAIR:
        assert client.post(url, json=body).status_code == 200
    else:
        from app.services.report_worker import run_one
        assert client.post(url, json=body).json()["status"] == "RUNNING"
        assert run_one(sessions)
        assert not run_one(sessions)
    assert client.get(url).json()["status"] == "RETRY"
    assert client.post(url, json=body).status_code == 200
    assert client.get(url).json()["status"] == "READY"
    assert client.post(url, json=body).json()["status"] == "READY"
    assert len(calls) == 2 and "private" not in str(calls)
    assert ("乙" in calls[0][1]["content"]) == (code == sales.PAIR)
    client.app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=2)
    assert client.get(url).status_code == 404
    client.app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=1)
    with sessions.begin() as db:
        refund = SimpleNamespace(order=db.get(Order, oid), status="SUCCESS")
        assert refunds.finalize_successful_refund(db, refund=refund)
    assert client.get(url).status_code == 404


TRIAL_URL = "/consultations/admin/trials"


@pytest.fixture
def trials(tiers, monkeypatch):
    from app.deps import get_admin_user
    from app.models.consultation import ConsultationRequest
    client, sessions, _ = tiers
    # Exercise the real admin dependency and switch roles between requests.
    del client.app.dependency_overrides[get_admin_user]
    user = SimpleNamespace(id=1, is_admin=True)
    client.app.dependency_overrides[get_current_user] = lambda: user
    monkeypatch.setattr(settings, "app_env", "stage")
    monkeypatch.setattr(settings, "reading_admin_trials", True)
    monkeypatch.setattr(settings, "database_url", "mysql+pymysql://localhost/fate_stage")
    with sessions() as db:
        ConsultationRequest.__table__.create(db.get_bind())
    return client, sessions, user


def test_stage_only_and_admin_only(trials, monkeypatch):
    client, sessions, user = trials
    body = {"conversation_id": 1, "product_code": sales.CODE}
    assert client.post(TRIAL_URL, json={**body, "product_code": sales.QUICK}).status_code == 410
    assert client.get(TRIAL_URL).status_code == 200
    assert client.post(TRIAL_URL, json={**body, "conversation_id": 2}).status_code == 404
    assert client.post(TRIAL_URL, json={**body, "conversation_id": 3}).status_code == 409
    assert client.post(TRIAL_URL, json={**body, "product_code": "subscription"}).status_code == 422
    for key, value in (("app_env", "production"), ("app_env", "development"),
                       ("reading_admin_trials", False), ("consultation_enabled", False),
                       ("database_url", "mysql+pymysql://localhost/fate")):
        with monkeypatch.context() as ctx:
            ctx.setattr(settings, key, value)
            assert client.get(TRIAL_URL).status_code == 404
            assert client.post(TRIAL_URL, json=body).status_code == 404
            assert client.post(TRIAL_URL + "/repair-deep").status_code == 404
    user.is_admin = False
    assert client.get(TRIAL_URL).status_code == 403
    assert client.post(TRIAL_URL, json=body).status_code == 403
    assert client.post(TRIAL_URL + "/repair-deep").status_code == 403
    with sessions() as db:
        assert not db.scalar(select(Order))


def test_stage_repair_deep(trials):
    client, sessions, _ = trials
    with sessions.begin() as db:
        db.execute(text("DELETE FROM products WHERE code='READING_24H_V1'"))
    assert client.get(TRIAL_URL).json()["deep_error"]
    assert len(client.get("/consultations/offer").json()["offers"]) == 5
    assert client.post(TRIAL_URL + "/repair-deep").status_code == 200
    assert len(client.get("/consultations/offer").json()["offers"]) == 6
    with sessions.begin() as db:
        product = sales.listed_product(db)
        assert product.price_cents == 990
        product.price_cents = 1290
        product.features = {"consultation": {"reply_limit": 5}, "other": True}
    for _ in range(2):
        assert client.post(TRIAL_URL + "/repair-deep").status_code == 200
    with sessions() as db:
        product = sales.listed_product(db)
        assert product.price_cents == 1290 and product.features["other"]


def test_stage_experience_all_products(trials, monkeypatch):
    from app.services import reading_reports
    from app.models.consultation import ConsultationRequest
    client, sessions, user = trials
    assert {r["id"] for r in client.get(TRIAL_URL).json()["records"]} == {1, 4}
    monkeypatch.setattr(consultations, "SessionLocal", sessions)
    monkeypatch.setattr("app.chat.utils.load_system_prompt_from_db", lambda: "configured")
    monkeypatch.setattr("app.chat.utils.build_full_system_prompt", lambda *a, **kw: "configured")
    monkeypatch.setattr("app.chat.rag.retrieve_kb", lambda *a, **kw: [])
    calls = []
    def stream(messages, **kwargs):
        calls.append(messages)
        yield "这是已保存的回答。"
    monkeypatch.setattr("app.chat.deepseek_client.call_deepseek_stream", stream)
    for code in sales.SELLABLE_CODES:
        body = {"conversation_id": 1, "product_code": code, "amount_cents": 999, "user_id": 2}
        response = client.post(TRIAL_URL, json=body)
        assert response.status_code == 200, response.text
        item = response.json()
        assert client.post(TRIAL_URL, json=body).json() == item
        assert client.get(f"/orders/{item['order_id']}").status_code == 404
        if code in sales.QUESTIONS:
            request = dict(pass_id=item["pass_id"], message="请帮我分析职业方向", request_key="trial_" + code)
            user.is_admin = False
            assert client.post("/consultations/1/messages", json=request).status_code == 403
            user.is_admin = True
            reply = client.post("/consultations/1/messages", json=request)
            assert "[DONE]" in reply.text, reply.text
            expected = "简明解读" if code == sales.QUICK else "test-instructions"
            assert any(m["role"] == "system" and expected in m["content"] for m in calls[-1])
            assert "[DONE]" in client.post("/consultations/1/messages", json=request).text
            continue
        path = f"/consultations/reports/{item['order_id']}"
        with sessions() as db:
            sections = sales.listed_product(db, code).features["sections"]
        def provider(messages, **kwargs):
            calls.append(messages)
            return "\n".join("### " + s + "\n" + "根据命盘进行具体分析。" * 10 for s in sections)
        monkeypatch.setattr(reading_reports, "call_deepseek", provider)
        data = {}
        if code == sales.PAIR:
            assert client.post(path, json={}).status_code == 422
            data = {"partner_id": 4, "consent": True}
        assert client.post(path, json=data).status_code == 200
        assert client.get(path).json()["status"] == "READY"
        assert client.post(path, json=data).json()["status"] == "READY"
        user.is_admin = False
        assert client.get(path).status_code == 404
        assert client.post(path, json=data).status_code == 404
        user.is_admin = True
    assert len(calls) == 6
    assert sorted(p["remaining"] for p in client.get("/consultations/1").json()["passes"]) == [5]
    assert len(client.get("/consultations/reports/my/list").json()) == 5
    assert client.get("/orders/my").json() == []
    with sessions() as db:
        assert [(o.status, o.amount_cents) for o in db.scalars(select(Order))] == [("PREVIEW", 0)] * 6
        assert not db.scalar(select(Payment))
        assert len(db.scalars(select(ConsultationRequest)).all()) == 1
    user.is_admin = False
    assert not client.get("/consultations/reports/my/list").json()
    assert not client.get("/consultations/1").json()["passes"]


def test_stage_acceptance_cli(trials, monkeypatch, tmp_path):
    from scripts import check_stage_readings as verifier
    from app.services import reading_reports
    from app.chat import rag
    import sys
    _, sessions, _ = trials
    monkeypatch.setattr(verifier, "SessionLocal", sessions)
    monkeypatch.setattr(sys, "argv", ["check_stage_readings.py"])
    assert verifier.main() == 0
    monkeypatch.setattr(verifier.tempfile, "mkdtemp", lambda **kw: str(tmp_path))
    monkeypatch.setattr(verifier.utils, "load_system_prompt_from_db", lambda: "test")
    monkeypatch.setattr(rag, "retrieve_kb", lambda *a, **kw: [])
    monkeypatch.setattr(verifier.deepseek_client, "call_deepseek_stream", lambda messages, **kw: [
        "建议" * 40 if "简明解读" in messages[1]["content"] else "### 核心观察\n### 分析依据\n### 现实建议"])
    def mock_report(prompt, data):
        with sessions() as db:
            product = next(sales.listed_product(db, c) for c in sales.REPORTS if sales.first_prompt(db, c) == prompt)
            return "\n".join("### " + s + "\n" + "依据" * 42 for s in product.features["sections"])
    monkeypatch.setattr(reading_reports, "request_report", mock_report)
    monkeypatch.setattr(settings, "deepseek_api_key", "fixture")
    monkeypatch.setattr(sys, "argv", ["check_stage_readings.py", "--live"])
    assert verifier.main() == 0
    assert len(list(tmp_path.glob("*.md"))) == 6
    with sessions() as db:
        assert not db.scalar(select(Order))


ENTRY = "/consultations/entry/prepare"
BIRTH = dict(kind="birth", birth=dict(gender="female", calendar_type="solar",
             birth_date="1990-05-18", birth_time="14:20", birth_location="上海"))


def test_new_reading_sources_without_history(trials, monkeypatch):
    monkeypatch.setattr("app.utils.geo_amap.geocode_city", lambda _: {"lng": 121.47})
    from app.models.liuyao import LiuyaoHexagram
    from app.models.profile import UserProfile
    client, sessions, user = trials
    monkeypatch.setattr(LiuyaoHexagram.__table__.c.id, "type", Integer())
    with sessions.begin() as db:
        LiuyaoHexagram.__table__.create(db.get_bind())
        UserProfile.__table__.create(db.get_bind())
    user.id = 9
    assert client.get("/consultations/entry/options").json() == {"profile": None, "records": []}
    for item in client.get("/consultations/offer").json()["offers"]:
        code = item["code"]
        body = dict(trial=True, source=BIRTH, code=code, price_cents=item["price_cents"])
        if code in sales.QUESTIONS:
            body.update(question="适合转岗吗？")
        if code == sales.CODE:
            body.update(source=dict(kind="liuyao"))
        if code == sales.PAIR:
            body.update(partner=dict(kind="birth", birth={**BIRTH["birth"], "birth_date":"1992-10-01"}))
            assert client.post(ENTRY, json=body).status_code == 422
            body.update(consent=True)
        response = client.post(ENTRY, json=body)
        assert response.status_code == 200, response.text
        data = response.json()
        assert bool(data["partner_id"]) == (code == sales.PAIR)
        with sessions() as db:
            row = db.get(Conversation, data["conversation_id"])
            assert row.user_id == 9 and bool(row.liuyao_hexagram_id) == (code == sales.CODE)
            assert db.get(Order, data["trial_order"]).status == "PREVIEW"
    assert len(client.get("/consultations/entry/options").json()["records"]) == 7
    with sessions() as db:
        assert not db.scalar(select(Payment))
        assert not db.scalar(select(UserProfile))


def test_entry_permissions_and_rollback(trials, monkeypatch):
    monkeypatch.setattr("app.utils.geo_amap.geocode_city", lambda _: {"lng": 121.47})
    client, sessions, user = trials
    body = dict(trial=True, source=BIRTH, code=sales.PAIR, price_cents=1990, consent=True,
                partner=dict(kind="history", id=2))
    assert client.post(ENTRY, json=body).status_code == 404
    with sessions() as db:
        assert len(db.scalars(select(Conversation)).all()) == 4
    body["partner"]["id"] = 4
    user.is_admin = False
    assert client.post(ENTRY, json=body).status_code == 404
    body.update(trial=False, channel="native")
    assert client.post(ENTRY, json=body).status_code == 403
    monkeypatch.setattr(sales, "channels", lambda: ["native"])
    body.update(source=dict(kind="history", id=1))
    prepared = client.post(ENTRY, json=body).json()
    assert len(prepared.pop("entry_id")) == 32
    assert prepared == {"conversation_id": 1, "partner_id": 4}
    with sessions() as db:
        assert not db.scalar(select(Order))


def test_entry_uses_own_profile_snapshot(trials):
    from datetime import date, time
    from app.models.profile import UserProfile
    client, sessions, user = trials
    with sessions.begin() as db:
        UserProfile.__table__.create(db.get_bind())
        chart = db.get(Conversation, 1).bazi_chart_snapshot
        db.add(UserProfile(id=55, user_id=user.id, gender="male", calendar_type="solar",
                           birth_date=date(1990, 1, 2), birth_time=time(13, 10),
                           birth_location="南京", bazi_chart=chart))
    options = client.get("/consultations/entry/options").json()
    assert options["profile"]["birth_location"] == "南京"
    assert "bazi_chart" not in options["profile"]
    assert 2 not in [item["id"] for item in options["records"]]
    body = dict(trial=True, source=dict(kind="profile", id=56), code=sales.CODE, price_cents=990, question="转岗？")
    assert client.post(ENTRY, json=body).status_code == 409
    body["source"]["id"] = 55
    cid = client.post(ENTRY, json=body).json()["conversation_id"]
    with sessions() as db:
        assert db.get(Conversation, cid).bazi_chart_snapshot == chart
        assert db.get(UserProfile, 55).birth_location == "南京"


def test_quick_is_blocked_on_stale_catalog_and_all_checkout_routes(tiers, monkeypatch):
    client, sessions, _ = tiers
    monkeypatch.setattr(sales, "channels", lambda: ["native", "jsapi"])
    with sessions.begin() as db:
        db.scalar(select(Product).where(Product.code == sales.QUICK)).active = True
    assert client.get("/products/" + sales.QUICK).status_code == 410
    assert all(p["code"] != sales.QUICK for p in client.get("/consultations/offer").json()["offers"])
    body = dict(product_code=sales.QUICK, conversation_id=1, expected_price_cents=390)
    for url in ("/payments/wechat/native", "/payments/wechat/jsapi/authorize"):
        res = client.post(url, json={**body, "redirect_uri": "https://fateinsight.site/reading/1"})
        assert res.status_code == 410 and res.headers["X-Error-Code"] == "PRODUCT_RETIRED"
    assert client.post(ENTRY, json=dict(code=sales.QUICK, source=BIRTH, question="换工作", price_cents=390, channel="native")).status_code == 410
    with sessions() as db:
        assert not db.scalar(select(Order))


@pytest.mark.parametrize("channel,method", [("alipay_pc", "alipay.trade.page.pay"), ("alipay_h5", "alipay.trade.wap.pay")])
@pytest.mark.parametrize("report", [False, True])
def test_alipay_checkout_and_notification(tiers, monkeypatch, tmp_path, channel, method, report):
    import base64
    import json
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding, rsa

    client, sessions, _ = tiers
    merchant = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    provider = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private = tmp_path / "merchant.pem"
    public = tmp_path / "alipay.pem"
    private.write_bytes(merchant.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                               serialization.NoEncryption()))
    public.write_bytes(provider.public_key().public_bytes(serialization.Encoding.PEM,
                                                           serialization.PublicFormat.SubjectPublicKeyInfo))
    for key, value in dict(alipay_app_id="123", alipay_seller_id="456",
                           alipay_notify_url="https://example.com/api/webhooks/alipay",
                           alipay_site_origin="https://example.com", alipay_private_key_path=str(private),
                           alipay_public_key_path=str(public)).items():
        monkeypatch.setattr(settings, key, value)
    assert client.get("/consultations/offer").json()["channels"] == []
    monkeypatch.setattr(settings, channel + "_approved", True)
    assert client.get("/consultations/offer").json()["channels"] == [channel]
    code, price, amount = (sales.REPORTS[0], 1690, "16.90") if report else (sales.CODE, 990, "9.90")
    result = client.post(ENTRY, json=dict(code=code, channel=channel, price_cents=price,
                         source=dict(kind="history", id=1), question="" if report else "近期转岗？"))
    assert result.status_code == 200, result.text
    body = dict(product_code=code, expected_price_cents=price, conversation_id=1, entry_id=result.json()["entry_id"])
    path = "/payments/alipay/" + channel
    assert client.post(path, json={**body, "expected_price_cents": 1}).status_code == 409
    assert client.post(path, json={**body, "conversation_id": 2}).status_code == 404
    response = client.post(path, json=body)
    assert response.status_code == 201, response.text
    fields = response.json()["fields"]
    assert fields["method"] == method
    signature = base64.b64decode(fields.pop("sign"))
    def encode(values):
        return "&".join(k + "=" + values[k] for k in sorted(values)).encode()
    merchant.public_key().verify(signature, encode(fields), padding.PKCS1v15(), hashes.SHA256())
    biz = json.loads(fields["biz_content"])
    assert biz["total_amount"] == amount
    assert client.post(path, json=body).json()["order_id"] == response.json()["order_id"]
    notice = dict(app_id="123", seller_id="456", trade_status="TRADE_SUCCESS",
                  total_amount=amount, trade_no="20270101001", out_trade_no=biz["out_trade_no"])
    def notify(**updates):
        data = {**notice, **updates}
        sign = provider.sign(encode(data), padding.PKCS1v15(), hashes.SHA256())
        return client.post("/webhooks/alipay", data=dict(**data, sign_type="RSA2", sign=base64.b64encode(sign).decode()))
    assert client.post("/webhooks/alipay", data=notice).status_code == 400
    for key in ["seller_id", "app_id", "total_amount", "out_trade_no"]:
        assert notify(**{key:"1"}).status_code == 400
    assert notify(trade_status="WAIT_BUYER_PAY").text == "success"
    with sessions() as db:
        assert db.scalars(select(Order)).one().status == "CREATED"
    monkeypatch.setattr(settings, channel + "_approved", False)
    assert notify().text == notify().text == "success"
    assert notify(trade_no="100").status_code == 400
    with sessions() as db:
        assert db.scalars(select(Order)).one().status == "PAID"
        if report:
            from app.models.consultation import ReadingReport
            from app.services.reading_reports import QUEUED
            assert db.scalars(select(ReadingReport)).one().token == QUEUED
        else:
            assert db.scalars(select(ConsultationPass)).one().status == "ACTIVE"

def test_stage_simulated_payment_auto_generates_once(trials, monkeypatch):
    from app.services import reading_reports, report_worker
    client, sessions, user = trials
    body = dict(code=sales.REPORTS[0], trial=True, simulated_method="alipay", price_cents=1690,
                source=dict(kind="history", id=1), focus="转岗")
    assert client.post(ENTRY, json={**body, "trial": False}).status_code == 422
    user.is_admin = False
    assert client.post(ENTRY, json=body).status_code == 404
    user.is_admin = True
    monkeypatch.setattr(settings, "app_env", "production")
    assert client.post(ENTRY, json=body).status_code == 404
    monkeypatch.setattr(settings, "app_env", "stage")
    oid = client.post(ENTRY, json=body).json()["trial_order"]
    url = f"/consultations/reports/{oid}"
    assert client.get(url).json()["status"] == "RUNNING"
    calls = []
    def provider(messages, **kwargs):
        calls.append(messages)
        with sessions() as db:
            sections = db.get(Order, oid).product.features["sections"]
        return "\n".join("### " + s + "\n" + "具体分析" * 25 for s in sections)
    monkeypatch.setattr(reading_reports, "call_deepseek", provider)
    assert report_worker.run_one(sessions)
    assert client.get(url).json()["status"] == "READY"
    assert client.post(ENTRY, json=body).json()["trial_order"] == oid
    assert not report_worker.run_one(sessions)
    assert len(calls) == 1
    with sessions() as db:
        assert db.get(Order, oid).status == "PREVIEW"
        assert not db.scalar(select(Payment))
