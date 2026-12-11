import uuid
from datetime import date, datetime

from sqlalchemy import BigInteger, Date, DateTime, ForeignKey, Integer, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, IdMixin


class Digest(IdMixin, Base):
    __tablename__ = "digests"

    customer_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("customers.id", ondelete="CASCADE"), nullable=False, index=True
    )
    period_start: Mapped[date] = mapped_column(Date, nullable=False)
    period_end: Mapped[date] = mapped_column(Date, nullable=False)
    subject: Mapped[str] = mapped_column(Text, nullable=False)
    html: Mapped[str] = mapped_column(Text, nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    diff_count: Mapped[int] = mapped_column(Integer, nullable=False)
    total_monthly_impact_cents: Mapped[int] = mapped_column(BigInteger, nullable=False)
    total_annual_impact_cents: Mapped[int] = mapped_column(BigInteger, nullable=False)
    total_one_time_cents: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default="0"
    )
    postmark_message_id: Mapped[str | None] = mapped_column(Text)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(Text, nullable=False)  # sent, skipped, failed


class EmailEvent(IdMixin, Base):
    """Used to avoid double sends."""

    __tablename__ = "email_events"

    customer_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("customers.id", ondelete="CASCADE"), index=True
    )
    kind: Mapped[str] = mapped_column(Text, nullable=False)  # nudge, magic_link, audit_result, ...
    dedupe_key: Mapped[str | None] = mapped_column(Text, index=True)
    postmark_message_id: Mapped[str | None] = mapped_column(Text)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
