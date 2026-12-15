# app/routers/users.py
from __future__ import annotations
import secrets
from datetime import datetime, timezone
from typing import Literal

from app.i18n import message as localized_message

from fastapi import APIRouter, Depends, HTTPException, status, Request, Response
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db import get_db, get_db_tx
# from app.schemas import Token, UserOut  # 复用你现有的响应模型
from app.security import create_access_token, hash_password, verify_password
from app.services.users import (
    get_or_create_by_openid,
    get_or_create_by_phone,
    get_by_email,
    touch_last_login,
)
from app.services.invitation_codes import validate_code
from app.services import web_verification as verification
from app.services.account_deletion import erase_account
from app.services.wechat import jscode2session
from app.deps import get_current_user
from app.models.user import User
from app.config import settings

router = APIRouter(tags=["auth", "users"])

# 开发态：固定一个可复用的 dev openid，避免每次都新建用户
DEV_OPENID = getattr(settings, "dev_openid", "dev_openid")


# ======== Pydantic 入参模型（就近定义，便于落地；如你更偏好放 app.schemas 也可迁走） ========

from pydantic import BaseModel, ConfigDict, EmailStr, Field

class WebCodeRequest(BaseModel):
    email: EmailStr = Field(max_length=254)
    purpose: Literal["register", "login", "google"]


class WebRegisterRequest(BaseModel):
    email: EmailStr = Field(max_length=254)
    password: str = Field(min_length=8, max_length=128)
    code: str | None = Field(None, pattern=r"^[0-9]{6}$")


class WebLoginRequest(BaseModel):
    email: EmailStr = Field(max_length=254)
    password: str = Field(min_length=6, max_length=128)
    code: str | None = Field(None, pattern=r"^[0-9]{6}$")


class GoogleLoginRequest(BaseModel):
    credential: str = Field(min_length=1, max_length=8192)
    nonce: str = Field(pattern=r"^[a-zA-Z0-9_-]{43}$")
    code: str | None = Field(None, pattern=r"^[0-9]{6}$")


class MpLoginRequest(BaseModel):
    """
    小程序登录：
    - 提供 openid：直登/创建（生产不建议前端直接拿 openid，这里为了兼容与调试）
    - 或提供 js_code：
        * js_code=dev → 使用 DEV_OPENID（开发态）
        * 其他 js_code：需后端对接 code2session（此处未实现，给出 400）
    """
    openid: str | None = Field(None, max_length=64, description="微信 openid（兼容直登/调试）")
    js_code: str | None = Field(None, description="wx.login 返回的 code（生产应走 code2session）")
    nickname: str | None = Field(None, max_length=64, description="昵称（可选）")
    avatar_url: str | None = Field(None, max_length=256, description="头像URL（可选）")

class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)  # 支持 SQLAlchemy 对象

    id: int
    email: str | None = None
    username: str | None = None  # 改为可选，兼容历史数据
    phone: str | None = None
    nickname: str | None = None
    avatar_url: str | None = None
    is_admin: bool
    default_birth_data: str | None = None  # 默认命盘数据 JSON
    has_profile: bool = False  # 是否已建档
    profile_brief: dict | None = None  # 档案简要信息

# 登录，注册返回 
class AuthResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: UserOut

# ================================== Web 账户：注册 / 登录 ==================================

def finish_web_auth(db: Session, user: User) -> AuthResponse:
    if user.status != 1:
        raise HTTPException(403, "auth_blocked")
    try:
        touch_last_login(db, user)
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(409, "account_conflict") from exc
    token = create_access_token(user.id, extra={"is_admin": user.is_admin})
    return AuthResponse(access_token=token, user=UserOut.model_validate(user))


def new_web_user(db: Session, email: str, *, verified: bool = True, **fields) -> User:
    user = User(email=email, status=1, username="user_" + secrets.token_hex(8),
                email_verified_at=datetime.now(timezone.utc) if verified else None, **fields)
    db.add(user)
    return user


@router.get("/auth/web/config")
def web_auth_config(response: Response):
    response.headers["Cache-Control"] = "no-store"
    return {"email_verification_required": settings.require_email_verification}


@router.post("/auth/web/send-code")
async def send_web_code(request: Request, payload: WebCodeRequest):
    if payload.purpose in ("register", "login") and not settings.require_email_verification:
        raise HTTPException(409, "verification_disabled")
    await verification.send_code(request, str(payload.email).lower(), payload.purpose)
    return {"expires_in": 600}


