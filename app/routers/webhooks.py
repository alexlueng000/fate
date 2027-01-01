# app/routers/webhooks.py
from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import JSONResponse, PlainTextResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.logging import get_logger
from app.db import get_db_tx
from app.models import WebhookLog, Order, Refund
from app.services import payments as pay_service
from app.services.membership_service import apply_paid_product
from app.services.refunds import WeChatRefundError, sync_refund_state
from app.config import settings

# cryptography for RSA verify & AES-GCM decrypt
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding as asy_padding
from cryptography.hazmat.primitives.serialization import load_pem_public_key
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

router = APIRouter(prefix="/webhooks", tags=["webhooks"])
logger = get_logger("webhooks")

# 运行模式：prod 严格校验；dev 跳过校验便于联调
PAY_MODE: str = getattr(settings, "wechat_pay_mode", "dev")  # 'prod' or 'dev'

# v3 key（32字节）与平台公钥（PEM 文本或路径）
API_V3_KEY: Optional[str] = getattr(settings, "wechat_api_v3_key", None)
PLATFORM_PUBKEY_PEM: Optional[str] = getattr(settings, "wechat_platform_public_key_pem", None)
PLATFORM_PUBKEY_PATH: Optional[str] = getattr(settings, "wechat_platform_public_key_path", None)


@dataclass
class WxHeaders:
    timestamp: str
    nonce: str
    signature: str
    serial: str


def _load_platform_pubkey() -> Optional[bytes]:
    if PLATFORM_PUBKEY_PEM:
        return PLATFORM_PUBKEY_PEM.encode("utf-8")
    if PLATFORM_PUBKEY_PATH:
        with open(PLATFORM_PUBKEY_PATH, "rb") as f:
            return f.read()
    return None


def _verify_signature(headers: WxHeaders, body: bytes) -> None:
    pem = _load_platform_pubkey()
    if not pem:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="WeChat platform public key not configured",
        )

    message = f"{headers.timestamp}\n{headers.nonce}\n{body.decode('utf-8')}\n".encode("utf-8")
    public_key = load_pem_public_key(pem)  # type: ignore[arg-type]
    try:
        public_key.verify(
            base64.b64decode(headers.signature),
            message,
            asy_padding.PKCS1v15(),
            hashes.SHA256(),
        )
    except Exception:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid WeChat Pay signature")


def _decrypt_resource(resource: dict) -> dict:
    if not API_V3_KEY:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="WeChat APIv3 key not configured",
        )

    try:
        key = API_V3_KEY.encode("utf-8")
        ciphertext = base64.b64decode(resource["ciphertext"])
        aad = resource.get("associated_data", "")
        nonce = resource["nonce"].encode("utf-8")
        aesgcm = AESGCM(key)
        plaintext = aesgcm.decrypt(nonce, ciphertext, aad.encode("utf-8") if aad else None)
        return json.loads(plaintext.decode("utf-8"))
    except Exception:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Failed to decrypt WeChat resource")


def _log_webhook(db: Session, *, source: str, event_type: Optional[str], payload_text: str, processed: bool) -> None:
    log = WebhookLog(source=source, event_type=event_type, payload=payload_text, processed=processed)
    db.add(log)
    db.flush()


