import json
import random
import re

import pytest
from sqlalchemy import text

from app.routers import admin, consultations
from app.models import Conversation
from app.models.consultation import ConsultationPass
from app.services import reading_sales as sales, reading_prompts as templates, reading_reports as reports
from app.services import reading_evidence as evidence
from app.test.test_reading_sales import shop, tiers, trials, TRIAL_URL  # noqa: F401


@pytest.fixture
def configured(trials):
    client, sessions, user = trials
    client.app.include_router(admin.router)
    with sessions.begin() as db:
        for col in ("comment TEXT", "editor_id INTEGER", "updated_at DATETIME"):
            db.execute(text("ALTER TABLE app_config ADD COLUMN " + col))
        db.execute(text("CREATE TABLE app_config_revisions (cfg_key TEXT, version INTEGER, value_json TEXT,"
                        " created_at DATETIME DEFAULT CURRENT_TIMESTAMP, editor_id INTEGER, comment TEXT,"
                        " UNIQUE(cfg_key,version))"))
        db.execute(text("DELETE FROM app_config WHERE cfg_key='reading_first_prompt'"))
        for statement in (templates.ROOT / "2026-12-19_reading_offer.sql").read_text().split(";"):
            if statement.strip():
                db.execute(text(statement))
        assert set(templates.upgrade(db).values()) == {"可升级"}
        assert set(templates.upgrade(db, True).values()) == {"已发布 v2"}
        assert set(templates.upgrade(db, True).values()) == {"已启用新版"}
    return trials


def test_prompt_versions_and_permissions(configured, monkeypatch):
    client, sessions, user = configured
    path = "/admin/reading-prompts/" + sales.QUICK
    data = client.get(path).json()
    assert data["version"] == 2 and data["current"]["followup"]
    payload = dict(data["current"], content="新版简答", expected_version=2)
    assert client.post(path, json={**payload, "content": " "}).status_code == 422
    assert client.post(path, json=payload).json()["version"] == 3
    assert client.post(path, json=payload).status_code == 409
    assert client.get(path).json()["revisions"][0]["editor_id"] == user.id
    with sessions() as db:
        assert sales.first_prompt(db, sales.QUICK) == "新版简答"
    assert client.post(path+"/restore/1?expected_version=3").json()["version"] == 4
    assert "edition" not in client.get(path).json()["current"]
    assert client.post(path+"/restore/3?expected_version=4").json()["version"] == 5
    assert client.get(path).json()["current"]["content"] == "新版简答"
    assert client.get("/admin/reading-prompts/system_prompt").status_code == 404
    monkeypatch.setattr("app.chat.rag.retrieve_kb", lambda *a, **kw: ["【private.txt】用神"]*4)
    assert client.get(path+"/preview?kind=liuyao&keywords=动爻").json()["passages"] == ["[资料1] 用神"]
    user.is_admin = False
    assert client.get(path).status_code == 403
    assert client.post(path, json=payload).status_code == 403
    assert client.post(path+"/restore/2?expected_version=5").status_code == 403


def test_preserves_customized_seed(trials):
    _, sessions, _ = trials
    with sessions() as db:
        assert templates.upgrade(db)[sales.CODE].startswith("保留")


@pytest.mark.parametrize("code", sales.QUESTIONS)
def test_first_vs_followup(configured, monkeypatch, code):
    client, sessions, user = configured
    queries = []
    def retrieve(query, **kw):
        queries.append(query)
        return ["检索证据"]
    monkeypatch.setattr("app.chat.rag.retrieve_kb", retrieve)
    monkeypatch.setattr("app.chat.utils.load_system_prompt_from_db", lambda: "base")
    from app.models import Product
    from app.services.orders import _create_order
    with sessions.begin() as db:
        product = db.query(Product).filter_by(code=code).one()
        order = _create_order(db, user=user, product=product, conversation_id=1)
        item = db.query(ConsultationPass).filter_by(order_id=order.id).one()
        config = templates.defaults()[code]
        for n, key in enumerate(("content", "followup")):
            item.replies_used = n
            messages = consultations.build_messages(db, db.get(Conversation, 1), "测试提问", item.id)
            assert config[key] in messages[-3]["content"]
            assert messages[-2]["role"] == "user" and "检索证据" in messages[-2]["content"]
            assert config["keywords"] in queries[-1] and "甲日主" in queries[-1]