@router.post("/auth/web/register", response_model=AuthResponse)
def web_register(request: Request, payload: WebRegisterRequest, db: Session = Depends(get_db_tx)):
    email = str(payload.email).lower()
    verification.limit_ip(request, "register", 60)
    if settings.require_email_verification:
        if not payload.code:
            raise HTTPException(422, "code_invalid")
        verification.verify_code(email, "register", payload.code)
    if get_by_email(db, email):
        raise HTTPException(409, "account_conflict")
    user = new_web_user(db, email, verified=settings.require_email_verification,
                        source="web", password_hash=hash_password(payload.password))
    return finish_web_auth(db, user)


@router.post("/auth/web/login", response_model=AuthResponse)
def web_login(request: Request, payload: WebLoginRequest, db: Session = Depends(get_db_tx)):
    email = str(payload.email).lower()
    verification.limit_ip(request, "login-ip", 100)
    verification.limit("login-email", email, 12, 600)
    user = get_by_email(db, email)
    if not user or not user.password_hash or not verify_password(payload.password, user.password_hash):
        raise HTTPException(401, "credentials_invalid")
    if not user.email_verified_at and settings.require_email_verification:
        if not payload.code:
            raise HTTPException(403, "verify_email")
        verification.verify_code(email, "login", payload.code)
        user.email_verified_at = datetime.now(timezone.utc)
    return finish_web_auth(db, user)


@router.get("/auth/web/google/config")
def google_config(request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    if not settings.google_client_id:
        return {"client_id": None}
    verification.limit_ip(request, "google-config", 300)
    nonce = secrets.token_urlsafe(32)
    verification.run("return redis.call('SET', KEYS[1], 1, 'EX', 900)", verification.key("nonce", nonce))
    return {"client_id": settings.google_client_id, "nonce": nonce}


@router.post("/auth/web/google", response_model=AuthResponse)
def google_login(request: Request, payload: GoogleLoginRequest, db: Session = Depends(get_db_tx)):
    verification.limit_ip(request, "google", 100)
    key = verification.key("nonce", payload.nonce)
    if not verification.run("return redis.call('EXISTS', KEYS[1])", key):
        raise HTTPException(401, "google_invalid")
    sub, email, authoritative = verification.google_identity(payload.credential, payload.nonce)
    user = db.query(User).filter_by(google_sub=sub).first()
    if not user:
        user = db.query(User).filter_by(email=email).with_for_update().first()
        if user and (user.google_sub or not user.email_verified_at):
            raise HTTPException(409, "google_existing")
        if user or not authoritative:
            if not payload.code:
                raise HTTPException(403, {"code": "google_verify", "email": email})
            verification.verify_code(email, "google", payload.code)
        if not user:
            user = new_web_user(db, email, source="google")
        user.google_sub = sub
    if not verification.run("return redis.call('DEL', KEYS[1])", key):
        raise HTTPException(401, "google_invalid")
    return finish_web_auth(db, user)


# ================================== 小程序：登录（开发态兼容版） ==================================

@router.post("/auth/mp/login", response_model=AuthResponse)
async def mp_login(payload: MpLoginRequest, db: Session = Depends(get_db_tx)) -> AuthResponse:
    """
    小程序登录（兼容直登与开发态）：
    - 有 openid → 幂等获取/创建。
    - 有 js_code：
        * js_code=dev → 使用 DEV_OPENID 直登/创建（开发环境）
        * 其他 js_code → 调用微信 jscode2session API 换取 openid/unionid/session_key。
    - 成功后签发 Access Token。
    """
    # 1) 确定 openid
    if payload.openid:
        openid = payload.openid
    elif payload.js_code:
        if payload.js_code == "dev":
            openid = DEV_OPENID
        else:
            # 调用微信 code2session
            if not settings.wx_appid or not settings.wx_secret:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=localized_message("api_5996c9f8d76a12"),
                )
            data = await jscode2session(settings.wx_appid, settings.wx_secret, payload.js_code)

            # 微信错误处理
            if "errcode" in data:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=localized_message("api_37d5989565489e", value0=f"{data.get('errmsg')}", value1=f"{data.get('errcode')}"),
                )

            openid = data.get("openid")
            if not openid:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=localized_message("api_d36bbf7a2be0ac"),
                )
    else:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=localized_message("api_5043ce2f2bcf0f"))

    # 2) 幂等获取/创建用户（source=miniapp）
    user = get_or_create_by_openid(
        db,
        openid=openid,
        nickname=payload.nickname,
        avatar_url=payload.avatar_url,
        source="miniapp",
    )

    # 3) 登录痕迹
    touch_last_login(db, user)

    # 4) 签发 Token
    token = create_access_token(user.id, extra={"is_admin": user.is_admin})
    return AuthResponse(
        access_token=token,
        user=UserOut.model_validate(user)
    )


