"""Collect a source for a reading before checkout. Stage simulated payment can queue a report."""
from datetime import date, datetime, time, timedelta
from uuid import uuid4
from typing import Literal
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import delete, select
from app.models.consultation import ReadingEntry
from app.models import Order

from app.models import Conversation
from app.models.profile import UserProfile
from app.services import reading_reports, reading_sales as sales, reading_trials

SHANGHAI = ZoneInfo("Asia/Shanghai")


class Birth(BaseModel):
    gender: Literal["male", "female"]
    calendar_type: Literal["solar", "lunar"]
    birth_date: date
    birth_time: time
    birth_location: str = Field(min_length=1, max_length=100)


class Source(BaseModel):
    kind: Literal["profile", "birth", "history", "liuyao"]
    birth: Birth | None = None
    id: int | None = Field(None, gt=0)


class Entry(BaseModel):
    code: str
    trial: bool = False
    simulated_method: Literal["wechat", "alipay"] | None = None
    channel: Literal["native", "jsapi", "alipay_pc", "alipay_h5"] | None = None
    price_cents: int = Field(gt=0)
    question: str = Field("", max_length=500)
    background: str = Field("", max_length=3400)
    focus: str = Field("", max_length=500)
    source: Source
    partner: Source | None = None
    consent: bool = False


def profile_for(db, uid):
    return db.scalar(select(UserProfile).where(UserProfile.user_id == uid))


def options(db, user):
    profile = profile_for(db, user.id)
    brief = None
    if profile and reading_reports.chart_for(Conversation(bazi_chart_snapshot=profile.bazi_chart)):
        brief = {key: getattr(profile, key) for key in (
            "id", "gender", "calendar_type", "birth_date", "birth_time", "birth_location")}
    return {"profile": brief, "records": reading_trials.records_for(db, user)}


def resolve(db, user, source, title, question=""):
    if source.kind == "history":
        row = sales.purchase_source(db, user.id, source.id, lock=True)
        if not question and not reading_reports.chart_for(row):
            raise HTTPException(422, "报告需要完整八字命盘")
        return row

    row = Conversation(user_id=user.id, title=title)
    if source.kind == "liuyao":
        if not question:
            raise HTTPException(422, "六爻仅用于问答")
        from app.routers.liuyao import PaipanRequest, save_paipan
        now = datetime.now(SHANGHAI).replace(tzinfo=None)
        row.liuyao_hexagram_id = save_paipan(PaipanRequest(
            method="time", timestamp=now.isoformat(), question=question, solar_time=False), db, user).id
    else:
        if source.kind == "profile":
            profile = profile_for(db, user.id)
            if not profile or profile.id != source.id:
                raise HTTPException(409, "个人档案已变化，请刷新后再试")
            row.bazi_chart_snapshot = profile.bazi_chart
        else:
            from app.services.profile_service import ProfileService
            birth = source.birth
            if (not birth or not birth.birth_location.strip() or birth.birth_time.tzinfo
                    or not 1900 <= birth.birth_date.year or birth.birth_date > datetime.now(SHANGHAI).date()):
                raise HTTPException(422, "请检查出生日期、时间和地点")
            row.bazi_chart_snapshot = ProfileService._calculate_bazi_chart(**birth.model_dump())
        if not reading_reports.chart_for(row):
            raise HTTPException(422, "命盘不完整，请重新填写出生信息")
    db.add(row)
    db.flush()
    return row


