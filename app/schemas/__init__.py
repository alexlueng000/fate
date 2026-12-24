from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field


# =========================
# 公用枚举
# =========================
class OrderStatus(str, Enum):
    CREATED = "CREATED"
    PAID = "PAID"
    REFUNDING = "REFUNDING"
    CANCELED = "CANCELED"
    PARTIALLY_REFUNDED = "PARTIALLY_REFUNDED"
    REFUNDED = "REFUNDED"


class PaymentStatus(str, Enum):
    PENDING = "PENDING"
    SUCCESS = "SUCCESS"
    FAIL = "FAIL"


class PayChannel(str, Enum):
    WECHAT_JSAPI = "WECHAT_JSAPI"
    WECHAT_NATIVE = "WECHAT_NATIVE"
    ALIPAY_PC = "ALIPAY_PC"
    ALIPAY_H5 = "ALIPAY_H5"


class RefundStatus(str, Enum):
    CREATED = "CREATED"
    PROCESSING = "PROCESSING"
    SUCCESS = "SUCCESS"
    CLOSED = "CLOSED"
    ABNORMAL = "ABNORMAL"
    FAILED = "FAILED"


# =========================
# Product
# =========================
class ProductOut(BaseModel):
    id: int
    code: str
    kind: str = "one_time"
    period: Optional[str] = None
    name: str
    price_cents: int
    currency: str = "CNY"
    quota_amount: int
    bazi_quota: int = 0
    liuyao_quota: int = 0
    description: Optional[str] = None
    features: Optional[Dict[str, Any]] = None
    active: bool

    model_config = dict(from_attributes=True)


class ProductGrantOut(BaseModel):
    id: int
    quota_type: str
    amount: int
    valid_days: Optional[int] = None

    model_config = dict(from_attributes=True)


class ProductDetailOut(ProductOut):
    grants: List[ProductGrantOut] = Field(default_factory=list)


# =========================
# Order
# =========================
class OrderCreate(BaseModel):
    product_code: Optional[str] = None


class OrderOut(BaseModel):
    id: int
    user_id: int
    product_id: int
    amount_cents: int
    currency: str
    status: OrderStatus
    out_trade_no: str
    created_at: datetime

    model_config = dict(from_attributes=True)


class AdminRefundCreate(BaseModel):
    reason: str = Field(..., min_length=1, max_length=256)


class RefundOut(BaseModel):
    id: int
    order_id: int
    user_id: int
    out_refund_no: str
    wechat_refund_id: Optional[str] = None
    refund_cents: int
    total_cents: int
    currency: str
    reason: Optional[str] = None
    status: RefundStatus
    requested_by: Optional[int] = None
    requested_at: datetime
    success_at: Optional[datetime] = None
    failure_code: Optional[str] = None
    failure_message: Optional[str] = None
    created_at: datetime
    updated_at: datetime

    model_config = dict(from_attributes=True)


class AdminOrderItem(BaseModel):
    id: int
    user_id: int
    user_email: Optional[str] = None
    user_phone: Optional[str] = None
    user_nickname: Optional[str] = None
    product_id: int
    product_code: str
    product_name: str
    product_kind: str
    amount_cents: int
    currency: str
    status: OrderStatus
    out_trade_no: str
    payment_channel: Optional[str] = None
    transaction_id: Optional[str] = None
    entitlement_trace: str
    refund: Optional[RefundOut] = None
    created_at: datetime


class AdminOrderListOut(BaseModel):
    items: List[AdminOrderItem]
    total: int
    page: int
    page_size: int


# =========================
# Payment
# =========================
class PaymentPrepayCreate(BaseModel):
    order_id: int
    channel: PayChannel


class PaymentOut(BaseModel):
    id: int
    order_id: int
    channel: PayChannel
    prepay_id: Optional[str] = None
    pay_url: Optional[str] = None   # 支付宝PC/H5支付跳转URL
    transaction_id: Optional[str] = None
    status: PaymentStatus
    raw: Optional[str] = None
    created_at: Optional[datetime] = None

    model_config = dict(from_attributes=True)