@pytest.mark.parametrize("code", sales.REPORTS)
def test_full_delivery_with_bounded_repair(configured, monkeypatch, code):
    client, sessions, user = configured
    trial = client.post(TRIAL_URL, json={"product_code": code, "conversation_id": 1}).json()
    url = "/consultations/reports/" + str(trial["order_id"])
    assert client.get(url).json()["personalized"]
    monkeypatch.setattr("app.chat.rag.retrieve_kb", lambda *a, **kw: ["【hidden.txt】检索证据"])
    calls = []
    def provider(messages, **kwargs):
        assert not kwargs["log_prompt"] and kwargs["require_complete"]
        data = json.loads(messages[1]["content"])
        calls.append(data)
        if len(calls) == 1:
            return "截断"
        titles = re.findall(r"^### (.+)$", messages[0]["content"], re.M)
        return "\n".join("### " + title + "\n甲方甲午乙方甲午" +
            "".join(random.Random(title).choices("甲乙丙丁戊己庚辛壬癸", k=1100)) for title in titles)
    monkeypatch.setattr(reports, "call_deepseek", provider)
    payload = {"focus": "测试关注点"}
    if code == sales.PAIR:
        payload.update(partner_id=4, consent=True)
    client.post(url, json=payload)
    assert client.get(url).json()["status"] == "READY"
    assert len(calls) == (4 if code in ("REPORT_YEAR_2027", "REPORT_BOOK_V1") else 2)
    assert calls[0]["知识摘录"] == ["[资料1] 检索证据"]
    assert calls[0]["用户希望重点讨论"] == payload["focus"]
    assert ("乙" in calls[0]["命盘"]) == (code == sales.PAIR)
    assert "pillar_details" in calls[0]["命盘"]["甲"]
    assert "private" not in str(calls)
    if code == "REPORT_YEAR_2027":
        months = calls[0]["2027节气换月（北京时间）"]
        assert len(months) == 12 and months["2月"]["前后年柱"] == ["丙午", "丁未"]
    client.post(url, json=payload)
    assert len(calls) <= 4


def test_failure_empty_retrieval_and_repetition(monkeypatch):
    def fail(*a, **kw):
        raise RuntimeError
    monkeypatch.setattr("app.chat.rag.retrieve_kb", fail)
    assert evidence.passages("参考") == []
    with pytest.raises(ValueError, match="重复"):
        reports.validate_batch("### 选择分析\n" + "没有依据" * 300, ["选择分析"], {}, 450, 650, [])


def test_reject_unusable_answers_and_invalid_deep_prompt(configured):
    client, _, _ = configured
    path = "/admin/reading-prompts/" + sales.CODE
    data = client.get(path).json()
    assert client.post(path, json={**data["current"], "expected_version": 2, "content":"丢失标题"}).status_code == 422
    assert not templates.valid_answer("建议"*160, code=sales.QUICK, followup=False, sources=1)
    text = """### 核心观察
你在考虑是否离开原来的运营岗位去做产品。你想增加对需求方向的决定权，新岗位的实际权责却还没确定。建议先把这个条件问清楚，再比较两个岗位。如果原团队也愿意让你负责一次完整交付，留任同样可能满足你的目标。
### 分析依据
你提到团队分工还在调整。把命盘里与输出有关的食神当作一个反思角度，可以观察自己在哪些工作中更能持续投入。喜欢提出方案和愿意长期协调多方分歧，是两种不同的工作体验。仅凭这一条线索无法判断你是否适合转岗。留任能借助已有协作关系，代价是岗位边界可能维持原状。转岗提供了接触新业务的机会，却可能让你承担没有相应权限的责任。
### 现实建议
本周先请新主管讲一个最近上线的案例，问清谁能决定优先级，交付后谁负责验证效果。再找原主管确认下个季度你能否独立负责一个项目。两周后对照两边承诺中已经明确的时间和负责人，再决定是否提交转岗申请。"""
    assert templates.valid_answer(text, code=sales.CODE, followup=False, sources=1)
    assert not templates.valid_answer(text+"[资料2]", code=sales.CODE, followup=False, sources=1)
