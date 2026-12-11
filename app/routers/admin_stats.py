# app/routers/admin_stats.py
"""
管理后台统计分析 API

提供以下统计数据：
- 总览统计（用户数、对话数、消息数、反馈数）
- 用户注册趋势
- 用户来源分布
- 对话趋势
- 用户配额管理
- 用户使用排行榜
"""
from app.i18n import message as localized_message
from datetime import datetime, timedelta
from typing import Optional, List

from fastapi import APIRouter, Depends, Query, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import func, text, desc
from sqlalchemy.orm import Session

from app.db import get_db, get_db_tx
from app.deps import get_admin_user
from app.models import User
from app.models.chat import Conversation, Message
from app.models.feedback import Feedback
from app.models.order import Order
from app.models.quota import UserQuota
from app.models.usage_log import UsageLog
from app.services.quota import QuotaService
from app.services.stats_windows import utc_now, calendar_window, is_return_visit
from app.core.logging import get_logger

logger = get_logger("admin.stats")
router = APIRouter(prefix="/admin/stats", tags=["admin-stats"])


@router.get("/overview")
async def get_overview(
    db: Session = Depends(get_db),
    _admin: User = Depends(get_admin_user)
):
    """获取总览统计数据"""
    logger.info("get_overview_request")

    now = utc_now()
    today_start, today_end = calendar_window(now, 1)
    week_ago = now - timedelta(days=7)
    month_ago = now - timedelta(days=30)

    # 用户统计
    total_users = db.query(func.count(User.id)).scalar() or 0
    today_users = db.query(func.count(User.id)).filter(
        User.created_at >= today_start, User.created_at < today_end, User.created_at <= now
    ).scalar() or 0
    week_users = db.query(func.count(User.id)).filter(
        User.created_at >= week_ago, User.created_at <= now
    ).scalar() or 0
    month_users = db.query(func.count(User.id)).filter(
        User.created_at >= month_ago, User.created_at <= now
    ).scalar() or 0

    # 以实际发送非空用户消息衡量活跃，避免长会话用户因未重新登录而漏计。
    active_users = db.query(func.count(func.distinct(Message.user_id))).filter(
        Message.role == "user", func.length(func.trim(Message.content)) > 0,
        Message.created_at >= week_ago, Message.created_at <= now,
    ).scalar() or 0

    # 对话统计
    total_conversations = db.query(func.count(Conversation.id)).scalar() or 0
    today_conversations = db.query(func.count(Conversation.id)).filter(
        Conversation.created_at >= today_start, Conversation.created_at < today_end,
        Conversation.created_at <= now
    ).scalar() or 0

    # 消息统计
    total_messages = db.query(func.count(Message.id)).scalar() or 0
    tokens_result = db.query(
        func.sum(Message.prompt_tokens),
        func.sum(Message.completion_tokens)
    ).first()
    total_prompt_tokens = tokens_result[0] or 0
    total_completion_tokens = tokens_result[1] or 0

    # 反馈统计
    pending_feedbacks = db.query(func.count(Feedback.id)).filter(
        Feedback.status == "pending"
    ).scalar() or 0

    # 产品核心转化指标。分母为 0 时返回 0，避免前端出现不可解释的空值。
    new_user_cutoff = month_ago
    new_users = db.query(func.count(User.id)).filter(
        User.created_at >= new_user_cutoff, User.created_at <= now
    ).scalar() or 0
    activated_new_users = db.query(func.count(func.distinct(User.id))).join(
        Conversation, Conversation.user_id == User.id
    ).filter(User.created_at >= new_user_cutoff, User.created_at <= now).scalar() or 0

    conversations_with_user_messages = db.query(
        Message.conversation_id
    ).filter(Message.role == "user", func.length(func.trim(Message.content)) > 0).group_by(Message.conversation_id).subquery()
    conversations_with_followup = db.query(
        Message.conversation_id
    ).filter(Message.role == "user", func.length(func.trim(Message.content)) > 0).group_by(Message.conversation_id).having(
        func.count(Message.id) >= 2
    ).subquery()
    interpreted_conversations = db.query(func.count()).select_from(
        conversations_with_user_messages
    ).scalar() or 0
    followed_up_conversations = db.query(func.count()).select_from(
        conversations_with_followup
    ).scalar() or 0

    # 完整观察 168 小时；仅非空 user 消息算复访，排除自动生成的回复。
    cohort_start = now - timedelta(days=37)
    cohort_end = now - timedelta(days=7)
    eligible_users = db.query(User.id, User.created_at).filter(
        User.created_at >= cohort_start,
        User.created_at <= cohort_end,
    ).all()
    registrations = dict(eligible_users)
    returned_ids = set()
    if registrations:
        # 一次查询代替每个用户一次查询，并仅加载复访判断所需字段。
        candidates = db.query(Message.user_id, Message.created_at).join(
            User, Message.user_id == User.id,
        ).filter(
            User.created_at >= cohort_start, User.created_at <= cohort_end,
            Message.role == "user", func.length(func.trim(Message.content)) > 0,
            Message.created_at >= cohort_start + timedelta(days=1),
            Message.created_at <= now,
        ).all()
        returned_ids = {
            user_id for user_id, sent_at in candidates
            if is_return_visit(registrations[user_id], sent_at)
        }
    retained_users = len(returned_ids)

    paid_users = db.query(func.count(func.distinct(Order.user_id))).filter(
        Order.status == "PAID"
    ).scalar() or 0

    def rate(numerator: int, denominator: int) -> float:
        return round(numerator * 100 / denominator, 2) if denominator else 0.0

    return {
        "meta": {
            "version": "overview-2", "timezone": "Asia/Shanghai",
            "as_of": now.isoformat() + "Z",
            "scope": "全部历史账号，尚未排除测试账号和历史来源；解读完成率暂未采集",
        },
        "users": {
            "total": total_users,
            "today": today_users,
            "this_week": week_users,
            "this_month": month_users,
            "active_7d": active_users
        },
        "conversations": {
            "total": total_conversations,
            "today": today_conversations
        },
        "messages": {
            "total": total_messages,
            "tokens_used": total_prompt_tokens + total_completion_tokens,
            "prompt_tokens": total_prompt_tokens,
            "completion_tokens": total_completion_tokens
        },
        "feedbacks": {
            "pending": pending_feedbacks
        },
        "rates": {
            "new_user_activation": rate(activated_new_users, new_users),
            "first_read_followup": rate(followed_up_conversations, interpreted_conversations),
            "retention_7d": rate(retained_users, len(eligible_users)),
            "paid_conversion": rate(paid_users, total_users),
            "samples": {
                "new_users": new_users,
                "interpreted_conversations": interpreted_conversations,
                "retention_cohort": len(eligible_users),
                "paid_users": paid_users,
                "activated_new_users": activated_new_users,
                "followed_up_conversations": followed_up_conversations,
                "retained_users": retained_users,
            }
        }
    }


