"""Erase account-owned content while preserving the accounting foreign keys."""
from sqlalchemy import delete, inspect, select
from sqlalchemy.orm import Session

from app import models as m
from app.chat.store import delete_conv
from app.models.conversation_digest import ConversationDigest
from app.models.password_reset import PasswordResetCode


# Explicit allowlist, ordered from dependent rows to their parents.
_CONTENT = (
    m.MessageRating, m.ChatTurnRequest, m.BaziOpeningRequest, m.LiuyaoOpeningRequest,
    m.PersonalReportRequest, m.ConsultationRequest, m.ConsultationPass,
    m.Message, m.UsageLog, m.Conversation, m.LiuyaoHexagram, m.UserProfile,
    m.GuestAnalysis, m.GuestLiuyao, m.ExceptionMoment, m.ValueAction, m.EmotionRecord,
    m.CareerProgress, m.RelationshipProgress, m.Feedback, m.UserEvent, m.VideoWatchProgress,
    m.InvitationCodeUsage, m.UserQuota, m.Entitlement, m.UserMembership,
)


def erase_account(db: Session, user: m.User) -> None:
    # Some deployments do not have every optional feature installed.
    tables = set(inspect(db.connection()).get_table_names())
    uid = user.id
    conversation_ids = list(db.scalars(select(m.Conversation.id).where(m.Conversation.user_id == uid)))
    if ConversationDigest.__tablename__ in tables:
        db.execute(delete(ConversationDigest).where(ConversationDigest.conversation_id.in_(conversation_ids)))
    if m.ChartAnalysis.__tablename__ in tables:
        profiles = select(m.UserProfile.id).where(m.UserProfile.user_id == uid)
        db.execute(delete(m.ChartAnalysis).where(m.ChartAnalysis.profile_id.in_(profiles)))
    for model in _CONTENT:
        if model.__tablename__ in tables:
            db.execute(model.__table__.delete().where(model.user_id == uid))
    if user.email:
        db.execute(delete(PasswordResetCode).where(PasswordResetCode.email == user.email))

    # Keep only a non-loginable reference for orders, refunds and ledgers.
    user.status = 2
    user.email = user.phone = user.openid = user.google_sub = None
    user.email_verified_at = user.last_login_at = None
    user.username = user.nickname = user.avatar_url = user.password_hash = None
    user.default_birth_data = user.last_login_ip = user.locale = user.source = None
    user.is_admin = False
    db.flush()

    # Abort on cache failure rather than silently leaving accessible chat snapshots.
    for cid in conversation_ids:
        for prefix in ("bazi_conv_", "liuyao_conv_", "conv_"):
            delete_conv(f"{prefix}{cid}")
