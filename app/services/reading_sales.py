"""Approved website reading products. Selling it is independent from servicing existing purchases."""
import json
from datetime import datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import select, text

from app.config import settings
from app.models import Product, Payment, Order
from app.models.consultation import ConsultationPass, ReadingReport
from app.models.liuyao import LiuyaoHexagram
from app.services import consultation_passes as passes, wechat_jsapi

CODE = "READING_24H_V1"
PRICE_CENTS = 990
HOURS = 24
REPLIES = 6  # first answer plus five follow-ups


def channels():
    from app.services import alipay
    if not settings.consultation_enabled:
        return []
    result = alipay.channels()
    if settings.wechat_pay_mode != "prod":
        return result
    if settings.reading_native_approved and (settings.wechat_pay_appid or settings.wx_appid) and all((
        settings.wechat_pay_mchid, settings.wechat_pay_notify_url, settings.wechat_pay_merchant_serial_no,
        settings.wechat_pay_private_key_path or settings.wechat_pay_private_key_pem,
        settings.wechat_platform_public_key_path or settings.wechat_platform_public_key_pem,
        len((settings.wechat_api_v3_key or "").encode()) == 32,
    )):
        result.append("native")
    if settings.reading_jsapi_approved:
        try:
            wechat_jsapi.require_config()
        except ValueError:
            pass
        else:
            result.append("jsapi")
    return result


QUICK = "READING_QUICK_V1"
PAIR = "REPORT_PAIR_V1"
QUESTIONS = {QUICK: 3, CODE: REPLIES}
REPORTS = ("REPORT_CAREER_V1", "REPORT_LOVE_V1", PAIR, "REPORT_YEAR_2027", "REPORT_BOOK_V1")
# Historical orders still use QUESTIONS and CODES for fulfillment and prompts.
CODES = (*QUESTIONS, *REPORTS)
SELLABLE_CODES = (CODE, *REPORTS)


def require_on_sale(code):
    if isinstance(code, str) and code.strip().upper() == QUICK:
        raise HTTPException(410, "该服务已停止新购，已购权益仍可使用。", headers={"X-Error-Code": "PRODUCT_RETIRED"})


def prompt_key(code):
    return "reading_first_prompt" if code == CODE else code.lower() + "_prompt"


def first_prompt(db, code=CODE):
    key = prompt_key(code)
    value = db.scalar(text(
        "SELECT value_json FROM app_config WHERE cfg_key=:key "
        "AND is_active=1 ORDER BY version DESC LIMIT 1"), {"key": key})
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return None
    content = value.get("content") if isinstance(value, dict) else None
    return content.strip() if isinstance(content, str) else None


def valid_terms(product):
    if product.code in QUESTIONS:
        try:
            return product.kind == "consultation" and passes.product_terms(product) == (HOURS, QUESTIONS[product.code])
        except ValueError:
            return False
    sections = product.features.get("sections") if isinstance(product.features, dict) else None
    return (product.code in REPORTS and product.kind == "report" and not product.grants
            and not any((product.quota_amount, product.bazi_quota, product.liuyao_quota))
            and isinstance(sections, list) and len(sections) >= 3
            and all(isinstance(s, str) and s.strip() for s in sections)
            and (product.code != "REPORT_YEAR_2027" or
                 all(f"{month}月" in sections for month in range(1, 13))))


def listed_product(db, code=CODE, *, lock=False):
    if code not in SELLABLE_CODES:
        return None
    query = select(Product).where(Product.code == code, Product.active.is_(True),
                                  Product.currency == "CNY", Product.price_cents > 0)
    product = db.scalar(query.with_for_update(read=True).execution_options(populate_existing=True) if lock else query)
    if product and valid_terms(product) and first_prompt(db, code):
        return product


def offer(db):
    available = channels()
    products = {p.code: p for p in db.scalars(select(Product).where(
        Product.code.in_(SELLABLE_CODES), Product.active.is_(True), Product.currency == "CNY", Product.price_cents > 0))}
    items = []
    for code in SELLABLE_CODES:
        p = products.get(code)
        if not p or not valid_terms(p):
            continue
        items.append(dict(entry_required=True, product_id=p.id, code=code, name=p.name, description=p.description, kind=p.kind,
                          price_cents=p.price_cents, duration_hours=HOURS if code in QUESTIONS else 0,
                          reply_limit=QUESTIONS.get(code, 0), requires_partner=code == PAIR,
                          channels=available if available and first_prompt(db, code) else [],
                          enabled=settings.consultation_enabled))
    # Preserve the original flat contract for older clients. Never sell a missing item.
    default = next((item for item in items if item["code"] == CODE), dict(
        code=CODE, price_cents=PRICE_CENTS, duration_hours=HOURS, reply_limit=REPLIES,
        channels=[], enabled=False))
    return {**default, "offers": items}


