# app/config.py
import os

from pydantic_settings import BaseSettings, SettingsConfigDict
from pydantic import model_validator
from typing import List, Optional

from dotenv import load_dotenv
load_dotenv()


class Settings(BaseSettings):
    # .env 自动加载；环境变量不区分大小写；忽略未声明字段
    model_config = SettingsConfigDict(
        env_file=".env",
        env_prefix="",
        case_sensitive=False,
        extra="ignore",
    )

    # -----------------------------
    # Environment
    # -----------------------------
    # "development" | "production"
    app_env: str = "development"

    # -----------------------------
    # App
    # -----------------------------
    app_name: str = "Bazi AI Backend"
    debug: bool = False
    # 逗号分隔或 "*"；main.py 可用 settings.cors_origins_list()
    cors_allow_origins: str = "*"

    # -----------------------------
    # Database (MySQL)
    # -----------------------------
    # 默认指向本地开发数据库（安全默认），生产环境必须通过 .env 覆盖
    database_url: str = "mysql+pymysql://fate_app:password@127.0.0.1:3306/fate_dev"
    db_pool_size: int = 10
    db_max_overflow: int = 20
    db_pool_recycle: int = 3600    # 秒；1小时回收
    db_pool_timeout: int = 30      # 秒
    db_time_zone: str = "+00:00"   # 生产建议与业务一致，如 "+08:00"
    db_strict_mode: bool = True    # 严格模式避免静默截断
    sqlalchemy_echo: bool = False  # 调试 SQL 可设 True，但不要在生产启用

    # -----------------------------
    # Auth / JWT
    # -----------------------------
    jwt_secret: str = "change-me"  # ⚠️ 生产务必覆盖
    jwt_alg: str = "HS256"
    jwt_expire_minutes: int = 7 * 24 * 60
    jwt_clock_skew_leeway: int = 30  # 容忍客户端时钟偏差（秒）

    # -----------------------------
    # DeepSeek
    # -----------------------------
    deepseek_api_key: Optional[str] = None
    deepseek_api_url: str = "https://api.deepseek.com/chat/completions"
    deepseek_model: str = "deepseek-v4-flash"
    deepseek_max_concurrent: int = 5
    deepseek_acquire_timeout: int = 20
    deepseek_retry_times: int = 3
    deepseek_retry_base_delay: float = 1.5
    deepseek_timeout: int = 300

    # -----------------------------
    # Business
    # -----------------------------
    # 当前唯一商品编码；与种子数据保持一致
    single_product_code: str = "REPORT_UNLOCK"
    allow_simulated_payments: bool = False
    consultation_enabled: bool = False
    # 开发态固定 openid，配合 js_code=dev 登录
    dev_openid: str = "dev_openid"

    # -----------------------------
    # WeChat Mini Program Login
    # -----------------------------
    wx_appid: Optional[str] = None
    wx_secret: Optional[str] = None

    # -----------------------------
    # WeChat Pay v3
    # -----------------------------
    # 'prod'：严格验签/解密；'dev'：跳过验签便于联调
    wechat_pay_mode: str = "dev"
    wechat_pay_appid: Optional[str] = None
    # Website JSAPI uses a public-account AppID, never the legacy Mini Program ID.
    wechat_jsapi_enabled: bool = False
    wechat_jsapi_appid: Optional[str] = None
    wechat_jsapi_secret: Optional[str] = None
    wechat_jsapi_origins: str = "https://fateinsight.site,https://yizhanmaster.site"
    wechat_pay_mchid: Optional[str] = None
    wechat_pay_merchant_serial_no: Optional[str] = None
    wechat_pay_private_key_pem: Optional[str] = None
    wechat_pay_private_key_path: Optional[str] = None
    wechat_pay_notify_url: Optional[str] = None
    wechat_pay_refund_notify_url: Optional[str] = None
    # 32字节 APIv3 Key；生产必填
    wechat_api_v3_key: Optional[str] = None
    # 平台公钥（或证书）PEM 内容（任选其一：PEM 或 Path）
    wechat_platform_public_key_pem: Optional[str] = None
    wechat_platform_public_key_path: Optional[str] = None

    # -----------------------------
    # Web identity and shared rate limits
    # -----------------------------
    google_client_id: Optional[str] = None
    skip_email_verification: bool = False

    @property
    def require_email_verification(self) -> bool:
        return not (self.is_development() and self.skip_email_verification)

    redis_url: str = "redis://localhost:6379/0"

    # -----------------------------
    # SMS Service (Tencent Cloud)
    # -----------------------------
    sms_provider: str = "tencent"
    tencent_sms_secret_id: Optional[str] = None
    tencent_sms_secret_key: Optional[str] = None
    tencent_sms_app_id: Optional[str] = None
    tencent_sms_sign: str = "易凡文化"
    tencent_sms_template_id: Optional[str] = None

    # SMS Rate Limiting
    sms_rate_limit_seconds: int = 60
    sms_daily_limit: int = 10
    sms_code_expire_minutes: int = 5

    # -----------------------------
    # Captcha (Tencent Cloud)
    # -----------------------------
    captcha_enabled: bool = True  # 开发环境可设为 False 跳过验证码
    tencent_captcha_secret_id: Optional[str] = None
    tencent_captcha_secret_key: Optional[str] = None
    tencent_captcha_app_id: Optional[str] = None
    tencent_captcha_app_secret: Optional[str] = None

    # -----------------------------
    # Tencent Cloud VOD
    # -----------------------------
    tencent_vod_app_id: Optional[int] = None
    tencent_vod_sub_app_id: Optional[int] = None
    tencent_vod_play_key: Optional[str] = None
    tencent_vod_play_sign_expire_seconds: int = 3600
    tencent_vod_url_expire_seconds: int = 3600

    # -----------------------------
    # SMTP Email
    # -----------------------------
    smtp_host: str = "smtp.qq.com"
    smtp_port: int = 587
    smtp_username: Optional[str] = None
    smtp_password: Optional[str] = None
    smtp_sender: str = "noreply@example.com"
    smtp_use_tls: bool = True
    smtp_start_tls: bool = False

    @model_validator(mode="after")
    def validate_production_settings(self):
        """Fail fast when production starts without required secrets."""
        if not self.is_production():
            return self

        missing = []
        if not self.database_url or "password@127.0.0.1" in self.database_url:
            missing.append("DATABASE_URL")
        if not self.jwt_secret or self.jwt_secret in {"change-me", "please-change-me", "change-me-in-production"}:
            missing.append("JWT_SECRET")
        if not self.deepseek_api_key:
            missing.append("DEEPSEEK_API_KEY")

        if missing:
            raise ValueError(f"Missing or unsafe production settings: {', '.join(missing)}")
        return self

    # -----------------------------
    # Helpers
    # -----------------------------
    def cors_origins_list(self) -> List[str]:
        """将 cors_allow_origins 转为列表供 CORS 中间件使用。"""
        if not self.cors_allow_origins or self.cors_allow_origins == "*":
            return ["*"]
        return [o.strip() for o in self.cors_allow_origins.split(",") if o.strip()]

    def is_development(self) -> bool:
        """判断是否为开发环境"""
        return self.app_env == "development"

    def is_production(self) -> bool:
        """判断是否为生产环境"""
        return self.app_env == "production"

settings = Settings()
