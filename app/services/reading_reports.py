"""One saved report per paid order. A short lease permits recovery after a worker restart."""
import json
import re
from datetime import datetime, timedelta
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session, defer

from app.chat.deepseek_client import call_deepseek
from app.models import Conversation, Order, Product
from app.models.consultation import ReadingReport
from app.services import consultation_passes as passes
from app.services.reading_sales import PAIR, first_prompt, valid_terms


def chart_for(conversation):
    data = conversation.bazi_chart_snapshot or {}
    chart = data.get("mingpan", data) if isinstance(data, dict) else {}
    pillars = chart.get("four_pillars") if isinstance(chart, dict) else None
    if (conversation.liuyao_hexagram_id or not isinstance(pillars, dict)
            or not all(pillars.get(k) for k in ("year", "month", "day", "hour"))):
        return None
    return {key: chart[key] for key in ("four_pillars", "dayun", "gender") if key in chart}


def partners(db, uid, cid):
    records = db.scalars(select(Conversation).where(
        Conversation.user_id == uid, Conversation.id != cid,
        Conversation.liuyao_hexagram_id.is_(None)).order_by(Conversation.id.desc()))
    return [{"id": c.id, "title": c.title} for c in records if chart_for(c)]


def prepare(db, order, product, cid):
    chart = chart_for(passes.owned_conversation(db, order.user_id, cid, lock=True))
    if not chart or not valid_terms(product):
        raise HTTPException(409, "报告资料不完整")
    db.add(ReadingReport(order_id=order.id, conversation_id=cid, chart=chart))
    db.flush()


def accessible(uid, trial=False):
    return (select(ReadingReport, Product).join(Order, Order.id == ReadingReport.order_id)
            .join(Product, Product.id == Order.product_id)
            .where(Order.user_id == uid, Order.status.in_(("PAID", "PREVIEW") if trial else ("PAID",)), Product.kind == "report"))


def find(db, uid, oid, lock=False, *, trial=False):
    query = accessible(uid, trial).where(Order.id == oid)
    row = db.execute(query.with_for_update().execution_options(populate_existing=True) if lock else query).first()
    if not row:
        raise HTTPException(404, "未找到可用的已支付报告")
    return row


def state(report):
    if report.body:
        return "READY"
    if report.token and report.started_at > datetime.utcnow() - timedelta(minutes=10):
        return "RUNNING"
    return "RETRY" if report.started_at else "NEW"


def archive(db, uid, cid, *, trial=False):
    query = accessible(uid, trial).add_columns(Order.status).options(defer(ReadingReport.chart)).order_by(Order.id.desc())
    if cid:
        query = query.where(ReadingReport.conversation_id == cid)
    return [dict(order_id=r.order_id, trial=status == "PREVIEW", code=p.code, name=p.name, status=state(r),
                 conversation_id=r.conversation_id) for r, p, status in db.execute(query)]


def detail(db, uid, oid, *, trial=False):
    report, product = find(db, uid, oid, trial=trial)
    result = {"status": state(report), "body": report.body}
    if product.code == PAIR and result["status"] in ("NEW", "RETRY"):
        result["partners"] = partners(db, uid, report.conversation_id)
    return result


def start(db, uid, oid, request, tasks, *, trial=False):
    report, product = find(db, uid, oid, lock=True, trial=trial)
    if state(report) in ("READY", "RUNNING"):
        return {"status": state(report)}
    prompt = first_prompt(db, product.code)
    if not prompt:
        raise HTTPException(503, "报告模板暂不可用，请稍后重试，无需重新购买。")
    data = {"甲": report.chart}
    if product.code == PAIR:
        if not request.consent or not request.partner_id or request.partner_id == report.conversation_id:
            raise HTTPException(422, "请确认已获授权并选择另一份八字记录")
        partner = db.scalar(select(Conversation).where(
            Conversation.id == request.partner_id, Conversation.user_id == uid))
        if not partner or not chart_for(partner):
            raise HTTPException(404, "另一份八字记录不可用")
        data["乙"] = chart_for(partner)
    token = report.token = uuid4().hex
    report.started_at = datetime.utcnow()
    sections = product.features["sections"]
    engine = db.get_bind()
    db.commit()
    tasks.add_task(generate, engine, uid, oid, token, prompt, data, sections, trial)
    return {"status": "RUNNING"}


def request_report(prompt, data):
    result = call_deepseek([{"role": "system", "content": prompt},
                            {"role": "user", "content": json.dumps(data, ensure_ascii=False)}],
                           thinking=False, require_complete=True, log_prompt=False).strip()
    return result


def complete_report(result, sections):
    chunks = re.split(r"^###\s+([^\n]+)$", result, flags=re.MULTILINE)
    return ([s.strip() for s in chunks[1::2]] == sections
            and all(len(part.strip()) >= 40 for part in chunks[2::2]))


def generate(engine, uid, oid, token, prompt, data, sections, trial):
    body = None
    try:
        result = request_report(prompt, data)
        if complete_report(result, sections):
            body = result
    except Exception:
        # Provider failures are retryable. Never log chart data or provider responses.
        pass
    with Session(engine) as db, db.begin():
        row = db.execute(accessible(uid, trial).where(Order.id == oid).with_for_update()).first()
        if row and row[0].token == token:
            row[0].body = body
            row[0].token = None