def prepare(db, user, body):
    sales.require_on_sale(body.code)
    if body.simulated_method and (not body.trial or body.code not in sales.REPORTS or body.channel):
        raise HTTPException(422, "模拟支付仅限 Stage 管理员报告体验")
    if body.trial:
        reading_trials.ensure_allowed(user)
    elif body.channel not in sales.channels():
        raise HTTPException(403, "暂未开放购买")
    product = sales.listed_product(db, body.code) if body.code in sales.SELLABLE_CODES else None
    if not product or body.price_cents != product.price_cents:
        raise HTTPException(409, "服务或价格已变化，请刷新后确认")
    question = body.question.strip()
    pair = body.code == sales.PAIR
    if bool(question) != (body.code in sales.QUESTIONS):
        raise HTTPException(422, "请核对服务类型和问题")
    if pair != bool(body.partner) or (pair and (not body.consent or body.partner.kind not in ("history", "birth"))):
        raise HTTPException(422, "合盘需提供对方出生资料并获得授权")

    if (question and body.focus.strip()) or (not question and body.background.strip()):
        raise HTTPException(422, "请核对服务类型与背景资料")
    row = resolve(db, user, body.source, product.name, question)
    if question and not row.liuyao_hexagram_id and not reading_reports.chart_for(row):
        raise HTTPException(422, "本条记录缺少完整命盘，请先补齐资料。")
    partner = None
    if pair:
        partner = resolve(db, user, body.partner, "合盘 · 对方命盘")
        if partner.id == row.id:
            raise HTTPException(422, "请选择两份不同的记录")
    if body.code in sales.REPORTS:
        sales.validate_report_source(db, user.id, row, body.code)
    now = datetime.utcnow()
    cleanup(db, user.id, now)
    entry = ReadingEntry(id=uuid4().hex, conversation_id=row.id, user_id=user.id, code=body.code,
        price_cents=product.price_cents, question=question, background=body.background.strip(),
        focus=body.focus.strip(), partner_id=partner.id if partner else None, expires_at=now + timedelta(minutes=30))
    result = {"conversation_id": row.id, "partner_id": entry.partner_id}
    if body.trial:
        oid = reading_trials.issue(db, user, body.code, row.id, commit=False)["order_id"]
        result["trial_order"] = oid
        existing = for_order(db, user.id, oid)
        if existing and body.simulated_method and (existing.partner_id != entry.partner_id or existing.focus != entry.focus):
            raise HTTPException(409, "该命盘已有不同资料的体验报告，请在我的权益查看，或使用新命盘。")
        entry = existing or entry
        entry.order_id = oid
    db.add(entry)
    db.flush()
    if body.simulated_method:
        reading_reports.enqueue(db, db.get(Order, oid), product)
    result["entry_id"] = entry.id
    return result


def cleanup(db, uid=None, now=None):
    now = now or datetime.utcnow()
    # Never discard the source of a payment whose outcome is unknown.
    closed = select(Order.id).where(Order.status.in_(("CANCELED", "CLOSED", "FAILED")))
    stmt = delete(ReadingEntry).where(ReadingEntry.expires_at <= now,
        (ReadingEntry.order_id.is_(None)) | ReadingEntry.order_id.in_(closed))
    if uid is not None:
        stmt = stmt.where(ReadingEntry.user_id == uid)
    return db.execute(stmt.execution_options(synchronize_session=False)).rowcount


def for_order(db, uid, oid):
    from app.services.reading_history import present
    if not present(db, ReadingEntry):
        return None
    return db.scalar(select(ReadingEntry).where(ReadingEntry.user_id == uid, ReadingEntry.order_id == oid))


def pending_entries(db, uid, cid):
    """Expose only the signed-in user's original checkout references, never payment credentials."""
    from app.models import Payment
    from app.services.reading_history import present
    if not present(db, ReadingEntry) or not present(db, Payment):
        return []
    rows = db.execute(select(ReadingEntry, Payment.channel)
        .join(Order, Order.id == ReadingEntry.order_id).join(Payment, Payment.order_id == Order.id)
        .where(ReadingEntry.user_id == uid, ReadingEntry.conversation_id == cid,
               Order.user_id == uid, Order.status == "CREATED", Payment.status == "PENDING")
        .order_by(Order.id.desc()))
    return [dict(entry_id=e.id, order_id=e.order_id, code=e.code, price_cents=e.price_cents,
                 channel=channel, question=e.question, focus=e.focus) for e, channel in rows]


def checkout_entry(db, uid, cid, code, price, entry_id, pending=None):
    """Called with the conversation locked, before creating payment credentials."""
    old = for_order(db, uid, pending.Order.id) if pending else None
    if not entry_id:
        if old:
            raise HTTPException(409, "已有待确认订单，请从原问题恢复。")
        return None  # pre-upgrade clients
    item = db.scalar(select(ReadingEntry).where(ReadingEntry.id == entry_id, ReadingEntry.user_id == uid,
        ReadingEntry.conversation_id == cid, ReadingEntry.code == code, ReadingEntry.price_cents == price)
        .with_for_update().execution_options(populate_existing=True))
    if not item or (item.expires_at <= datetime.utcnow() and not item.order_id):
        raise HTTPException(409, "核对资料已失效或与当前问题不符，请重新确认。")
    if item.partner_id:
        partner = sales.purchase_source(db, uid, item.partner_id, lock=True)
        if not reading_reports.chart_for(partner):
            raise HTTPException(409, "合盘对象已变化，请重新核对。")
    if pending:
        if not old or item.id != old.id:
            raise HTTPException(409, "已有不同版本的待付款订单，请先在我的权益核对原单。")
    elif item.order_id:
        raise HTTPException(409, "此问题已关联订单，请刷新订单状态，勿重复付款。")
    return item


def attach(db, entry, order):
    if entry:
        entry.order_id = order.id
        db.flush()
