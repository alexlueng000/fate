"""Alipay website payments, public-key mode. Never trust the browser return as proof of payment."""
import base64
import json
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from fastapi import HTTPException
from sqlalchemy import select

from app.config import settings
from app.models import Order
from app.services import payments
from app.services.membership_service import apply_paid_product

METHODS = {
    "alipay_pc": ("alipay.trade.page.pay", "FAST_INSTANT_TRADE_PAY"),
    "alipay_h5": ("alipay.trade.wap.pay", "QUICK_WAP_WAY"),
}


def public_key():
    key = serialization.load_pem_public_key(Path(settings.alipay_public_key_path).read_bytes())
    if not isinstance(key, rsa.RSAPublicKey) or key.key_size < 2048:
        raise ValueError("Invalid Alipay public key")
    return key


def private_key():
    path = Path(settings.alipay_private_key_path)
    info = path.stat()
    return _read_private(path, info.st_ino, info.st_mtime_ns)


@lru_cache(maxsize=1)
def _read_private(path, inode, modified):
    # Avoid parsing the private key on each public catalog read. Reload on key rotation.
    key = serialization.load_pem_private_key(path.read_bytes(), password=None)
    if not isinstance(key, rsa.RSAPrivateKey) or key.key_size < 2048:
        raise ValueError("Invalid merchant private key")
    return key


def channels():
    enabled = [name for name in METHODS if getattr(settings, name + "_approved")]
    if settings.allow_simulated_payments or not enabled or not settings.alipay_app_id or not settings.alipay_seller_id:
        return []
    try:
        origin = urlsplit(settings.alipay_site_origin)
        notify = urlsplit(settings.alipay_notify_url)
        if origin.path not in ("", "/") or any(
            u.scheme != "https" or not u.hostname or u.username or u.query or u.fragment
            for u in (origin, notify)
        ):
            return []
        public_key()
        private_key()
    except (ValueError, TypeError, OSError, UnsupportedAlgorithm):
        return []
    return enabled


def canonical(fields):
    return "&".join(f"{k}={v}" for k, v in sorted(fields.items()) if v != "").encode()


def checkout_fields(order, cid, channel):
    method, product_code = METHODS[channel]
    fields = {
        "app_id": settings.alipay_app_id, "method": method, "charset": "utf-8",
        "sign_type": "RSA2", "version": "1.0",
        "timestamp": datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S"),
        "notify_url": settings.alipay_notify_url,
        "return_url": f"{settings.alipay_site_origin.rstrip('/')}/reading/{cid}?ali_order={order.id}",
        "biz_content": json.dumps({
            "out_trade_no": order.out_trade_no, "product_code": product_code,
            "total_amount": f"{Decimal(order.amount_cents) / 100:.2f}",
            "subject": order.product.name, "seller_id": settings.alipay_seller_id,
        }, ensure_ascii=False, separators=(",", ":")),
    }
    signature = private_key().sign(canonical(fields), padding.PKCS1v15(), hashes.SHA256())
    return {**fields, "sign": base64.b64encode(signature).decode()}


def settle(db, fields):
    fields = fields.copy()
    if fields.pop("sign_type", None) != "RSA2":
        raise HTTPException(400, "Invalid signature type")
    try:
        signature = base64.b64decode(fields.pop("sign", ""), validate=True)
        public_key().verify(signature, canonical(fields), padding.PKCS1v15(), hashes.SHA256())
    except (InvalidSignature, ValueError) as exc:
        raise HTTPException(400, "Invalid signature") from exc
    if fields.get("app_id") != settings.alipay_app_id or fields.get("seller_id") != settings.alipay_seller_id:
        raise HTTPException(400, "Merchant mismatch")
    trade = fields.get("trade_no", "")
    amount = fields.get("total_amount", "")
    if not re.fullmatch(r"[0-9]{1,64}", trade) or not re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1,2})?", amount):
        raise HTTPException(400, "Invalid transaction")
    order = db.scalar(select(Order).where(Order.out_trade_no == fields.get("out_trade_no")).with_for_update())
    if not order or order.currency != "CNY" or Decimal(amount) * 100 != order.amount_cents:
        raise HTTPException(400, "Order mismatch")
    pay = payments.get_latest_payment_for_order(db, order.id)
    if not pay or pay.channel.lower() not in METHODS or (pay.transaction_id and pay.transaction_id != trade):
        raise HTTPException(400, "Payment mismatch")
    status = fields.get("trade_status")
    if status == "TRADE_CLOSED":
        if order.status == "CREATED" and pay.status == "PENDING":
            order.status, pay.status, pay.transaction_id = "CANCELED", "FAIL", trade
        elif order.status == "PAID":
            # A previously paid, now closed trade needs refund reconciliation.
            raise HTTPException(409, "Reconcile refund with merchant")
        return
    if status not in ("TRADE_SUCCESS", "TRADE_FINISHED"):
        return
    if order.status in ("PAID", "REFUNDED") and pay.transaction_id == trade:
        return
    if order.status != "CREATED" or pay.status != "PENDING":
        raise HTTPException(409, "Check settlement manually")
    payments.mark_success(db, order=order, transaction_id=trade, raw=fields["trade_status"])
    apply_paid_product(db, user_id=order.user_id, product=order.product, order=order, source="purchase")