@router.get("/users/trend")
async def get_users_trend(
    period: str = Query("30d", pattern="^(7d|30d|90d)$"),
    db: Session = Depends(get_db),
    _admin: User = Depends(get_admin_user)
):
    """获取用户注册趋势"""
    logger.info("get_users_trend_request", period=period)

    days = int(period.replace("d", ""))
    now = utc_now()
    start, end = calendar_window(now, days)
    local_date = func.date(func.timestampadd(text("HOUR"), 8, User.created_at))
    results = db.query(
        local_date.label("date"), func.count(User.id).label("count")
    ).filter(
        User.created_at >= start, User.created_at < end,
        User.created_at <= now,
    ).group_by(local_date).order_by(local_date).all()
    counts = {str(row.date): row.count for row in results}
    first_day = (start + timedelta(hours=8)).date()
    data = [
        {"date": str(first_day + timedelta(days=i)),
         "count": counts.get(str(first_day + timedelta(days=i)), 0)}
        for i in range(days)
    ]

    return {
        "period": period,
        "data": data
    }


@router.get("/users/source")
async def get_users_source(
    db: Session = Depends(get_db),
    _admin: User = Depends(get_admin_user)
):
    """获取用户来源分布"""
    logger.info("get_users_source_request")

    results = db.query(
        User.source,
        func.count(User.id).label("count")
    ).group_by(
        User.source
    ).all()

    data = []
    for r in results:
        source = r.source or "unknown"
        # 标准化来源名称
        if source == "miniapp":
            source_label = "小程序"
        elif source == "web":
            source_label = "网页"
        else:
            source_label = source
        data.append({
            "source": source,
            "label": source_label,
            "count": r.count
        })

    return {"data": data}


@router.get("/conversations/trend")
async def get_conversations_trend(
    period: str = Query("7d", pattern="^(7d|30d|90d)$"),
    db: Session = Depends(get_db),
    _admin: User = Depends(get_admin_user)
):
    """获取对话趋势"""
    logger.info("get_conversations_trend_request", period=period)

    days = int(period.replace("d", ""))
    now = utc_now()
    start, end = calendar_window(now, days)
    local_date = func.date(func.timestampadd(text("HOUR"), 8, Conversation.created_at))
    results = db.query(
        local_date.label("date"), func.count(Conversation.id).label("count")
    ).filter(
        Conversation.created_at >= start, Conversation.created_at < end,
        Conversation.created_at <= now,
    ).group_by(local_date).order_by(local_date).all()
    counts = {str(row.date): row.count for row in results}
    first_day = (start + timedelta(hours=8)).date()
    data = [
        {"date": str(first_day + timedelta(days=i)),
         "count": counts.get(str(first_day + timedelta(days=i)), 0)}
        for i in range(days)
    ]

    return {
        "period": period,
        "data": data
    }


# ==================== 用户配额管理 ====================

