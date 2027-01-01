# app/routers/payments.py
from __future__ import annotations

import httpx

from app.services import reading_entry, wechat_jsapi as jsapi_service
from app.services.reading_sales import check_purchase, pending_checkout, require_on_sale
from app.schemas import (WeChatJsapiAuthorizeIn, WeChatJsapiAuthorizeOut,
                         WeChatJsapiCheckoutIn, WeChatJsapiCheckoutOut)

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from app.db import get_db_tx
from app.deps import get_current_user
from app.schemas import (
    PaymentPrepayCreate,
    PaymentOut,
    SimulatePaymentIn,
    SimulatePaymentOut,
    QuotaSnapshot,
    WeChatNativeCheckoutIn,
    WeChatNativeCheckoutOut,
)
from app.services import payments as pay_service
from app.services import orders as order_service
from app.services.membership_service import apply_paid_product
from app.services.products import get_by_code
from app.services.quota import QuotaService
from app.models import User

router = APIRouter(prefix="/payments", tags=["payments"])


@router.post("/wechat/native", response_model=WeChatNativeCheckoutOut, status_code=status.HTTP_201_CREATED)
def create_wechat_native_checkout(
    body: WeChatNativeCheckoutIn,
    db: Session = Depends(get_db_tx),
    current_user: User = Depends(get_current_user),
) -> WeChatNativeCheckoutOut:
    product = check_purchase(db, current_user.id, "native", body.product_code, body.conversation_id, body.expected_price_cents, lock=True)
    pending = pending_checkout(db, current_user.id, body.conversation_id, product, "WECHAT_NATIVE")
    entry = reading_entry.checkout_entry(db, current_user.id, body.conversation_id, product.code, product.price_cents, body.entry_id, pending)
    if pending:
        order, payment = pending
    else:
        order = order_service._create_order(db, user=current_user, product=product, conversation_id=body.conversation_id)
        reading_entry.attach(db, entry, order)
        try:
            payment = pay_service.create_wechat_native_prepay(db, order=order)
        except (ValueError, httpx.HTTPError) as exc:
            raise HTTPException(502, "微信下单未确认，请稍后查看订单。") from exc

    return WeChatNativeCheckoutOut(order=order, payment=payment, code_url=payment.pay_url or "")


@router.post("/prepay", response_model=PaymentOut, status_code=status.HTTP_201_CREATED)
def create_prepay(
    body: PaymentPrepayCreate,
    db: Session = Depends(get_db_tx),
    current_user: User = Depends(get_current_user),
) -> PaymentOut:
    raise HTTPException(410, "旧版预支付已停止，请从解读记录选择问题。")


@router.post("/simulate", response_model=SimulatePaymentOut, status_code=status.HTTP_201_CREATED)
def simulate_payment(
    body: SimulatePaymentIn,
    db: Session = Depends(get_db_tx),
    current_user: User = Depends(get_current_user),
) -> SimulatePaymentOut:
    """
    模拟支付（开发/演示用）：
    - 直接根据 product_code 创建订单 → 标记 PAID → 发放配额
    - 不走真实微信/支付宝渠道；transaction_id 形如 sim_<order_id>
    - 任意登录用户均可调用（生产环境收紧策略请见 §5b）
    """
    from app.config import settings
    if settings.app_env != "development" or not settings.allow_simulated_payments:
        raise HTTPException(status_code=404, detail="Not found")
    require_on_sale(body.product_code)
    product = get_by_code(db, body.product_code, active_only=True)
    if not product:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="商品不存在或已下架")
    require_on_sale(product.code)

    # 1) 建单
    order = order_service._create_order(db, user=current_user, product=product)  # noqa: SLF001

    # 2) 标记成功（mark_success 内部会自动补一条 Payment 记录，channel=UNKNOWN）
    pay_service.mark_success(
        db,
        order=order,
        transaction_id=f"sim_{order.id}",
        raw="simulate",
    )

    # 3) 发放权益；会员商品会同时开通/续期会员有效期
    membership, granted_raw = apply_paid_product(
        db,
        user_id=current_user.id,
        product=product,
        order=order,
        source="simulate",
    )
    label_map = {"chat": "bazi", "liuyao_chat": "liuyao"}
    granted = {label_map.get(key, key): value for key, value in granted_raw.items()}

    # 4) 返回最新配额快照
    stats = QuotaService.get_user_stats(db, current_user.id)
    quotas = [QuotaSnapshot(**q) for q in stats.get("quotas", [])]

    return SimulatePaymentOut(
        order_id=order.id,
        product_code=product.code,
        membership_id=membership.id if membership else None,
        granted=granted,
        quotas=quotas,
    )


