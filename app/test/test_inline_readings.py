from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.chat import utils
from app.models import Conversation, Order, Product
from app.models.chat import Message
from app.models.consultation import ConsultationRequest, ReadingEntry
from app.routers.consultations import build_messages
from app.services import consultation_passes, reading_entry, reading_evidence, reading_history
from app.services import reading_sales as sales, refunds
from app.test.test_reading_sales import shop, tiers, ENTRY

NATIVE = "/payments/wechat/native"


@pytest.fixture
def store(tiers, monkeypatch):
    client, sessions, _ = tiers
    monkeypatch.setattr(sales, "channels", lambda: ["native"])
    with sessions.begin() as db:
        ConsultationRequest.__table__.create(db.get_bind())
    return client, sessions


def prepare(store, code=sales.CODE, **extra):
    client, sessions = store
    with sessions() as db:
        price = db.scalar(select(Product.price_cents).where(Product.code == code))
    body = dict(code=code, price_cents=price, source=dict(kind="history", id=1), channel="native", **extra)
    result = client.post(ENTRY, json=body)
    assert result.status_code == 200, result.text
    return dict(product_code=code, conversation_id=1, expected_price_cents=price, entry_id=result.json()["entry_id"])


def paid(client, payload):
    result = client.post(NATIVE, json=payload)
    assert result.status_code == 201, result.text
    order = result.json()["order"]
    notification = {"event_type": "TRANSACTION.SUCCESS", "resource": {
        "out_trade_no": order["out_trade_no"], "transaction_id": "test_tx",
        "mchid": "merchant", "amount": {"total": payload["expected_price_cents"], "currency": "CNY"}}}
    assert client.post("/webhooks/wechatpay", json=notification).status_code == 200
    return order["id"]


def test_order_version_owner_and_expiration(store):
    client, sessions = store
    first = prepare(store, question="原题")
    second = prepare(store, question="另一题")
    with sessions.begin() as db:
        item = db.get(ReadingEntry, second["entry_id"])
        item.expires_at = datetime.utcnow() - timedelta(minutes=1)
    assert client.post(NATIVE, json=second).status_code == 409
    assert client.post(NATIVE, json={**first, "conversation_id": 4}).status_code == 409
    with sessions.begin() as db:
        assert reading_entry.cleanup(db) == 1
        assert not db.scalar(select(Order))
        with pytest.raises(HTTPException) as error:
            reading_entry.checkout_entry(db, 2, 1, sales.CODE, 990, first["entry_id"])
        assert error.value.status_code == 409
    other = prepare(store, question="换了一题")
    assert client.post(NATIVE, json=first).status_code == 201
    assert client.post(NATIVE, json=other).status_code == 409
    assert client.post(NATIVE, json={**first, "entry_id": None}).status_code == 409
    pending = client.get("/consultations/1").json()["pending"][0]
    assert pending["entry_id"] == first["entry_id"] and pending["question"] == "原题"
    with sessions.begin() as db:
        db.get(Order, pending["order_id"]).created_at -= timedelta(hours=1)
    assert client.post(NATIVE, json=other).status_code == 409
    oid = paid(client, first)
    assert oid == pending["order_id"] and not client.get("/consultations/1").json()["pending"]
    with sessions.begin() as db:
        assert reading_entry.cleanup(db, now=datetime.utcnow()+timedelta(days=1)) == 1
        assert reading_entry.for_order(db, 1, oid).question == "原题"


def test_paid_context_survives_reload_and_excludes_other_chat(store, monkeypatch):
    client, sessions = store
    oid = paid(client, prepare(store, question="要换工作吗", background="希望自己带团队"))
    status = client.get("/consultations/1").json()
    item = status["passes"][0]
    assert (item["question_source"], item["question"], item["remaining"]) == ("entry", "要换工作吗", 6)
    assert client.get("/consultations/passes/my").json() == [{k: v for k, v in item.items() if k != "background"}]
    monkeypatch.setattr(utils, "load_system_prompt_from_db", lambda: "")
    monkeypatch.setattr(utils, "build_full_system_prompt", lambda *a, **kw: "chart")
    monkeypatch.setattr(reading_evidence, "passages", lambda *a: [])
    with sessions.begin() as db:
        pid = item["id"]
        job = consultation_passes.reserve(db, 1, 1, pid, "edited-first", "接受新岗位吗")
        assert consultation_passes.finish(db, job.id, "先核实决策权")
        db.add(Message(conversation_id=1, user_id=1, role="user", content="无关的日常问题"))
        db.flush()
        labels = reading_history.paid_messages(db, 1, 1)
        assert len(labels) == 2 and set(labels.values()) == {pid}
        messages = build_messages(db, db.get(Conversation, 1), "还有什么要确认", pid)
        assert "无关的日常问题" not in str(messages)
        assert all(t in str(messages) for t in ("希望自己带团队", "接受新岗位吗", "先核实决策权"))
        assert db.info["paid_caller"] == sales.CODE
    result = client.get("/consultations/1").json()["passes"][0]
    assert (result["question"], result["remaining"], result["question_source"]) == ("接受新岗位吗", 5, "first_message")
    with sessions.begin() as db:
        assert refunds.finalize_successful_refund(db, refund=SimpleNamespace(order_id=oid, order=db.get(Order, oid), status="SUCCESS"))
    assert client.get("/consultations/passes/my").json() == []
    assert not client.get("/consultations/1").json()["passes"][0]["available"]