def purchase_source(db, user_id, cid, *, lock):
    if not cid:
        raise HTTPException(422, "请先选择要解读的问题。")
    try:
        conversation = passes.owned_conversation(db, user_id, cid, lock=lock)
    except passes.ReadingError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    if conversation.liuyao_hexagram_id:
        source = db.scalar(select(LiuyaoHexagram.id).where(
            LiuyaoHexagram.id == conversation.liuyao_hexagram_id, LiuyaoHexagram.user_id == user_id))
    else:
        chart = conversation.bazi_chart_snapshot or {}
        source = chart.get("mingpan", chart) if isinstance(chart, dict) else None
        source = isinstance(source, dict) and source.get("four_pillars")
    if not source:
        raise HTTPException(409, "原始命盘或卦象不完整，请先重新排盘。")
    return conversation


def validate_report_source(db, user_id, conversation, code):
    from app.services.reading_reports import chart_for, partners
    chart = chart_for(conversation)
    if not chart or (code == "REPORT_BOOK_V1" and not chart.get("dayun")):
        raise HTTPException(409, "请先选择包含完整排盘信息的八字记录。")
    if code == PAIR and not partners(db, user_id, conversation.id):
        raise HTTPException(409, "请先经对方同意，保存另一份八字记录。")


def check_purchase(db, user_id, channel, code, cid, expected_price, *, lock=False):
    require_on_sale(code)
    if code not in SELLABLE_CODES or channel not in channels():
        raise HTTPException(403, "该服务暂未开放购买，不影响已有权益。")
    conversation = purchase_source(db, user_id, cid, lock=lock)
    product = listed_product(db, code, lock=lock)
    if not product or product.price_cents != expected_price:
        raise HTTPException(409, "商品已调整，请刷新后再试。")
    if code in REPORTS:
        validate_report_source(db, user_id, conversation, code)
        if db.scalar(select(Order.id).join(ReadingReport).where(
                Order.user_id == user_id, Order.product_id == product.id, Order.status == "PAID",
                ReadingReport.conversation_id == cid).with_for_update()):
            raise HTTPException(409, "已拥有这份报告，请到我的权益查看。")
    else:
        existing = db.scalars(select(ConsultationPass).where(
            ConsultationPass.conversation_id == cid, ConsultationPass.user_id == user_id,
            ConsultationPass.status == "ACTIVE").with_for_update()).all()
        if any(passes.available(item, datetime.utcnow()) and item.replies_used < item.reply_limit for item in existing):
            raise HTTPException(409, "当前问题已有可用解读，请刷新权益。")
    return product


def pending_checkout(db, user_id, cid, product, channel):
    """Caller holds the conversation lock. Resume recent prepayments instead of charging twice."""
    binding = ReadingReport if product.kind == "report" else ConsultationPass
    # A local timeout is not proof that WeChat closed a snapshot-backed payment.
    from app.models.consultation import ReadingEntry
    from app.services.reading_history import present
    resumable = Order.created_at >= datetime.utcnow() - timedelta(minutes=15)
    if present(db, ReadingEntry):
        resumable = resumable | select(ReadingEntry.id).where(ReadingEntry.order_id == Order.id).exists()
    row = db.execute(select(Order, Payment).join(Payment, Payment.order_id == Order.id)
        .join(binding, binding.order_id == Order.id)
        .where(Order.user_id == user_id,
               Order.product_id == product.id if binding is ReadingReport else binding.status == "PENDING",
               Order.status == "CREATED", resumable,
               binding.conversation_id == cid,
               Payment.status == "PENDING").order_by(Order.id.desc()).limit(1).with_for_update()).first()
    if row and (row.Order.product_id != product.id or row.Payment.channel != channel
                or row.Order.amount_cents != product.price_cents):
        raise HTTPException(409, "已有待确认订单，请在原设备完成支付或稍后查看我的权益。")
    return row
