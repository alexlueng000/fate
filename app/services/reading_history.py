"""Owned, order-specific views. Never infer a paid turn from adjacent messages."""
from datetime import datetime
from sqlalchemy import inspect, select
from app.models import Conversation, Order, Product
from app.models.consultation import ConsultationPass as Pass, ConsultationRequest as Request, ReadingEntry


def present(db, model):
    return db.get_bind().dialect.name == "mysql" or inspect(db.connection()).has_table(model.__tablename__)


def summaries(db, uid, ids=None, *, trial=False, unbound=False, usable_only=False):
    if ids == [] or not present(db, Pass):
        return []
    now = datetime.utcnow()
    query = select(Pass, Conversation.title, Conversation.liuyao_hexagram_id).outerjoin(Conversation, Conversation.id == Pass.conversation_id).where(
        Pass.user_id == uid, Pass.status != "PENDING",
        (Pass.conversation_id.is_(None)) | (Conversation.user_id == uid))
    if ids is not None:
        selected = Pass.conversation_id.in_(ids)
        query = query.where(selected | Pass.conversation_id.is_(None) if unbound else selected)
    if not trial:
        query = query.where(Pass.status != "PREVIEW")
    if usable_only:
        query = query.where(Pass.status.in_(["ACTIVE", "PREVIEW"] if trial else ["ACTIVE"]),
                            Pass.expires_at > now, Pass.replies_used < Pass.reply_limit)
    rows = db.execute(query.order_by(Pass.id.desc())).all()
    if not rows:
        return []
    orders = [p.order_id for p, _, _ in rows]
    products = {}
    if present(db, Order) and present(db, Product):
        products = {oid: (code, name) for oid, code, name in db.execute(
            select(Order.id, Product.code, Product.name).join(Product, Product.id == Order.product_id)
            .where(Order.user_id == uid, Order.id.in_(orders)))}
    snapshots = {}
    if present(db, ReadingEntry):
        snapshots = {e.order_id: e for e in db.scalars(select(ReadingEntry).where(
            ReadingEntry.user_id == uid, ReadingEntry.order_id.in_(orders)))}
    first = {}
    if present(db, Request):
        for pid, message in db.execute(select(Request.pass_id, Request.user_message).where(
            Request.user_id == uid, Request.pass_id.in_([p.id for p, _, _ in rows]),
            Request.status == "SUCCEEDED").order_by(Request.id)):
            first.setdefault(pid, message)
    result = []
    for p, title, hexagram in rows:
        code, name = products.get(p.order_id, (None, "已购解读"))
        entry = snapshots.get(p.order_id)
        question = first.get(p.id) or (entry.question if entry else None)
        result.append(dict(id=p.id, order_id=p.order_id, conversation_id=p.conversation_id,
            type="liuyao" if hexagram else "bazi", code=code, name=name, status=p.status, duration_hours=p.duration_hours, reply_limit=p.reply_limit,
            expires_at=p.expires_at.isoformat()+"Z" if p.expires_at else None,
            remaining=max(0, p.reply_limit-p.replies_used),
            available=bool((p.status == "ACTIVE" or (trial and p.status == "PREVIEW")) and
                           p.expires_at and p.expires_at > now and p.replies_used < p.reply_limit),
            question=question or title or "", **({} if usable_only else {"background": entry.background if entry else ""}),
            question_source="first_message" if p.id in first else "entry" if question else "title"))
    return result


def paid_messages(db, uid, cid):
    result = {}
    if present(db, Request):
        for row in db.execute(select(Request.pass_id, Request.user_message_id, Request.message_id).where(
                Request.user_id == uid, Request.conversation_id == cid, Request.status == "SUCCEEDED")):
            for mid in (row.user_message_id, row.message_id):
                if mid:
                    result[mid] = row.pass_id
    return result
