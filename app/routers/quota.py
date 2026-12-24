# app/routers/quota.py
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from pydantic import BaseModel

from app.db import get_db_tx
from app.deps import get_current_user
from app.models import User
from app.services.quota import QuotaService
from app.services import daily_quota

router = APIRouter(prefix="/quota", tags=["quota"])


class QuotaResponse(BaseModel):
    total: int
    used: int
    remaining: int
    is_unlimited: bool


class QuotaItem(BaseModel):
    """单一类型的配额（chat / liuyao_chat 等）。"""
    quota_type: str
    total: int
    used: int
    remaining: int
    is_unlimited: bool


class MyQuotasResponse(BaseModel):
    """当前用户全部配额。前端读取后按类型展示。"""
    chat: QuotaItem
    liuyao_chat: QuotaItem
    daily: dict | None = None
    legacy: dict | None = None
    resets_at: str | None = None


def _to_item(quota_type: str, quota) -> QuotaItem:
    return QuotaItem(
        quota_type=quota_type,
        total=quota.total_quota,
        used=quota.used_quota,
        remaining=quota.remaining,
        is_unlimited=quota.is_unlimited,
    )


@router.get("/me", response_model=QuotaResponse)
def get_my_quota(
    db: Session = Depends(get_db_tx),
    current_user: User = Depends(get_current_user),
) -> QuotaResponse:
    """
    获取当前用户的 chat 配额（保持兼容；新代码请使用 /quota/me/all）。
    """
    rules = daily_quota.policy(db, current_user.id)
    if rules:
        return QuotaResponse(**daily_quota.snapshot(db, current_user.id, rules[0])["chat"])
    quota = QuotaService.get_or_create_quota(db, current_user.id, "chat")

    return QuotaResponse(
        total=quota.total_quota,
        used=quota.used_quota,
        remaining=quota.remaining,
        is_unlimited=quota.is_unlimited,
    )


@router.get("/me/all", response_model=MyQuotasResponse)
def get_my_quotas(
    db: Session = Depends(get_db_tx),
    current_user: User = Depends(get_current_user),
) -> MyQuotasResponse:
    """
    返回当前用户的全部业务配额：八字（chat）+ 六爻（liuyao_chat）。
    兼容旧客户端，并为启用每日策略的用户返回三类独立次数和原余额。
    """
    rules = daily_quota.policy(db, current_user.id)
    if rules:
        return MyQuotasResponse(**daily_quota.snapshot(db, current_user.id, rules[0]))
    chat = QuotaService.get_or_create_quota(db, current_user.id, "chat")
    liuyao = QuotaService.get_or_create_quota(db, current_user.id, "liuyao_chat")

    return MyQuotasResponse(
        chat=_to_item("chat", chat),
        liuyao_chat=_to_item("liuyao_chat", liuyao),
    )
