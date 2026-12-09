"""Plain data views the pure rules operate on (no ORM, no DB)."""

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any


@dataclass
class LineV:
    fingerprint: str
    description: str
    description_norm: str
    quantity: Decimal
    unit_price_cents: int
    total_cents: int
    monthly_equivalent_cents: int
    billing_interval: str = "month"
    interval_months: int | None = None  # length when billing_interval == "custom"
    confidence: float = 1.0
    period_start: date | None = None
    period_end: date | None = None
    renewal_date: date | None = None
    position: int = 0
    math_ok: bool = True


@dataclass
class InvoiceV:
    id: Any
    invoice_date: date | None
    lines: list[LineV] = field(default_factory=list)
    invoice_number: str | None = None
    confidence: float = 1.0
    period_start: date | None = None
    period_end: date | None = None
    renewal_date: date | None = None
    currency: str = "USD"


@dataclass
class BaselineV:
    id: Any
    fingerprint: str
    description_norm: str
    display_description: str
    quantity: Decimal
    unit_price_cents: int
    monthly_equivalent_cents: int
    billing_interval: str = "month"
    interval_months: int | None = None
    renewal_date: date | None = None


@dataclass
class ExpectationV:
    kind: str  # cancelled | expected_quantity | billing_interval
    effective_on: date
    fingerprint: str | None = None  # None = whole vendor
    expected_quantity: Decimal | None = None
