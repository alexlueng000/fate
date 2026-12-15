"""Shared authentication limits and single-use proof of mailbox ownership."""
import hashlib
import hmac
import secrets
from functools import lru_cache

import redis
from fastapi import HTTPException, Request
from app.config import settings
from app.services.email import email_service


@lru_cache
def store():
    return redis.Redis.from_url(settings.redis_url, socket_timeout=3, socket_connect_timeout=3)


def key(*parts):
    return "web-auth:" + hmac.new(settings.jwt_secret.encode(), "\0".join(parts).encode(), hashlib.sha256).hexdigest()


def run(script, name, *args):
    try:
        return store().eval(script, 1, name, *args)
    except redis.RedisError as exc:
        raise HTTPException(503, "auth_unavailable") from exc


def limit(scope, value, maximum, seconds):
    count = run("""
        local n = redis.call('INCR', KEYS[1])
        if n == 1 then redis.call('EXPIRE', KEYS[1], ARGV[1]) end
        return n
    """, key(scope, value), seconds)
    if count > maximum:
        raise HTTPException(429, "auth_limited")


def limit_ip(request: Request, action, maximum):
    limit(action, request.client.host if request.client else "unknown", maximum, 600)


async def send_code(request, email, purpose, *, sms=None):
    limit_ip(request, "mail-ip", 30)
    limit("mail-minute", email, 1, 60)
    limit("mail-day", email, 10, 86400)
    code = f"{secrets.randbelow(1000000):06d}"
    name = key("challenge", purpose, email)
    digest = key("proof", purpose, email, code)
    run("""
        redis.call('HSET', KEYS[1], 'proof', ARGV[1], 'left', 5)
        return redis.call('EXPIRE', KEYS[1], 600)
    """, name, digest)
    action = ("永久刪除帳號及所有個人資料和對話" if purpose.startswith("delete:") else
              {"register": "註冊帳號", "login": "驗證登入", "google": "確認 Google 帳號"}[purpose])
    body = f"Fate Insight · {action}的驗證碼為 {code}，10 分鐘內有效。請勿分享。如非本人操作，請忽略此信。"
    if sms is not None:
        sent, _ = await sms.send_verification_code(email, code)
    else:
        sent = await email_service.send_email(email, f"Fate Insight · {action}", f"<p>{body}</p>", body)
    if not sent:
        run("""
            if redis.call('HGET', KEYS[1], 'proof') == ARGV[1] then redis.call('DEL', KEYS[1]) end
            return 0
        """, name, digest)
        raise HTTPException(503, "auth_unavailable" if sms is not None else "mail_unavailable")


def verify_code(email, purpose, code):
    # Compare, decrement and consume in one operation across all workers.
    accepted = run("""
        local proof = redis.call('HGET', KEYS[1], 'proof')
        if not proof then return 0 end
        if proof == ARGV[1] then
            redis.call('DEL', KEYS[1])
            return 1
        end
        if redis.call('HINCRBY', KEYS[1], 'left', -1) <= 0 then
            redis.call('DEL', KEYS[1])
        end
        return 0
    """, key("challenge", purpose, email), key("proof", purpose, email, code))
    if not accepted:
        raise HTTPException(400, "code_invalid")


def google_identity(credential, nonce):
    from google.auth.transport.requests import Request as GoogleRequest
    from google.auth.exceptions import GoogleAuthError, TransportError
    from google.oauth2.id_token import verify_oauth2_token
    from requests.exceptions import RequestException
    from pydantic import EmailStr, TypeAdapter

    if not settings.google_client_id:
        raise HTTPException(503, "google_unavailable")
    try:
        claims = verify_oauth2_token(credential, GoogleRequest(session=google_session()),
                                      audience=settings.google_client_id)
        sub = claims.get("sub")
        if (not isinstance(sub, str) or not sub.isascii() or not 1 <= len(sub) <= 255
                or claims.get("email_verified") is not True
                or claims.get("nonce") != nonce):
            raise ValueError
        email = str(TypeAdapter(EmailStr).validate_python(claims.get("email"))).lower()
    except (TransportError, RequestException) as exc:
        raise HTTPException(503, "google_unavailable") from exc
    except (ValueError, GoogleAuthError, TypeError, KeyError) as exc:
        raise HTTPException(401, "google_invalid") from exc
    authoritative = email.endswith("@gmail.com") or bool(claims.get("hd"))
    return sub, email, authoritative


@lru_cache
def google_session():
    import requests
    from cachecontrol import CacheControl
    return CacheControl(requests.Session())
