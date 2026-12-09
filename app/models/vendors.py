import uuid

from sqlalchemy import ForeignKey, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, IdMixin, UpdatedMixin


class Vendor(IdMixin, UpdatedMixin, Base):
    __tablename__ = "vendors"
    __table_args__ = (UniqueConstraint("customer_id", "normalized_name"),)

    customer_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("customers.id", ondelete="CASCADE"), nullable=False, index=True
    )
    display_name: Mapped[str] = mapped_column(Text, nullable=False)
    normalized_name: Mapped[str] = mapped_column(Text, nullable=False)
    category: Mapped[str | None] = mapped_column(Text)  # software, backup, security, other


class VendorAlias(IdMixin, Base):
    """Lets "MSFT", "Microsoft Corporation" and "Microsoft 365" resolve to one vendor."""

    __tablename__ = "vendor_aliases"
    __table_args__ = (UniqueConstraint("vendor_id", "alias_normalized"),)

    vendor_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("vendors.id", ondelete="CASCADE"), nullable=False, index=True
    )
    alias_normalized: Mapped[str] = mapped_column(Text, nullable=False)