# ================================== 兼容旧接口（保留原 /auth/login） ==================================

@router.post("/auth/login", response_model=AuthResponse, deprecated=True)
async def login_compat(payload: MpLoginRequest, db: Session = Depends(get_db_tx)) -> AuthResponse:
    """
    兼容旧接口：保留原 /auth/login 行为（openid 或 js_code=dev）。
    建议前端逐步迁移到：
      - Web：/auth/web/login
      - 小程序：/auth/mp/login
    """
    return await mp_login(payload, db)  # 直接复用小程序逻辑


# ================================== 当前用户信息 ==================================

@router.get("/me", response_model=UserOut)
def me(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> UserOut:
    """返回当前登录用户信息（包含档案状态）。"""
    from app.models.profile import UserProfile

    # 查询用户档案
    profile = db.query(UserProfile).filter_by(user_id=current_user.id).first()

    # 构造响应
    user_data = UserOut.model_validate(current_user)
    user_data.has_profile = profile is not None

    if profile:
        user_data.profile_brief = {
            "id": profile.id,
            "gender": profile.gender,
            "birth_date": profile.input_birth_date,
            "birth_time": profile.birth_time.isoformat(),
            "birth_location": profile.birth_location,
            "display_info": profile.display_info,
        }

    return user_data


class UsernameChange(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    username: str = Field(min_length=1, max_length=32, pattern=r"^[\p{L}\p{N}][\p{L}\p{M}\p{N} _.-]*$")


@router.patch("/me/username")
def update_username(payload: UsernameChange, current_user: User = Depends(get_current_user),
                    db: Session = Depends(get_db_tx)):
    user = db.get(User, current_user.id)
    if not user or user.status != 1:
        raise HTTPException(401, "auth_blocked")
    name = payload.username
    if db.query(User.id).filter(User.username == name, User.id != user.id).first():
        raise HTTPException(409, "username_taken")
    user.username = user.nickname = name
    try:
        db.flush()
    except IntegrityError as exc:
        raise HTTPException(409, "username_taken") from exc
    return {"id": user.id, "username": user.username, "nickname": user.nickname}


class CloseAccount(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: str = Field(pattern=r"^[0-9]{6}$")
    confirm: Literal[True]


@router.post("/me/deletion-code")
async def send_deletion_code(request: Request, current_user: User = Depends(get_current_user)):
    purpose = f"delete:{current_user.id}"
    if current_user.email:
        await verification.send_code(request, current_user.email.lower(), purpose)
    elif current_user.phone:
        sms = create_sms_service(settings)
        if sms.dev_mode or not validate_china_phone(current_user.phone):
            raise HTTPException(503, "sms_unavailable")
        await verification.send_code(request, current_user.phone, purpose, sms=sms)
    else:
        raise HTTPException(400, "email_required")
    return {"expires_in": 600}


@router.delete("/me")
def close_account(payload: CloseAccount, current_user: User = Depends(get_current_user),
                  db: Session = Depends(get_db_tx)):
    user = db.query(User).filter_by(id=current_user.id, status=1).with_for_update().first()
    if not user or not (user.email or user.phone):
        raise HTTPException(403, "email_required")
    verification.verify_code((user.email or user.phone).lower(), f"delete:{user.id}", payload.code)
    erase_account(db, user)
    db.commit()
    return {"deleted": True}


# ================================== 邀请码验证 ==================================

class ValidateInvitationCodeRequest(BaseModel):
    """验证邀请码请求"""
    code: str = Field(..., min_length=4, max_length=32, description="邀请码")


class ValidateInvitationCodeResponse(BaseModel):
    """验证邀请码响应"""
    valid: bool
    message: str


@router.post("/auth/validate-invitation-code", response_model=ValidateInvitationCodeResponse)
def validate_invitation_code(
    payload: ValidateInvitationCodeRequest,
    db: Session = Depends(get_db)
) -> ValidateInvitationCodeResponse:
    """
    验证邀请码是否有效（不消耗使用次数）
    - 用于前端实时验证
    """
    is_valid, error_msg, _ = validate_code(db, payload.code)
    return ValidateInvitationCodeResponse(
        valid=is_valid,
        message=error_msg if not is_valid else localized_message("api_ab6814b20dbba4")
    )


# ================================== 手机号登录 ==================================

from app.schemas.phone_auth import (
    PhoneSendCodeRequest,
    PhoneSendCodeResponse,
    PhoneLoginRequest,
)
from app.services.phone_verification import (
    generate_code,
    can_send_code_with_limits,
    save_verification_code,
    verify_code as verify_phone_code,
    validate_china_phone,
)
from app.services.sms import create_sms_service
from app.services.captcha import create_captcha_service
from app.chat.store import _get_redis


@router.post("/auth/sms/send", response_model=PhoneSendCodeResponse)
@router.post("/auth/phone/send-code", response_model=PhoneSendCodeResponse)
async def send_phone_verification_code(
    request: Request,
    payload: PhoneSendCodeRequest,
    db: Session = Depends(get_db),
) -> PhoneSendCodeResponse:
    """
    发送手机验证码

    - 验证图形验证码（生产环境）
    - 验证手机号格式（国内11位，1开头）
    - 检查频率限制（60秒/次，IP限制3次/60秒，每日10次）
    - 生成6位数字验证码
    - 发送短信（开发模式下输出到日志）
    """
    phone = payload.phone.strip()
    client_ip = request.client.host if request.client else "unknown"

    # Verify captcha first (if enabled)
    captcha_service = create_captcha_service(settings)
    if captcha_service.enabled:
        if not payload.captcha_ticket or not payload.captcha_randstr:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=localized_message("api_7c725ae1660e8d")
            )

        captcha_ok, captcha_msg = await captcha_service.verify_captcha(
            ticket=payload.captcha_ticket,
            randstr=payload.captcha_randstr,
            user_ip=client_ip
        )
        if not captcha_ok:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=captcha_msg
            )

    # Validate phone format
    if not validate_china_phone(phone):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=localized_message("api_2bf6dce4deae18")
        )

    # Get Redis client
    redis = _get_redis()
    if not redis:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=localized_message("api_270f7d8dbb3572")
        )

    # Check rate limits
    can_send, error_msg = can_send_code_with_limits(
        redis,
        phone,
        client_ip,
        phone_cooldown_seconds=settings.sms_rate_limit_seconds,
        daily_limit=settings.sms_daily_limit,
    )
    if not can_send:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=error_msg
        )

    # Generate verification code
    code = generate_code()

    # Save to Redis
    save_verification_code(
        redis,
        phone=phone,
        code=code,
        ip_address=client_ip,
        purpose=payload.purpose,
        expire_seconds=settings.sms_code_expire_minutes * 60,
        phone_cooldown_seconds=settings.sms_rate_limit_seconds,
    )

    # Send SMS
    sms_service = create_sms_service(settings)
    success, message = await sms_service.send_verification_code(phone, code)

    if not success:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=message
        )

    return PhoneSendCodeResponse(
        success=True,
        message=message,
        expires_in=settings.sms_code_expire_minutes * 60,
        rate_limit_reset=settings.sms_rate_limit_seconds
    )


