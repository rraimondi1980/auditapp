"""Agreed prices: quotes, purchase orders and contracts that invoices are checked against."""

import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import BigInteger, Date, DateTime, ForeignKey, Integer, Numeric, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, IdMixin, UpdatedMixin


class Agreement(IdMixin, UpdatedMixin, Base):
    __tablename__ = "agreements"

    customer_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("customers.id", ondelete="CASCADE"), nullable=False, index=True
    )
    vendor_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("vendors.id", ondelete="CASCADE"), index=True
    )
    vendor_name_raw: Mapped[str | None] = mapped_column(Text)
    # The uploaded quote / PO / contract; None when typed in by hand.
    upload_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("uploads.id", ondelete="SET NULL"), index=True
    )
    reference: Mapped[str | None] = mapped_column(Text)  # PO or quote number as written
    # one_time, or the recurring interval: month, quarter, year. Required to confirm.
    billing_interval: Mapped[str | None] = mapped_column(Text)
    valid_from: Mapped[date | None] = mapped_column(Date)
    valid_until: Mapped[date | None] = mapped_column(Date)
    currency: Mapped[str] = mapped_column(Text, nullable=False, server_default="USD")
    # Agreed total before tax (per billing period when recurring). None = not known.
    total_cents: Mapped[int | None] = mapped_column(BigInteger)
    # reading, needs_review, draft, confirmed, failed, rejected
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default="draft")
    parser_confidence: Mapped[Decimal | None] = mapped_column(Numeric(4, 3))
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    lines: Mapped[list["AgreementLine"]] = relationship(
        back_populates="agreement",
        order_by="AgreementLine.position",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )


class AgreementLine(IdMixin, Base):
    __tablename__ = "agreement_lines"

    agreement_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("agreements.id", ondelete="CASCADE"), nullable=False, index=True
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    sku: Mapped[str | None] = mapped_column(Text)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    description_norm: Mapped[str] = mapped_column(Text, nullable=False)
    fingerprint: Mapped[str] = mapped_column(Text, nullable=False)
    quantity: Mapped[Decimal | None] = mapped_column(Numeric(12, 3))  # None = no quantity limit
    unit_price_cents: Mapped[int] = mapped_column(BigInteger, nullable=False)
    total_cents: Mapped[int | None] = mapped_column(BigInteger)
    parser_confidence: Mapped[Decimal | None] = mapped_column(Numeric(4, 3))

    agreement: Mapped[Agreement] = relationship(back_populates="lines")
