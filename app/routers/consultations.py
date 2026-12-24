"""Explicit opt-in reading-pass API. Never consumes legacy quota."""
from datetime import datetime, timedelta
import json
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import select, func
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from app.config import settings
from app.db import get_db, get_db_tx, SessionLocal
from app.deps import get_current_user, get_admin_user
from app.models import User
from app.models.chat import Message
from app.models.consultation import ConsultationPass, ConsultationRequest
from app.services import consultation_passes as passes, reading_reports, reading_trials, reading_entry, reading_history

router = APIRouter(prefix="/consultations", tags=["consultations"])


@router.get("/entry/options")
def entry_options(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    enabled()
    return reading_entry.options(db, user)


@router.post("/entry/prepare")
def prepare_entry(body: reading_entry.Entry, db: Session = Depends(get_db_tx), user: User = Depends(get_current_user)):
    enabled()
    return reading_entry.prepare(db, user, body)


@router.get("/offer")
def reading_offer(db: Session = Depends(get_db)):
    from app.services.reading_sales import offer
    return offer(db)


@router.get("/features")
def features():
    return {"enabled": settings.consultation_enabled}


def enabled():
    if not settings.consultation_enabled:
        raise HTTPException(404, "Not found")


def serialize(reading, *, trial=False):
    return {"id": reading.id, "order_id": reading.order_id, "conversation_id": reading.conversation_id,
        "status": reading.status, "expires_at": reading.expires_at.isoformat() + "Z" if reading.expires_at else None,
        "duration_hours": reading.duration_hours, "reply_limit": reading.reply_limit,
        "remaining": max(0, reading.reply_limit - reading.replies_used),
        "available": passes.available(reading, datetime.utcnow(), trial=trial) and reading.replies_used < reading.reply_limit}


@router.get("/catalog/products")
def catalog(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    enabled()
    from app.services.reading_sales import offer
    return [item for item in offer(db)["offers"] if item["channels"]]


@router.get("/passes/my")
def owned_passes(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    enabled()
    return reading_history.summaries(db, user.id, usable_only=True)


@router.get("/{conversation_id}")
def status(conversation_id: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    enabled()
    try:
        conversation = passes.owned_conversation(db, user.id, conversation_id)
    except passes.ReadingError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    items = reading_history.summaries(db, user.id, [conversation_id], trial=reading_trials.allowed(user), unbound=True)
    active = next((item for item in items if item["available"] and item["conversation_id"] == conversation_id), None)
    reports = []
    if conversation.liuyao_hexagram_id:
        from app.models.liuyao import LiuyaoHexagram
        hx = db.get(LiuyaoHexagram, conversation.liuyao_hexagram_id) if reading_history.present(db, LiuyaoHexagram) else None
        source = f"{hx.main_gua} → {hx.change_gua or hx.main_gua} · {hx.question}" if hx and hx.user_id == user.id else None
    else:
        from app.routers.conversations import _four_pillars_summary
        source = _four_pillars_summary(conversation.bazi_chart_snapshot)
        if reading_history.present(db, reading_reports.ReadingReport):
            reports = reading_reports.archive(db, user.id, conversation_id, trial=reading_trials.allowed(user))
    return {"conversation_id": conversation_id, "question": active["question"] if active else conversation.title,
            "source": source, "passes": items, "reports": reports,
            "pending": reading_entry.pending_entries(db, user.id, conversation_id)}


def serialize_request(db, item):
    import hashlib
    if hashlib.sha256(item.user_message.encode()).hexdigest() != item.input_hash:
        raise HTTPException(409, '原问题记录无法确认，请查看原对话。')
    status = "EXPIRED" if item.status == "PENDING" and item.created_at <= datetime.utcnow() - timedelta(minutes=15) else item.status
    if status == 'SUCCEEDED' and item.message_id is not None:
        message = db.get(Message, item.message_id)
        if not message or message.user_id != item.user_id or message.conversation_id != item.conversation_id or message.role != 'assistant' or message.content != item.reply:
            raise HTTPException(409, '已保存回复的来源无法确认，请查看原对话。')
    return {'status': status, 'conversation_id': item.conversation_id, 'request_key': item.request_key,
            'pass_id': item.pass_id, 'message': item.user_message, 'reply': item.reply if status == 'SUCCEEDED' else None,
            'message_id': item.message_id if status == 'SUCCEEDED' else None,
            'baseline_message_id': item.baseline_message_id}


@router.get("/{conversation_id}/request")
def conversation_request(conversation_id: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """Read an owned unfinished question; never reserve, expire or charge it."""
    enabled()
    try:
        passes.owned_conversation(db, user.id, conversation_id)
        query = select(ConsultationRequest).where(ConsultationRequest.user_id == user.id, ConsultationRequest.conversation_id == conversation_id)
        item = db.scalar(query.where(ConsultationRequest.status == 'PENDING').order_by(ConsultationRequest.id.desc()))
        if not item:
            latest = db.scalar(select(func.max(Message.id)).where(Message.conversation_id == conversation_id)) or 0
            item = db.scalar(query.where(ConsultationRequest.status == 'FAILED', ConsultationRequest.baseline_message_id == latest)
                             .order_by(ConsultationRequest.id.desc()))
        return serialize_request(db, item) if item else {'status': 'IDLE', 'conversation_id': conversation_id}
    except passes.ReadingError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(503, '保存状态服务暂不可用，请稍后重新加载。') from exc


@router.get("/{conversation_id}/requests/{request_key}")
def request_status(conversation_id: int, request_key: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    enabled()
    try:
        passes.owned_conversation(db, user.id, conversation_id)
        item = db.scalar(select(ConsultationRequest).where(ConsultationRequest.user_id == user.id,
            ConsultationRequest.conversation_id == conversation_id, ConsultationRequest.request_key == request_key))
        if not item:
            raise HTTPException(404, "请求记录不存在")
        return serialize_request(db, item)
    except passes.ReadingError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(503, '保存状态服务暂不可用，请稍后重新加载。') from exc


class BindIn(BaseModel):
    pass_id: int = Field(gt=0)


@router.post("/{conversation_id}/bind")
def bind(conversation_id: int, body: BindIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    enabled()
    try:
        reading = passes.bind(db, user.id, body.pass_id, conversation_id)
        db.commit()
        return serialize(reading)
    except passes.ReadingError as exc:
        db.rollback()
        raise HTTPException(exc.status, str(exc)) from exc


class MessageIn(BaseModel):
    pass_id: int = Field(gt=0)
    request_key: str = Field(min_length=8, max_length=64, pattern=r"^[a-zA-Z0-9_-]+$")
    message: str = Field(min_length=1, max_length=4000)


def build_messages(db, conversation, message, pass_id, quality=None):
    from app.chat import utils
    from app.chat.consultation import bounded_history, consultation_context
    from app.services import reading_evidence, reading_prompts
    from app.services.reading_sales import QUESTIONS
    from app.models import Order, Product
    from app.liuyao.prompts import build_system_prompt
    from app.models.liuyao import LiuyaoHexagram
    history = []
    if reading_history.present(db, ConsultationRequest):
        turns = db.scalars(select(ConsultationRequest).where(
            ConsultationRequest.conversation_id == conversation.id, ConsultationRequest.user_id == conversation.user_id,
            ConsultationRequest.pass_id == pass_id, ConsultationRequest.status == "SUCCEEDED")
            .order_by(ConsultationRequest.id)).all()
        for turn in turns:
            history.extend([{"role": "user", "content": turn.user_message}, {"role": "assistant", "content": turn.reply}])
    entry = None
    if reading_history.present(db, reading_entry.ReadingEntry):
        entry = db.scalar(select(reading_entry.ReadingEntry).join(ConsultationPass,
            ConsultationPass.order_id == reading_entry.ReadingEntry.order_id).where(
            ConsultationPass.id == pass_id, reading_entry.ReadingEntry.user_id == conversation.user_id,
            reading_entry.ReadingEntry.conversation_id == conversation.id))
    kind = "liuyao" if conversation.liuyao_hexagram_id else "bazi"
    selected = db.execute(select(Product.code, ConsultationPass.replies_used, ConsultationPass.status).select_from(ConsultationPass)
        .join(Order, Order.id == ConsultationPass.order_id).join(Product, Product.id == Order.product_id)
        .where(ConsultationPass.id == pass_id, Product.code.in_(QUESTIONS))).first()
    db.info["paid_caller"] = selected.code if selected else "consultation"
    db.info["preview_call"] = bool(selected and selected.status == "PREVIEW")
    config = reading_prompts.current(db, selected.code)[1] if selected else {}
    if selected and not config.get("content"):
        raise passes.ReadingError("解读服务暂不可用，本次未扣次数。", 503)
    modern = config.get("edition") == 2
    references = {}
    hint = ""
    if modern and kind == "bazi":
        chart = conversation.bazi_chart_snapshot or {}
        try:
            facts = reading_evidence.chart_facts(chart.get("mingpan", chart))
            references["命盘依据"] = facts
            hint = reading_evidence.query_hint(facts)
        except (ValueError, KeyError, TypeError):
            pass
    topic = history[0]["content"] if history else message
    passages = reading_evidence.passages(f"{config.get('keywords', '')} {hint} {topic[:500]} {message}", kind, 3)
    if modern:
        if quality is not None:
            quality.update(code=selected.code, followup=bool(selected.replies_used), sources=len(passages))
        references["知识摘录"] = passages
        passages = []
    if kind == "liuyao":
        hexagram = db.get(LiuyaoHexagram, conversation.liuyao_hexagram_id)
        if not hexagram:
            raise passes.ReadingError("原卦象已不存在，请开始新的问题", 409)
        system = build_system_prompt(hexagram, passages, utils.load_liuyao_system_prompt_from_db())
    else:
        snapshot = conversation.bazi_chart_snapshot or {}
        paipan = snapshot.get("mingpan", snapshot)
        if not paipan.get("four_pillars"):
            raise passes.ReadingError("原命盘信息不完整，请开始新的问题", 409)
        system = utils.build_full_system_prompt(utils.load_system_prompt_from_db(), passages, paipan=paipan)
    context = consultation_context(db, None if entry else conversation.task_context, history)
    if entry and entry.background:
        context.append({"role": "user", "content": "本题已核对的背景资料：" + entry.background})
    if modern:
        instructions = config["followup"] if selected.replies_used else config["content"]
        context.append({"role": "system", "content": config["guidance"] + "\n" + instructions})
        context.append({"role": "user", "content": json.dumps(references, ensure_ascii=False)})
    elif selected and not selected.replies_used:
        context.append({"role": "system", "content": config["content"]})
    return [{"role": "system", "content": system}, *context,
            *bounded_history(history), {"role": "user", "content": message}]


@router.post("/{conversation_id}/messages")
def send(conversation_id: int, body: MessageIn, request: Request, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    enabled()
    from app.chat.sse import sse_pack, sse_response
    from app.chat.deepseek_client import call_deepseek_stream, set_caller
    from app.chat.utils import IncrementalNormalizer
    if not body.message.strip():
        raise HTTPException(422, "请输入问题")
    try:
        reservation = passes.reserve(db, user.id, conversation_id, body.pass_id, body.request_key, body.message.strip(), trial=reading_trials.allowed(user))
        if reservation.status == "SUCCEEDED":
            serialize_request(db, reservation)
            return sse_response(lambda: iter([sse_pack({"text": reservation.reply, "replace": True}),
                sse_pack({'meta': {'message_id': reservation.message_id}}), sse_pack("[DONE]")]))
        reservation_id = reservation.id
        quality = {}
        messages = build_messages(db, passes.owned_conversation(db, user.id, conversation_id),
                                  body.message.strip(), body.pass_id, quality)
        caller = ("preview_" if db.info.pop("preview_call", False) else "paid_") + db.info.pop("paid_caller", "consultation")
        db.commit()
    except passes.ReadingError as exc:
        db.rollback()
        raise HTTPException(exc.status, str(exc)) from exc
    except SQLAlchemyError as exc:
        db.rollback()
        raise HTTPException(503, '解读保存服务暂不可用，请稍后重新加载。') from exc

    def generate():
        completed = False
        normalizer = IncrementalNormalizer(normalize_interval=50)
        try:
            set_caller(caller)
            for delta in call_deepseek_stream(messages, require_complete=True, log_prompt=False):
                if delta:
                    clean = normalizer.append(delta)
                    if clean:
                        yield sse_pack({"text": clean, "replace": True})
            final = normalizer.finalize().strip()
            from app.services.reading_prompts import valid_answer
            if quality and not valid_answer(final, **quality):
                raise ValueError("reading quality check failed")
            with SessionLocal() as session:
                completed = passes.finish(session, reservation_id, final)
                session.commit()
                saved_request = session.get(ConsultationRequest, reservation_id)
                message_id = saved_request.message_id if completed else None
            if not completed:
                raise ValueError("empty or revoked reading")
            # Invalidate old in-memory copies; existing chat routes can recover DB history.
            try:
                from app.chat.store import delete_conv
                for prefix in ("bazi_conv_", "liuyao_conv_", "conv_"):
                    delete_conv(f"{prefix}{conversation_id}")
            except Exception:
                # A cache outage must not misreport an already committed reply as free failure.
                pass
            yield sse_pack({"text": final, "replace": True})
            yield sse_pack({'meta': {'message_id': message_id}})
            yield sse_pack("[DONE]")
        except Exception:
            message = ("保存结果暂时无法确认，请刷新记录与权益后再决定是否重试。" if completed
                       else "本次解读未完成，请重试；未消耗成功回复额度。")
            yield sse_pack({"error": message})
        finally:
            if not completed:
                with SessionLocal() as session:
                    passes.finish(session, reservation_id)
                    session.commit()
    return sse_response(generate)


class ReportInput(BaseModel):
    focus: str = Field(default="", max_length=500)
    partner_id: int | None = Field(default=None, gt=0)
    consent: bool = False


@router.get("/reports/my/list")
def my_reports(conversation_id: int | None = None, db: Session = Depends(get_db),
               user: User = Depends(get_current_user)):
    return reading_reports.archive(db, user.id, conversation_id, trial=reading_trials.allowed(user))


@router.get("/reports/{order_id}")
def report_detail(order_id: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    return reading_reports.detail(db, user.id, order_id, trial=reading_trials.allowed(user))


@router.post("/reports/{order_id}")
def generate_report(order_id: int, body: ReportInput, tasks: BackgroundTasks,
                    db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    return reading_reports.start(db, user.id, order_id, body, tasks, trial=reading_trials.allowed(user))


class TrialIn(BaseModel):
    product_code: str = Field(max_length=50)
    conversation_id: int = Field(gt=0)


@router.get("/admin/trials")
def trial_options(db: Session = Depends(get_db), user: User = Depends(get_admin_user)):
    reading_trials.ensure_allowed(user)
    return reading_trials.options(db, user)


@router.post("/admin/trials")
def grant_trial(body: TrialIn, db: Session = Depends(get_db), user: User = Depends(get_admin_user)):
    return reading_trials.issue(db, user, body.product_code, body.conversation_id)


@router.post("/admin/trials/repair-deep")
def repair_deep(db: Session = Depends(get_db), user: User = Depends(get_admin_user)):
    reading_trials.ensure_allowed(user)
    return reading_trials.repair_deep(db)
