"""Versioned, recoverable chart analysis cache."""
from datetime import datetime
from sqlalchemy import DateTime, ForeignKey, String, JSON, UniqueConstraint, Integer
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.dialects.mysql import INTEGER
from app.db import Base


class ChartAnalysis(Base):
    __tablename__ = 'chart_analyses'
    __table_args__ = (UniqueConstraint('profile_id', 'fingerprint', 'version', name='uq_chart_analysis'),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    profile_id: Mapped[int] = mapped_column(INTEGER(unsigned=True), ForeignKey('user_profiles.id', ondelete='CASCADE'))
    fingerprint: Mapped[str] = mapped_column(String(64))
    version: Mapped[str] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(String(16))
    token: Mapped[str] = mapped_column(String(32))
    lease_until: Mapped[datetime] = mapped_column(DateTime)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    model: Mapped[str] = mapped_column(String(100))
    result: Mapped[dict | None] = mapped_column(JSON, nullable=True)
