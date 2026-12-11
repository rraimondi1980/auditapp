import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    Numeric,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, IdMixin, JSONType, UpdatedMixin


class Baseline(IdMixin, UpdatedMixin, Base):
    """Latest accepted state of each recurring line item."""

    __tablename__ = "baselines"
    __table_args__ = (UniqueConstraint("customer_id", "vendor_id", "fingerprint"),)

    customer_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("customers.id", ondelete="CASCADE"), nullable=False
    )
    vendor_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("vendors.id", ondelete="CASCADE"), nullable=False, index=True
    )
    fingerprint: Mapped[str] = mapped_column(Text, nullable=False)
    description_norm: Mapped[str] = mapped_column(Text, nullable=False)
    display_description: Mapped[str] = mapped_column(Text, nullable=False)
    quantity: Mapped[Decimal] = mapped_column(Numeric(12, 3), nullable=False)
    unit_price_cents: Mapped[int] = mapped_column(BigInteger, nullable=False)
    monthly_equivalent_cents: Mapped[int] = mapped_column(BigInteger, nullable=False)
    billing_interval: Mapped[str] = mapped_column(Text, nullable=False)
    interval_months: Mapped[int | None] = mapped_column(Integer)  # length when interval=custom
    renewal_date: Mapped[date | None] = mapped_column(Date)
    first_seen_invoice_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("invoices.id", ondelete="SET NULL")
    )
    last_invoice_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("invoices.id", ondelete="SET NULL")
    )
    first_seen_on: Mapped[date] = mapped_column(Date, nullable=False)
    last_seen_on: Mapped[date] = mapped_column(Date, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default="active")


class Expectation(IdMixin, UpdatedMixin, Base):
    """What the customer tells us is true; powers ghost-charge detection."""

    __tablename__ = "expectations"

    customer_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("customers.id", ondelete="CASCADE"), nullable=False, index=True
    )
    vendor_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("vendors.id", ondelete="CASCADE"), nullable=False
    )
    fingerprint: Mapped[str | None] = mapped_column(Text)  # null means whole vendor
    # cancelled, expected_quantity, billing_interval
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    expected_quantity: Mapped[Decimal | None] = mapped_column(Numeric(12, 3))
    # Customer override of the billing interval for this item (stored vocabulary, see impact.py).
    billing_interval: Mapped[str | None] = mapped_column(Text)
    interval_months: Mapped[int | None] = mapped_column(Integer)
    effective_on: Mapped[date] = mapped_column(Date, nullable=False)
    note: Mapped[str | None] = mapped_column(Text)


class Diff(IdMixin, UpdatedMixin, Base):
    """A month-over-month finding."""

    __tablename__ = "diffs"
    __table_args__ = (UniqueConstraint("invoice_id", "flag", "fingerprint"),)

    customer_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("customers.id", ondelete="CASCADE"), nullable=False, index=True
    )
    vendor_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("vendors.id", ondelete="CASCADE"), nullable=False
    )
    invoice_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("invoices.id", ondelete="CASCADE"), nullable=False
    )
    baseline_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("baselines.id", ondelete="SET NULL")
    )
    fingerprint: Mapped[str] = mapped_column(Text, nullable=False)
    # ghost_charge, seat_jump, price_increase, duplicate_charge, new_item, renewal_upcoming,
    # above_agreed_price, more_than_ordered, not_on_agreement, over_agreed_total
    flag: Mapped[str] = mapped_column(Text, nullable=False)
    # Set on agreed-prices findings; deleting the agreement deletes its findings.
    agreement_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("agreements.id", ondelete="CASCADE"), index=True
    )
    # One-time overcharges (one-time agreements) are not monthly: monthly/annual impact are 0 and
    # the amount is here instead.
    one_time_impact_cents: Mapped[int | None] = mapped_column(BigInteger)
    severity: Mapped[str] = mapped_column(Text, nullable=False)  # high, medium, low
    description: Mapped[str] = mapped_column(Text, nullable=False)
    old_value: Mapped[dict | None] = mapped_column(JSONType)
    new_value: Mapped[dict | None] = mapped_column(JSONType)
    monthly_impact_cents: Mapped[int] = mapped_column(BigInteger, nullable=False)
    annual_impact_cents: Mapped[int] = mapped_column(BigInteger, nullable=False)
    confidence: Mapped[Decimal] = mapped_column(Numeric(4, 3), nullable=False)
    # published, needs_review, dismissed, rejected
    status: Mapped[str] = mapped_column(Text, nullable=False)
    dismissed_reason: Mapped[str | None] = mapped_column(Text)
    digest_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("digests.id", ondelete="SET NULL"), index=True
    )


class ReviewItem(IdMixin, UpdatedMixin, Base):
    __tablename__ = "review_items"

    customer_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("customers.id", ondelete="CASCADE"), nullable=False, index=True
    )
    invoice_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("invoices.id", ondelete="CASCADE")
    )
    diff_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("diffs.id", ondelete="CASCADE"))
    upload_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("uploads.id", ondelete="CASCADE")
    )
    agreement_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("agreements.id", ondelete="CASCADE")
    )
    # low_invoice_confidence, low_line_confidence, math_mismatch, vendor_unresolved,
    # parse_failed, email_body, low_agreement_confidence
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default="open")
    resolved_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("customers.id"))
    resolution: Mapped[dict | None] = mapped_column(JSONType)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
