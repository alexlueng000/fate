"""One durable allocation per ordinary request. No question or birth data."""
from datetime import date, datetime
from sqlalchemy import Date, DateTime, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column
from app.db import Base


class DailyUsage(Base):
    __tablename__ = "daily_usage"
    __table_args__ = (
        Index("ix_usage_day", "user_id", "business_date", "bucket", "state"),
        Index("ix_usage_hold", "user_id", "state", "lease_until"),
    )

    user_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    request_key: Mapped[str] = mapped_column(String(32), primary_key=True)
    business_date: Mapped[date] = mapped_column(Date)
    bucket: Mapped[str] = mapped_column(String(32))
    source: Mapped[str] = mapped_column(String(16))
    state: Mapped[str] = mapped_column(String(16))
    token: Mapped[str] = mapped_column(String(32))
    lease_until: Mapped[datetime] = mapped_column(DateTime)
    policy_version: Mapped[int] = mapped_column(Integer)
