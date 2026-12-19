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
from app.models.consultation import ConsultationPass
from app.routers import consultations, orders, payments, webhooks, membership, products
from app.services import reading_sales as sales


@pytest.fixture
def shop(monkeypatch):
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    monkeypatch.setattr(Order.__table__.c.id, "type", Integer())
    for model in (Product, ProductGrant, Order, Payment, Conversation, Message, ConsultationPass, WebhookLog):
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
    assert [p["price_cents"] for p in items] == [390, 990, 1690, 1690, 1990, 2990, 3990]
    assert len(client.get("/admin/products").json()) == 7
    for i, p in enumerate(items):
        path = f"/admin/products/{p['product_id']}/price"
        assert client.patch(path, json={"price_cents": 0}).status_code == 422
        assert client.patch(path, json={"price_cents": 500 + i}).status_code == 200
    seed()
    assert [p["price_cents"] for p in client.get("/consultations/offer").json()["offers"]] == list(range(500, 507))
    monkeypatch.setattr(sales, "channels", lambda: ["native"])
    assert len(client.get("/products").json()) == 7
    for item in items:
        assert client.post("/payments/wechat/native", json=dict(product_code=item["code"],
            conversation_id=1, expected_price_cents=item["price_cents"])).status_code == 409


@pytest.mark.parametrize("code", (sales.QUICK, *sales.REPORTS))
def test_tier_delivery(tiers, monkeypatch, code):
    from app.services import reading_reports, refunds
    client, sessions, seed = tiers
    monkeypatch.setattr(sales, "channels", lambda: ["native"])
    with sessions() as db:
        product = sales.listed_product(db, code)
        amount, features = product.price_cents, product.features
    def buy():
        return client.post("/payments/wechat/native", json=dict(product_code=code,
            conversation_id=1, expected_price_cents=amount))
    response = buy()
    assert response.status_code == 201, response.text
    order = response.json()["order"]
    oid = order["id"]
    assert buy().json()["order"]["id"] == oid
    url = f"/consultations/reports/{oid}"
    assert client.get(url).status_code == 404
    notification = {"event_type":"TRANSACTION.SUCCESS", "resource":{
        "out_trade_no":order["out_trade_no"], "transaction_id":"test_tx",
        "mchid":"merchant", "amount":{"total":amount, "currency":"CNY"}}}
    for _ in range(2):
        assert client.post("/webhooks/wechatpay", json=notification).status_code == 200
    assert buy().status_code == 409
    if code == sales.QUICK:
        assert client.get("/consultations/1").json()["passes"][0]["remaining"] == 3
        with sessions() as db:
            assert "简明解读" in sales.first_prompt(db, code)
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
    assert client.post(url, json=body).status_code == 200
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