@pytest.mark.parametrize("code", sales.REPORTS)
def test_report_from_original_chat(store, code, monkeypatch):
    from app.services import reading_reports, report_worker
    client, sessions = store
    pair = {"partner": {"kind": "history", "id": 4}, "consent": True} if code == sales.PAIR else {}
    oid = paid(client, prepare(store, code, focus="需要关注的方向", **pair))
    data = client.get("/consultations/1").json()
    assert not data["passes"] and data["reports"][0]["order_id"] == oid
    detail = client.get(f"/consultations/reports/{oid}").json()
    assert detail["status"] == "RUNNING"
    calls = []
    def compose(code, config, data, sections, focus, heartbeat):
        calls.append((set(data), focus))
        heartbeat()
        return "完整报告"
    monkeypatch.setattr(reading_reports, "compose", compose)
    assert report_worker.run_one(sessions)
    assert not report_worker.run_one(sessions)
    assert calls == [({"甲", "乙"} if pair else {"甲"}, "需要关注的方向")]
    assert client.get(f"/consultations/reports/{oid}").json()["body"] == "完整报告"



def test_service_metrics_do_not_invent_missing_costs(store):
    from app.models.api_call_log import ApiCallLog
    from app.models.chat_turn_request import ChatTurnRequest
    from app.models.consultation import ReadingReport
    from scripts.reading_metrics import collect
    client, sessions = store
    oid = paid(client, prepare(store, sales.REPORTS[0]))
    with sessions.begin() as db:
        ApiCallLog.__table__.create(db.get_bind())
        ChatTurnRequest.__table__.create(db.get_bind())
        db.add(ApiCallLog(id=1, model="sample", caller="paid_" + sales.REPORTS[0], prompt_tokens=10,
                          prompt_cache_hit_tokens=4, prompt_cache_miss_tokens=6, completion_tokens=8, attempt=1))
        db.add(ApiCallLog(id=2, model="unknown", caller="chat_send"))
        report = db.get(ReadingReport, oid)
        report.attempts = 2
        report.body = "complete"
        report.started_at = datetime.utcnow()
        data = collect(db, datetime.utcnow()-timedelta(days=1), {"sample": {"hit": 1, "miss": 2, "output": 3}})
        amounts = {row["model"]: row["estimated_cny"] for row in data["calls"]}
        assert amounts == {"sample": "0.00004", "unknown": None}
        assert data["delivery"] == [dict(service=sales.REPORTS[0], reports=1, saved=1,
                                          save_fraction=1, retried_fraction=1)]


def test_legacy_title_is_labeled_and_deletion_preserves_independent_report(store):
    client, sessions = store
    report_id = paid(client, prepare(store, sales.REPORTS[0], focus="沟通"))
    paid(client, dict(product_code=sales.CODE, conversation_id=1, expected_price_cents=990))
    item = client.get("/consultations/1").json()["passes"][0]
    assert (item["question_source"], item["question"]) == ("title", "岗位")
    with sessions.begin() as db:
        consultation_passes.erase_conversation(db, 1)
        db.delete(db.get(Conversation, 1))
    assert client.get("/consultations/passes/my").json() == []
    assert client.get(f"/consultations/reports/{report_id}").json()["status"] == "RUNNING"
    with sessions() as db:
        assert reading_entry.for_order(db, 1, report_id).focus == "沟通"


def test_report_queue_skips_refunded_order(store, monkeypatch):
    from app.services import reading_reports, report_worker
    client, sessions = store
    oid = paid(client, prepare(store, sales.REPORTS[0]))
    with sessions.begin() as db:
        db.get(Order, oid).status = "REFUNDED"
    monkeypatch.setattr(reading_reports, "generate", lambda *args: pytest.fail("refunded report dispatched"))
    assert not report_worker.run_one(sessions)
    assert client.get(f"/consultations/reports/{oid}").status_code == 404


def test_auto_report_missing_template_allows_manual_retry(store, monkeypatch):
    from app.services import reading_reports, report_worker
    client, sessions = store
    oid = paid(client, prepare(store, sales.REPORTS[0], focus="转岗"))
    with monkeypatch.context() as patch:
        patch.setattr(reading_reports.reading_prompts, "current", lambda *_: (1, {}))
        assert report_worker.run_one(sessions)
        assert not report_worker.run_one(sessions)
    url = f"/consultations/reports/{oid}"
    detail = client.get(url).json()
    assert detail["status"] == "RETRY" and detail["focus"] == "转岗"
    monkeypatch.setattr(reading_reports, "compose", lambda *args: "重试完成")
    assert client.post(url, json={}).status_code == 200
    assert client.get(url).json()["body"] == "重试完成"