# =========================
# Entitlement
# =========================
class EntitlementOut(BaseModel):
    id: int
    user_id: int
    product_code: str
    granted_at: datetime

    model_config = dict(from_attributes=True)


# =========================
# Simulate Payment (开发/演示用)
# =========================
class SimulatePaymentIn(BaseModel):
    product_code: str = Field(..., description="商品编码，例如 basic_combo / premium_combo")


class QuotaSnapshot(BaseModel):
    """单条 quota 快照，用于购买后同步前端显示。"""
    type: str
    total: int
    used: int
    remaining: int
    is_unlimited: bool


class SimulatePaymentOut(BaseModel):
    order_id: int
    product_code: str
    membership_id: Optional[int] = None
    granted: Dict[str, int] = Field(
        default_factory=dict,
        description="本次发放明细，例如 {\"bazi\": 10, \"liuyao\": 3}",
    )
    quotas: List[QuotaSnapshot] = Field(default_factory=list)


class WeChatNativeCheckoutIn(BaseModel):
    entry_id: str | None = Field(None, pattern=r"^[a-f0-9]{32}$")
    expected_price_cents: int | None = Field(default=None, gt=0)
    conversation_id: int | None = Field(default=None, gt=0)
    product_code: str


class WeChatNativeCheckoutOut(BaseModel):
    order: OrderOut
    payment: PaymentOut
    code_url: str


class MembershipOut(BaseModel):
    id: int
    product_id: int
    status: str
    current_period_start: datetime
    current_period_end: datetime
    auto_renew: bool

    model_config = dict(from_attributes=True)


class MembershipMeOut(BaseModel):
    active: bool
    membership: Optional[MembershipOut] = None
    video_access: bool = False


class VideoLessonOut(BaseModel):
    id: int
    course_id: int
    slug: str
    title: str
    description: Optional[str] = None
    cover_url: Optional[str] = None
    duration_seconds: Optional[int] = None
    sort_order: int
    access_level: str
    provider: str
    is_active: bool

    model_config = dict(from_attributes=True)


class VideoCourseOut(BaseModel):
    id: int
    slug: str
    title: str
    subtitle: Optional[str] = None
    description: Optional[str] = None
    cover_url: Optional[str] = None
    sort_order: int
    is_active: bool
    lessons: List[VideoLessonOut] = Field(default_factory=list)

    model_config = dict(from_attributes=True)


class VideoPlayOut(BaseModel):
    lesson_id: int
    provider: str
    play_url: Optional[str] = None
    appID: Optional[int] = None
    fileID: Optional[str] = None
    psign: Optional[str] = None
    expires_at: Optional[int] = None


class VideoProgressIn(BaseModel):
    position_seconds: int = Field(0, ge=0)
    completed: bool = False


class VideoProgressOut(BaseModel):
    lesson_id: int
    last_position_seconds: int
    completed: bool
    last_watched_at: Optional[datetime] = None

    model_config = dict(from_attributes=True)


class WeChatJsapiAuthorizeIn(BaseModel):
    entry_id: str | None = Field(None, pattern=r"^[a-f0-9]{32}$")
    expected_price_cents: int | None = Field(default=None, gt=0)
    conversation_id: int | None = Field(default=None, gt=0)
    product_code: str = Field(min_length=1, max_length=128)
    redirect_uri: str = Field(max_length=512)


class WeChatJsapiAuthorizeOut(BaseModel):
    url: str
    state: str
    ticket: str


class WeChatJsapiCheckoutIn(BaseModel):
    entry_id: str | None = Field(None, pattern=r"^[a-f0-9]{32}$")
    expected_price_cents: int | None = Field(default=None, gt=0)
    conversation_id: int | None = Field(default=None, gt=0)
    code: str = Field(min_length=1, max_length=256)
    state: str = Field(min_length=1, max_length=128)
    ticket: str = Field(min_length=1, max_length=2048)


class WeChatJsapiCheckoutOut(BaseModel):
    order: OrderOut
    payment: PaymentOut
    code_url: str = ""
    pay_params: Dict[str, str]