@router.post("/wechatpay")
async def wechatpay_callback(request: Request, db: Session = Depends(get_db_tx)):
    """
    微信支付 v3 回调：
    - prod：验签 + 解密；仅处理 TRANSACTION.SUCCESS
    - dev ：跳过验签解密，直接按 body 处理（便于联调）
    成功时：标记支付成功 + 授予权益
    """
    if PAY_MODE != "prod" and not (settings.app_env == "development" and settings.allow_simulated_payments):
        raise HTTPException(404, "Not found")
    body_bytes = await request.body()
    payload_text = body_bytes.decode("utf-8") or "{}"

    headers = WxHeaders(
        timestamp=request.headers.get("Wechatpay-Timestamp", ""),
        nonce=request.headers.get("Wechatpay-Nonce", ""),
        signature=request.headers.get("Wechatpay-Signature", ""),
        serial=request.headers.get("Wechatpay-Serial", ""),
    )

    try:
        if PAY_MODE == "prod":
            # 1) 验签
            _verify_signature(headers, body_bytes)
            # 2) 解密
            outer = json.loads(payload_text)
            event_type = outer.get("event_type")
            resource = outer.get("resource") or {}
            resource_plain = _decrypt_resource(resource)

            processed = False
            if event_type == "TRANSACTION.SUCCESS":
                out_trade_no = resource_plain.get("out_trade_no")
                transaction_id = resource_plain.get("transaction_id")
                if not out_trade_no or not transaction_id:
                    raise HTTPException(status_code=400, detail="Invalid transaction payload")

                # 找订单
                order = db.query(Order).filter(Order.out_trade_no == str(out_trade_no)).with_for_update().first()  # type: ignore
                if not order:
                    raise HTTPException(status_code=404, detail="Order not found")

                if resource_plain.get("mchid") != settings.wechat_pay_mchid:
                    raise HTTPException(400, "Merchant mismatch")
                if (resource_plain.get("amount") or {}).get("currency") != order.currency:
                    raise HTTPException(400, "Currency mismatch")
                paid_amount = (resource_plain.get("amount") or {}).get("total")
                if paid_amount != order.amount_cents:
                    raise HTTPException(status_code=400, detail="Payment amount mismatch")

                payment = pay_service.get_latest_payment_for_order(db, order.id)
                if payment and payment.channel.startswith("ALIPAY_"):
                    raise HTTPException(400, "Payment channel mismatch")
                if order.status != "CREATED":
                    return {"code": "SUCCESS", "message": "already processed"}

                # 支付成功
                pay_service.mark_success(db, order=order, transaction_id=str(transaction_id), raw=payload_text)

                # ✅ 发放权益（套餐内含 bazi / liuyao 多类型次数）
                apply_paid_product(db, user_id=order.user_id, product=order.product, order=order, source="purchase")  # type: ignore[arg-type]

                processed = True

            _log_webhook(db, source="WECHAT", event_type=outer.get("event_type"), payload_text=payload_text, processed=processed)
            return {"code": "SUCCESS", "message": "成功" if processed else "ignored"}

        else:
            # 开发模式：允许直接传 {"out_trade_no":"...", "transaction_id":"..."}
            data = json.loads(payload_text)
            out_trade_no = data.get("out_trade_no")
            transaction_id = data.get("transaction_id", "dev_txn")
            event_type = data.get("event_type", "TRANSACTION.SUCCESS")

            processed = False
            if event_type == "TRANSACTION.SUCCESS" and out_trade_no:
                order = db.query(Order).filter(Order.out_trade_no == str(out_trade_no)).with_for_update().first()  # type: ignore
                if not order:
                    raise HTTPException(status_code=404, detail="Order not found")

                payment = pay_service.get_latest_payment_for_order(db, order.id)
                if payment and payment.channel.startswith("ALIPAY_"):
                    raise HTTPException(400, "Payment channel mismatch")
                if order.status != "CREATED":
                    return {"code": "SUCCESS", "message": "already processed"}
                pay_service.mark_success(db, order=order, transaction_id=str(transaction_id), raw=payload_text)

                # ✅ 发放权益（开发模式同样执行；套餐多类型次数）
                apply_paid_product(db, user_id=order.user_id, product=order.product, order=order, source="purchase")  # type: ignore[arg-type]

                processed = True

            _log_webhook(db, source="WECHAT", event_type=event_type, payload_text=payload_text, processed=processed)
            return {"code": "SUCCESS", "message": "dev processed" if processed else "dev ignored"}

    except HTTPException as e:
        db.rollback()
        logger.warning(
            "wechatpay_callback_failed",
            status_code=e.status_code,
            detail=e.detail,
            headers={
                "Wechatpay-Timestamp": headers.timestamp,
                "Wechatpay-Nonce": headers.nonce,
                "Wechatpay-Serial": headers.serial,
            },
        )
        try:
            _log_webhook(db, source="WECHAT", event_type=None, payload_text=payload_text, processed=False)
        finally:
            return JSONResponse(
                status_code=e.status_code,
                content={
                    "code": "FAIL",
                    "message": e.detail if isinstance(e.detail, str) else "error",
                },
            )
    except Exception as e:
        db.rollback()
        logger.exception("wechatpay_callback_unhandled_error", error=str(e))
        try:
            _log_webhook(db, source="WECHAT", event_type=None, payload_text=payload_text, processed=False)
        finally:
            return JSONResponse(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                content={"code": "FAIL", "message": "internal error"},
            )