@router.post("/auth/sms/login", response_model=AuthResponse)
@router.post("/auth/phone/login", response_model=AuthResponse)
def login_with_phone(
    request: Request,
    payload: PhoneLoginRequest,
    db: Session = Depends(get_db_tx),
) -> AuthResponse:
    """
    手机号验证码登录/注册

    - 验证验证码是否正确且未过期
    - 如果手机号已存在，直接登录
    - 如果手机号不存在，自动注册新用户
    - 返回 JWT token 和用户信息
    """
    phone = payload.phone.strip()
    code = payload.code.strip()
    client_ip = request.client.host if request.client else None

    # Validate phone format
    if not validate_china_phone(phone):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=localized_message("api_4d82be0bf99ce3")
        )

    # Get Redis client
    redis = _get_redis()
    if not redis:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=localized_message("api_3a4b0b3048a17a")
        )

    # Verify code
    success, message = verify_phone_code(redis, phone, code, purpose="login")
    if not success:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=message
        )

    # Get or create user
    from app.services.users import get_by_phone
    existing_user = get_by_phone(db, phone)
    is_new_user = existing_user is None

    user = get_or_create_by_phone(
        db,
        phone=phone,
        nickname=payload.nickname,
        avatar_url=payload.avatar_url,
        source="phone",
    )

    # Update login timestamp
    touch_last_login(db, user, ip=client_ip)

    # Generate JWT token
    token = create_access_token(user.id, extra={"is_admin": user.is_admin})

    return AuthResponse(
        access_token=token,
        user=UserOut.model_validate(user)
    )


# ================================== 密码重置 ==================================

import asyncio
from app.services.password_reset import (
    can_send_code,
    create_reset_code,
    verify_and_reset_password,
    CODE_EXPIRE_MINUTES,
)
from app.services.email import email_service