@router.post("/wechat/jsapi/authorize", response_model=WeChatJsapiAuthorizeOut)
def authorize_wechat_jsapi(
    body: WeChatJsapiAuthorizeIn,
    db: Session = Depends(get_db_tx),
    current_user: User = Depends(get_current_user),
):
    try:
        product = check_purchase(db, current_user.id, "jsapi", body.product_code, body.conversation_id,
                                 body.expected_price_cents, lock=True)
        if body.entry_id:
            pending = pending_checkout(db, current_user.id, body.conversation_id, product, "WECHAT_JSAPI")
            reading_entry.checkout_entry(db, current_user.id, body.conversation_id, body.product_code,
                                         product.price_cents, body.entry_id, pending)
        return jsapi_service.authorize(
            user_id=current_user.id, product_code=body.product_code, redirect_uri=body.redirect_uri,
            conversation_id=body.conversation_id, expected_price=body.expected_price_cents, entry_id=body.entry_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/wechat/jsapi", response_model=WeChatJsapiCheckoutOut, status_code=201)
def create_wechat_jsapi_checkout(
    body: WeChatJsapiCheckoutIn,
    db: Session = Depends(get_db_tx),
    current_user: User = Depends(get_current_user),
):
    try:
        jsapi_service.require_config()
        product_code = jsapi_service.validate_ticket(
            user_id=current_user.id, ticket=body.ticket, state=body.state,
            conversation_id=body.conversation_id, expected_price=body.expected_price_cents, entry_id=body.entry_id,
        )
        product = check_purchase(db, current_user.id, "jsapi", product_code, body.conversation_id, body.expected_price_cents, lock=True)
        pending = pending_checkout(db, current_user.id, body.conversation_id, product, "WECHAT_JSAPI")
        entry = reading_entry.checkout_entry(db, current_user.id, body.conversation_id, product.code, product.price_cents, body.entry_id, pending)
        if pending:
            order, payment = pending
            params = jsapi_service.payment_params(payment.prepay_id)
        else:
            openid = jsapi_service.exchange_openid(body.code)
            order = order_service._create_order(db, user=current_user, product=product, conversation_id=body.conversation_id)
            reading_entry.attach(db, entry, order)
            payment, params = jsapi_service.create_prepay(db, order=order, openid=openid)
        return WeChatJsapiCheckoutOut(order=order, payment=payment, pay_params=params)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail="微信服务连接失败，请稍后重试。") from exc


@router.post("/alipay/{channel}", status_code=201)
def create_alipay_checkout(channel: str, body: WeChatNativeCheckoutIn,
                           db: Session = Depends(get_db_tx), current_user: User = Depends(get_current_user)):
    from app.models import Payment
    from app.services import alipay

    if channel not in alipay.METHODS or not body.conversation_id or not body.expected_price_cents or not body.entry_id:
        raise HTTPException(422, "请先确认商品、价格和解读资料")
    uid, cid = current_user.id, body.conversation_id
    product = check_purchase(db, uid, channel, body.product_code, cid, body.expected_price_cents, lock=True)
    pending = pending_checkout(db, uid, cid, product, channel.upper())
    entry = reading_entry.checkout_entry(db, uid, cid, product.code, product.price_cents, body.entry_id, pending)
    if pending:
        order = pending.Order
    else:
        order = order_service._create_order(db, user=current_user, product=product, conversation_id=cid)
        reading_entry.attach(db, entry, order)
        db.add(Payment(order_id=order.id, channel=channel.upper(), status="PENDING"))
        db.flush()
    return {"order_id": order.id, "fields": alipay.checkout_fields(order, cid, channel)}
