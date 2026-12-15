# app/deps.py
from __future__ import annotations
from app.i18n import message as localized_message

from typing import Optional

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.security.utils import get_authorization_scheme_param
from sqlalchemy.orm import Session

from app.security import decode_token
from app.db import get_db
from app import models
from app.config import settings
from app.core.logging import get_logger

from fastapi import Depends, Request, HTTPException, status
from jose import JWTError

logger = get_logger("auth")


# 让 Swagger “Authorize” 按钮可用；虽不必真的走 /auth/login 表单流，但可复用取 token 的机制
bearer_scheme = HTTPBearer(auto_error=False)


def _token_from_credentials(credentials: Optional[HTTPAuthorizationCredentials]) -> Optional[str]:
    if not credentials:
        return None
    if credentials.scheme.lower() != "bearer":
        return None
    return credentials.credentials


def _extract_bearer_token(request: Request) -> Optional[str]:
    """
    尝试从 Authorization 头中提取 Bearer Token。
    返回 None 表示未提供或格式不正确（而不是抛异常，便于“可选用户”依赖）。
    """
    auth: str = request.headers.get("Authorization")
    if not auth:
        return None
    scheme, param = get_authorization_scheme_param(auth)
    if not scheme or scheme.lower() != "bearer":
        return None
    return param or None


async def get_current_user(
    request: Request,
    db: Session = Depends(get_db),
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(bearer_scheme),
) -> models.User:
    """
    强制需要登录的依赖：
    - 优先从 Swagger 的 HTTP Bearer 取 token（便于交互式调试）
    - 若没有，再从原始 Authorization 头里取
    - 成功解析后用 payload['sub'] 查询用户
    """

    token_from_swagger = _token_from_credentials(credentials)
    logger.debug("get_current_user", token_present=bool(token_from_swagger))

    token = token_from_swagger or _extract_bearer_token(request)
    if not token:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")

    try:
        payload = decode_token(token)
        sub = payload.get("sub")
        if not sub:
            raise ValueError("Invalid token payload: missing 'sub'")
        user_id = int(sub)
    except Exception as e:
        logger.warning("token_decode_failed", error=str(e))
        # 统一返回 401，避免泄露细节
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired token")

    user: Optional[models.User] = db.query(models.User).get(user_id)  # type: ignore[arg-type]
    if not user or user.status != 1:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User not found")

    return user


async def get_current_user_optional(
    request: Request,
    db: Session = Depends(get_db),
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(bearer_scheme),
) -> Optional[models.User]:
    """
    可选登录的依赖：
    - 若带了合法 token，返回 User
    - 若未带或无效，返回 None（不抛异常）
    适合“读接口，但登录用户可享更多信息”的场景。
    """
    token = _token_from_credentials(credentials) or _extract_bearer_token(request)
    if not token:
        return None

    try:
        payload = decode_token(token)
        sub = payload.get("sub")
        if not sub:
            return None
        user_id = int(sub)
        user: Optional[models.User] = db.query(models.User).get(user_id)  # type: ignore[arg-type]
        return user if user and user.status == 1 else None
    except Exception as e:
        logger.debug("get_current_user_optional_failed", error=str(e))
        return None


async def get_admin_user(
    current_user: models.User = Depends(get_current_user),
) -> models.User:
    """
    仅管理员可用的依赖。
    """
    if not current_user.is_admin:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin privilege required")
    return current_user


def _extract_bearer_token_strict(request: Request) -> str:
    """严格版本：没有 token 时抛异常"""
    auth_header = request.headers.get("Authorization")
    if not auth_header or not auth_header.startswith("Bearer "):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=localized_message("api_c1f65837307903"))
    return auth_header.split(" ", 1)[1].strip()

def get_current_user_or_401(request: Request, db: Session = Depends(get_db)) -> int:
    """Reject old tokens as soon as the account is closed."""
    token = _extract_bearer_token_strict(request)
    try:
        payload = decode_token(token)
    except Exception:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=localized_message("api_a9555d80cfdca4"))
    sub = payload.get("sub")
    if not sub:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=localized_message("api_d184a477b4648f"))
    try:
        user_id = int(sub)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=localized_message("api_50f7da3a2df220"))
    user = db.get(models.User, user_id)
    if not user or user.status != 1:
        raise HTTPException(401, "User not found")
    return user_id

def get_current_user_obj_or_401(
    request: Request,
    db: Session = Depends(get_db),
) -> models.User:
    """
    返回完整 User 对象；会查询数据库并校验用户存在/状态。
    """
    user_id = get_current_user_or_401(request, db)
    return db.get(models.User, user_id)