@router.post("/wechatpay/refund")
async def wechatpay_refund_callback(
    request: Request,
    db: Session = Depends(get_db_tx),
):
    """Verify, decrypt, and idempotently persist a WeChat refund notification."""

    if PAY_MODE != "prod" and not (settings.app_env == "development" and settings.allow_simulated_payments):
        raise HTTPException(404, "Not found")
    body_bytes = await request.body()
    payload_text = body_bytes.decode("utf-8") or "{}"
    headers = WxHeaders(
        timestamp=request.headers.get("Wechatpay-Timestamp", ""),
        nonce=request.headers.get("Wechatpay-Nonce", ""),
        signature=request.headers.get("Wechatpay-Signature", ""),
        serial=request.headers.get("Wechatpay-Serial", ""),
    )

    try:
        if PAY_MODE == "prod":
            _verify_signature(headers, body_bytes)
            outer = json.loads(payload_text)
            event_type = str(outer.get("event_type") or "")
            if event_type not in {
                "REFUND.SUCCESS",
                "REFUND.CLOSED",
                "REFUND.ABNORMAL",
            }:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Unsupported refund event type",
                )
            data = _decrypt_resource(outer.get("resource") or {})
            data.setdefault("refund_status", event_type.removeprefix("REFUND."))
        else:
            data = json.loads(payload_text)
            event_type = str(data.get("event_type") or "REFUND.SUCCESS")
            data.setdefault("refund_status", event_type.removeprefix("REFUND."))

        out_refund_no = str(data.get("out_refund_no") or "")
        if not out_refund_no:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Missing out_refund_no",
            )

        refund = db.execute(
            select(Refund)
            .where(Refund.out_refund_no == out_refund_no)
            .with_for_update()
        ).scalars().first()
        if not refund:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Refund not found",
            )

        callback_trade_no = data.get("out_trade_no")
        if callback_trade_no and callback_trade_no != refund.order.out_trade_no:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Refund order number mismatch",
            )

        amount = data.get("amount") or {}
        callback_refund = amount.get("refund")
        callback_total = amount.get("total")
        callback_currency = amount.get("currency")
        if callback_refund is not None and callback_refund != refund.refund_cents:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Refund amount mismatch",
            )
        if callback_total is not None and callback_total != refund.total_cents:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Refund total amount mismatch",
            )
        if callback_currency is not None and callback_currency != refund.currency:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Refund currency mismatch",
            )

        sync_refund_state(
            db,
            refund=refund,
            data=data,
            raw_response=payload_text,
        )
        _log_webhook(
            db,
            source="WECHAT_REFUND",
            event_type=event_type,
            payload_text=payload_text,
            processed=True,
        )
        return {"code": "SUCCESS", "message": "成功"}

    except (HTTPException, WeChatRefundError) as exc:
        status_code = (
            exc.status_code if isinstance(exc, HTTPException) else status.HTTP_400_BAD_REQUEST
        )
        detail = exc.detail if isinstance(exc, HTTPException) else str(exc)
        logger.warning(
            "wechatpay_refund_callback_failed",
            status_code=status_code,
            detail=detail,
            serial=headers.serial,
        )
        _log_webhook(
            db,
            source="WECHAT_REFUND",
            event_type=None,
            payload_text=payload_text,
            processed=False,
        )
        return JSONResponse(
            status_code=status_code,
            content={"code": "FAIL", "message": detail},
        )
    except Exception as exc:
        logger.exception("wechatpay_refund_callback_unhandled_error", error=str(exc))
        _log_webhook(
            db,
            source="WECHAT_REFUND",
            event_type=None,
            payload_text=payload_text,
            processed=False,
        )
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"code": "FAIL", "message": "internal error"},
        )


@router.post("/alipay", response_class=PlainTextResponse)
async def alipay_callback(request: Request, db: Session = Depends(get_db_tx)):
    from urllib.parse import parse_qsl
    from app.services import alipay

    # Keep accepting signed notifications after closing new sales.
    if not (settings.alipay_app_id and settings.alipay_seller_id and settings.alipay_public_key_path):
        raise HTTPException(404, "Not found")
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/x-www-form-urlencoded":
        raise HTTPException(415, "Expected form data")
    try:
        pairs = parse_qsl((await request.body()).decode(), keep_blank_values=True,
                          strict_parsing=True, errors="strict", max_num_fields=128)
    except ValueError as exc:
        raise HTTPException(400, "Invalid form data") from exc
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise HTTPException(400, "Duplicate fields")
    alipay.settle(db, fields)
    return "success"
