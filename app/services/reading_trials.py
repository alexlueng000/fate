"""Stage-only, non-payable trials. Never issue a payment or mark an order PAID."""
from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import select, text
from sqlalchemy.engine import make_url

from app.config import settings
from app.models import Conversation, Order, Product
from app.models.consultation import ConsultationPass, ReadingReport
from app.services import consultation_passes as passes, reading_sales as sales, reading_reports

TRIAL = "PREVIEW"


def stage_enabled():
    return bool(settings.app_env in ("stage", "staging")
                and settings.reading_admin_trials and settings.consultation_enabled
                and make_url(settings.database_url).database == "fate_stage")


def allowed(user):
    return bool(getattr(user, "is_admin", False) and stage_enabled())


def ensure_allowed(user):
    if not allowed(user):
        raise HTTPException(404, "管理员体验未开启")


def deep_check(db):
    product = db.scalar(select(Product).where(Product.code == sales.CODE))
    if not product:
        return "缺少深度解读商品"
    if not product.active or product.currency != "CNY" or product.price_cents <= 0:
        return "深度解读已下架或价格、币种异常，请核对商品配置"
    if not sales.valid_terms(product):
        return "深度解读权益配置异常，请核对 24 小时、6 次回复及旧额度关联"
    if not sales.first_prompt(db):
        return "缺少有效的深度解读提示词"
    return None


def repair_deep(db):
    # Use the same insert-if-missing statements as initial deployment, never replace
    # existing prices, deliberately disabled products, grants or prompt versions.
    path = Path(__file__).resolve().parents[2] / "scripts/2026-12-19_reading_offer.sql"
    for statement in path.read_text(encoding="utf-8").split(";"):
        if statement.strip():
            db.execute(text(statement))
    product = db.scalar(select(Product).where(Product.code == sales.CODE).with_for_update())
    if (product and product.kind == "consultation" and not product.grants
            and not any((product.quota_amount, product.bazi_quota, product.liuyao_quota))
            and (product.features is None or isinstance(product.features, dict))
            and not sales.valid_terms(product)):
        product.features = {**(product.features or {}), "consultation": {
            "duration_hours": sales.HOURS, "reply_limit": sales.REPLIES}}
        db.flush()
    error = deep_check(db)
    if error:
        raise HTTPException(409, error)
    db.commit()
    return {"ok": True}


def records_for(db, user):
    rows = db.scalars(select(Conversation).where(Conversation.user_id == user.id)
                      .order_by(Conversation.id.desc()))
    records = []
    for c in rows:
        chart = reading_reports.chart_for(c)
        if chart or c.liuyao_hexagram_id:
            records.append(dict(id=c.id, title=c.title, bazi=bool(chart), dayun=bool(chart and chart.get("dayun"))))
    return records


def options(db, user):
    return {"records": records_for(db, user), "deep_error": deep_check(db)}


def issue(db, user, code, cid, *, commit=True):
    ensure_allowed(user)
    sales.require_on_sale(code)
    if code not in sales.SELLABLE_CODES:
        raise HTTPException(422, "不支持该商品")
    conversation = sales.purchase_source(db, user.id, cid, lock=True)
    product = sales.listed_product(db, code, lock=True)
    if not product:
        raise HTTPException(409, "商品或提示词未就绪，请检查 Stage 初始化配置")
    report = code in sales.REPORTS
    if report:
        sales.validate_report_source(db, user.id, conversation, code)
    binding = ReadingReport if report else ConsultationPass
    query = (select(binding).join(Order, Order.id == binding.order_id)
             .where(Order.status == TRIAL, Order.user_id == user.id, Order.product_id == product.id,
                    binding.conversation_id == cid))
    if not report:
        query = query.where(binding.status == TRIAL, binding.expires_at > datetime.utcnow(),
                            binding.replies_used < binding.reply_limit)
    # The conversation lock serializes simultaneous clicks, including across tabs.
    existing = db.scalar(query.order_by(binding.order_id.desc()).limit(1).with_for_update())
    if existing:
        return dict(order_id=existing.order_id, pass_id=None if report else existing.id)
    order = Order(user_id=user.id, product_id=product.id, amount_cents=0, currency=product.currency,
                  status=TRIAL, out_trade_no="TR" + uuid4().hex[:28])
    db.add(order)
    db.flush()
    pass_id = None
    if report:
        reading_reports.prepare(db, order, product, cid)
    else:
        hours, limit = passes.product_terms(product)
        now = datetime.utcnow()
        item = ConsultationPass(order_id=order.id, user_id=user.id, conversation_id=cid,
                                status=TRIAL, duration_hours=hours, reply_limit=limit,
                                starts_at=now, expires_at=now + timedelta(hours=hours))
        db.add(item)
        db.flush()
        pass_id = item.id
    result = dict(order_id=order.id, pass_id=pass_id)
    if commit:
        db.commit()
    return result
