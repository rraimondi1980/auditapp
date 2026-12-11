import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    Text,
    UniqueConstraint,
    false,
    true,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, IdMixin, JSONType, UpdatedMixin


class Upload(IdMixin, Base):
    """Every raw file, from email, the portal or the free audit."""

    __tablename__ = "uploads"
    __table_args__ = (UniqueConstraint("customer_id", "sha256"),)

    customer_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("customers.id", ondelete="CASCADE"), nullable=False, index=True
    )
    source: Mapped[str] = mapped_column(Text, nullable=False)  # email, portal, audit
    filename: Mapped[str] = mapped_column(Text, nullable=False)
    content_type: Mapped[str] = mapped_column(Text, nullable=False)
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    storage_key: Mapped[str] = mapped_column(Text, nullable=False)
    email_message_id: Mapped[str | None] = mapped_column(Text)
    email_from: Mapped[str | None] = mapped_column(Text)
    sha256: Mapped[str] = mapped_column(Text, nullable=False)
    vendor_hint: Mapped[str | None] = mapped_column(Text)


class ParseJob(IdMixin, UpdatedMixin, Base):
    __tablename__ = "parse_jobs"
    __table_args__ = (Index("ix_parse_jobs_status_created_at", "status", "created_at"),)

    upload_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("uploads.id", ondelete="CASCADE"), nullable=False, index=True
    )
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default="queued")
    parser: Mapped[str] = mapped_column(Text, nullable=False)  # textract, spreadsheet
    external_job_id: Mapped[str | None] = mapped_column(Text)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    last_error: Mapped[str | None] = mapped_column(Text)
    locked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Invoice(IdMixin, UpdatedMixin, Base):
    __tablename__ = "invoices"
    __table_args__ = (
        Index("ix_invoices_customer_vendor_date", "customer_id", "vendor_id", "invoice_date"),
        # Deliberately NOT unique (spec change, see DECISIONS.md): a different file with the same
        # invoice number from the same vendor is stored and flagged as duplicate_charge.
        Index("ix_invoices_customer_vendor_number", "customer_id", "vendor_id", "invoice_number"),
    )

    customer_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("customers.id", ondelete="CASCADE"), nullable=False
    )
    vendor_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("vendors.id"))
    upload_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("uploads.id", ondelete="CASCADE"), nullable=False, index=True
    )
    invoice_number: Mapped[str | None] = mapped_column(Text)
    invoice_date: Mapped[date | None] = mapped_column(Date)
    period_start: Mapped[date | None] = mapped_column(Date)
    period_end: Mapped[date | None] = mapped_column(Date)
    renewal_date: Mapped[date | None] = mapped_column(Date)
    currency: Mapped[str] = mapped_column(Text, nullable=False, server_default="USD")
    subtotal_cents: Mapped[int | None] = mapped_column(BigInteger)
    tax_cents: Mapped[int | None] = mapped_column(BigInteger)
    total_cents: Mapped[int | None] = mapped_column(BigInteger)
    parser_confidence: Mapped[Decimal | None] = mapped_column(Numeric(4, 3))
    # parsed, needs_review, published, rejected
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default="parsed")
    raw_json: Mapped[dict | None] = mapped_column(JSONType)
    vendor_name_raw: Mapped[str | None] = mapped_column(Text)
    po_number: Mapped[str | None] = mapped_column(Text)  # PO / quote number printed on it
    # The agreed-prices agreement this invoice was checked against, if any.
    agreement_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("agreements.id", ondelete="SET NULL"), index=True
    )

    lines: Mapped[list["LineItem"]] = relationship(
        back_populates="invoice", order_by="LineItem.position", cascade="all, delete-orphan"
    )


class LineItem(IdMixin, Base):
    __tablename__ = "line_items"
    __table_args__ = (
        Index("ix_line_items_customer_vendor_fp", "customer_id", "vendor_id", "fingerprint"),
    )

    invoice_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("invoices.id", ondelete="CASCADE"), nullable=False, index=True
    )
    customer_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("customers.id", ondelete="CASCADE"), nullable=False
    )
    vendor_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("vendors.id"))
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    sku: Mapped[str | None] = mapped_column(Text)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    description_norm: Mapped[str] = mapped_column(Text, nullable=False)
    fingerprint: Mapped[str] = mapped_column(Text, nullable=False)
    quantity: Mapped[Decimal] = mapped_column(Numeric(12, 3), nullable=False, server_default="1")
    unit_price_cents: Mapped[int] = mapped_column(BigInteger, nullable=False)
    total_cents: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # month, quarter, year, custom, one_time, unknown ("unknown" is treated as monthly)
    billing_interval: Mapped[str] = mapped_column(Text, nullable=False, server_default="unknown")
    interval_months: Mapped[int | None] = mapped_column(Integer)  # length when interval=custom
    interval_overridden: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    monthly_equivalent_cents: Mapped[int] = mapped_column(BigInteger, nullable=False)
    parser_confidence: Mapped[Decimal | None] = mapped_column(Numeric(4, 3))
    period_start: Mapped[date | None] = mapped_column(Date)
    period_end: Mapped[date | None] = mapped_column(Date)
    math_ok: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=true()
    )

    invoice: Mapped[Invoice] = relationship(back_populates="lines")
