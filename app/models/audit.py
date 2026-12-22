import uuid
from datetime import datetime

from sqlalchemy import BigInteger, DateTime, ForeignKey, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, IdMixin, JSONType, UpdatedMixin


class AuditLead(IdMixin, UpdatedMixin, Base):
    """A free-audit visitor. A kind='audit' customer is created so the whole pipeline is reused."""

    __tablename__ = "audit_leads"

    email: Mapped[str] = mapped_column(Text, nullable=False, index=True)
    customer_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("customers.id", ondelete="CASCADE"), nullable=False
    )
    token: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    industry: Mapped[str | None] = mapped_column(Text)
    # collecting, processing, asking ("How many do you actually use?"), done, failed
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default="collecting")
    overpayment_cents: Mapped[int | None] = mapped_column(BigInteger)
    findings_summary: Mapped[dict | None] = mapped_column(JSONType)
    ip_hash: Mapped[str] = mapped_column(Text, nullable=False)
    converted_customer_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("customers.id", ondelete="SET NULL")
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
