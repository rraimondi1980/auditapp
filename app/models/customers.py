import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, String, Text, false, true
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, IdMixin, UpdatedMixin


class Customer(IdMixin, UpdatedMixin, Base):
    """The paying account: a business or a person."""

    __tablename__ = "customers"

    email: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    name: Mapped[str | None] = mapped_column(Text)
    industry: Mapped[str | None] = mapped_column(Text)  # marketing segment only
    kind: Mapped[str] = mapped_column(Text, nullable=False, server_default="customer")
    is_admin: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )

    stripe_customer_id: Mapped[str | None] = mapped_column(Text, unique=True)
    subscription_status: Mapped[str] = mapped_column(Text, nullable=False, server_default="none")
    subscription_id: Mapped[str | None] = mapped_column(Text)
    current_period_end: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    digest_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=true()
    )
    timezone: Mapped[str] = mapped_column(Text, nullable=False, server_default="America/Regina")
    last_invoice_received_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    @property
    def is_paid(self) -> bool:
        return self.subscription_status in ("active", "trialing")


class MagicLink(IdMixin, Base):
    __tablename__ = "magic_links"

    customer_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("customers.id", ondelete="CASCADE"), nullable=False, index=True
    )
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ForwardingAlias(IdMixin, Base):
    __tablename__ = "forwarding_aliases"

    customer_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("customers.id", ondelete="CASCADE"), nullable=False, index=True
    )
    token: Mapped[str] = mapped_column(Text, unique=True, nullable=False, index=True)
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=true()
    )
    rotated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