class SendResetCodeRequest(BaseModel):
    """发送密码重置验证码请求"""
    email: EmailStr = Field(..., description="注册邮箱")


class SendResetCodeResponse(BaseModel):
    """发送密码重置验证码响应"""
    success: bool
    message: str
    expires_in: int = Field(default=900, description="验证码有效期（秒）")


class ResetPasswordRequest(BaseModel):
    """重置密码请求"""
    email: EmailStr = Field(..., description="注册邮箱")
    code: str = Field(..., min_length=6, max_length=6, description="6位验证码")
    new_password: str = Field(..., min_length=8, max_length=128, description="新密码")


class ResetPasswordResponse(BaseModel):
    """重置密码响应"""
    success: bool
    message: str


@router.post("/auth/password-reset/send-code", response_model=SendResetCodeResponse)
async def send_reset_code(
    request: Request,
    payload: SendResetCodeRequest,
    db: Session = Depends(get_db_tx),
) -> SendResetCodeResponse:
    """
    发送密码重置验证码

    - 验证邮箱是否存在
    - 检查频率限制（60秒/次）
    - 检查每日限制（5次/天）
    - 发送6位数字验证码到邮箱
    """
    email = str(payload.email).strip().lower()
    client_ip = request.client.host if request.client else None

    # 检查频率限制
    can_send, error_msg = can_send_code(db, email)
    if not can_send:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=error_msg
        )

    # 检查邮箱是否存在（为安全起见，即使不存在也返回成功）
    user = get_by_email(db, email)
    if not user:
        # 不暴露邮箱是否存在的信息
        return SendResetCodeResponse(
            success=True,
            message=localized_message("api_feeb7e02306f76"),
            expires_in=CODE_EXPIRE_MINUTES * 60
        )

    # 创建验证码
    reset_code = create_reset_code(db, email, ip_address=client_ip)

    # 异步发送邮件（不阻塞响应）
    asyncio.create_task(
        email_service.send_password_reset_code(email, reset_code.code, CODE_EXPIRE_MINUTES)
    )

    return SendResetCodeResponse(
        success=True,
        message=localized_message("api_719ca0a17cb42b"),
        expires_in=CODE_EXPIRE_MINUTES * 60
    )


@router.post("/auth/password-reset/reset", response_model=ResetPasswordResponse)
def reset_password(
    payload: ResetPasswordRequest,
    db: Session = Depends(get_db_tx),
) -> ResetPasswordResponse:
    """
    验证验证码并重置密码

    - 验证验证码是否正确且未过期
    - 验证失败次数限制（5次）
    - 重置用户密码
    """
    success, message = verify_and_reset_password(
        db,
        email=str(payload.email),
        code=payload.code,
        new_password=payload.new_password,
    )

    if not success:
        # Persist failed attempts before raising the HTTP error.
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=message
        )

    return ResetPasswordResponse(success=True, message=message)


# ================================== 默认命盘 ==================================

class DefaultBirthDataRequest(BaseModel):
    """更新默认命盘请求"""
    gender: str = Field(..., description="性别：男/女")
    calendar: str = Field(..., description="历法：gregorian/lunar")
    birth_date: str = Field(..., description="出生日期：YYYY-MM-DD")
    birth_time: str = Field(..., description="出生时间：HH:MM")
    birth_place: str = Field(..., description="出生地点")


class DefaultBirthDataResponse(BaseModel):
    """默认命盘响应"""
    success: bool
    data: dict | None = None


@router.patch("/me/default-birth-data", response_model=DefaultBirthDataResponse)
def update_default_birth_data(
    payload: DefaultBirthDataRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db_tx)
) -> DefaultBirthDataResponse:
    """
    更新当前用户的默认命盘数据
    """
    import json
    # 在当前会话中重新查询用户（因为 current_user 来自不同的会话）
    user = db.query(User).get(current_user.id)
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=localized_message("api_a82de572ccd7eb"))
    user.default_birth_data = json.dumps(payload.model_dump(), ensure_ascii=False)
    db.commit()
    return DefaultBirthDataResponse(success=True, data=payload.model_dump())


@router.delete("/me/default-birth-data", response_model=DefaultBirthDataResponse)
def clear_default_birth_data(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db_tx)
) -> DefaultBirthDataResponse:
    """
    清除当前用户的默认命盘数据
    """
    # 在当前会话中重新查询用户（因为 current_user 来自不同的会话）
    user = db.query(User).get(current_user.id)
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=localized_message("api_a82de572ccd7eb"))
    user.default_birth_data = None
    db.commit()
    return DefaultBirthDataResponse(success=True)