class SetQuotaRequest(BaseModel):
    """设置用户配额请求"""
    total_quota: int = Field(..., description="总配额，-1 表示无限制")
    period: str = Field("never", description="重置周期: daily, monthly, never")
    source: str = Field("admin_grant", description="来源: free, paid, admin_grant")


class QuotaInfo(BaseModel):
    """配额信息"""
    type: str
    total: int
    used: int
    remaining: int
    is_unlimited: bool
    period: str
    source: str


class UserStatsDetail(BaseModel):
    """用户详细统计"""
    user_id: int
    email: Optional[str]
    nickname: Optional[str]
    quotas: List[QuotaInfo]
    usage: dict
    conversations_count: int
    messages_count: int
    created_at: datetime
    last_login_at: Optional[datetime]


class UserRankingItem(BaseModel):
    """用户排行榜项"""
    user_id: int
    email: Optional[str]
    nickname: Optional[str]
    value: int  # 排序值（对话数/消息数/token数等）


@router.get("/users/{user_id}/stats")
async def get_user_stats(
    user_id: int,
    db: Session = Depends(get_db),
    _admin: User = Depends(get_admin_user)
):
    """获取指定用户的详细统计"""
    logger.info("get_user_stats_request", user_id=user_id)

    # 查询用户
    user = db.query(User).get(user_id)
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=localized_message("api_a82de572ccd7eb"))

    # 获取配额和使用统计
    stats = QuotaService.get_user_stats(db, user_id)

    # 对话数
    conversations_count = db.query(func.count(Conversation.id)).filter(
        Conversation.user_id == user_id
    ).scalar() or 0

    # 消息数
    messages_count = db.query(func.count(Message.id)).filter(
        Message.user_id == user_id
    ).scalar() or 0

    return {
        "user_id": user_id,
        "email": user.email,
        "nickname": user.nickname,
        "quotas": stats["quotas"],
        "usage": stats["usage"],
        "conversations_count": conversations_count,
        "messages_count": messages_count,
        "created_at": user.created_at,
        "last_login_at": user.last_login_at,
    }


@router.post("/users/{user_id}/quota")
async def set_user_quota(
    user_id: int,
    req: SetQuotaRequest,
    quota_type: str = Query("chat", description="配额类型"),
    db: Session = Depends(get_db_tx),
    _admin: User = Depends(get_admin_user)
):
    """设置用户配额"""
    logger.info("set_user_quota_request", user_id=user_id, quota_type=quota_type, req=req.model_dump())

    # 检查用户是否存在
    user = db.query(User).get(user_id)
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=localized_message("api_a82de572ccd7eb"))

    # 设置配额
    quota = QuotaService.set_user_quota(
        db=db,
        user_id=user_id,
        quota_type=quota_type,
        total_quota=req.total_quota,
        period=req.period,
        source=req.source,
    )

    return {
        "success": True,
        "quota": {
            "type": quota.quota_type,
            "total": quota.total_quota,
            "used": quota.used_quota,
            "remaining": quota.remaining,
            "is_unlimited": quota.is_unlimited,
            "period": quota.period,
            "source": quota.source,
        }
    }


@router.get("/users/ranking")
async def get_users_ranking(
    order_by: str = Query("conversations", pattern="^(conversations|messages|tokens)$"),
    limit: int = Query(20, ge=1, le=100),
    db: Session = Depends(get_db),
    _admin: User = Depends(get_admin_user)
):
    """获取用户使用排行榜"""
    logger.info("get_users_ranking_request", order_by=order_by, limit=limit)

    if order_by == "conversations":
        # 按对话数排序
        results = db.query(
            User.id,
            User.email,
            User.nickname,
            func.count(Conversation.id).label("value")
        ).outerjoin(
            Conversation, User.id == Conversation.user_id
        ).group_by(
            User.id
        ).order_by(
            desc("value")
        ).limit(limit).all()

    elif order_by == "messages":
        # 按消息数排序
        results = db.query(
            User.id,
            User.email,
            User.nickname,
            func.count(Message.id).label("value")
        ).outerjoin(
            Message, User.id == Message.user_id
        ).group_by(
            User.id
        ).order_by(
            desc("value")
        ).limit(limit).all()

    else:  # tokens
        # 按 token 消耗排序
        results = db.query(
            User.id,
            User.email,
            User.nickname,
            (func.coalesce(func.sum(Message.prompt_tokens), 0) +
             func.coalesce(func.sum(Message.completion_tokens), 0)).label("value")
        ).outerjoin(
            Message, User.id == Message.user_id
        ).group_by(
            User.id
        ).order_by(
            desc("value")
        ).limit(limit).all()

    data = [
        {
            "user_id": r.id,
            "email": r.email,
            "nickname": r.nickname,
            "value": r.value or 0,
        }
        for r in results
    ]

    return {
        "order_by": order_by,
        "limit": limit,
        "data": data
    }
