"""Customer overrides of an item's billing interval.

Customers can set the interval of any line item or expectation to one of
one_time | monthly | quarterly | yearly | custom (custom also takes a length in months).
An override is stored as an expectation (kind='billing_interval', or on a cancelled /
expected_quantity expectation), so it sticks to the item: lines with the same fingerprint on
future invoices get the same interval, and the item's baseline is updated right away.
"""

import uuid

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.diff.impact import (
    MAX_CUSTOM_MONTHS,
    OVERRIDE_TO_STORED,
    monthly_equivalent,
    qty_times_price,
)
from app.diff.match import match_line
from app.models import Baseline, Expectation, Invoice, LineItem
from app.models.base import utcnow


def parse_override(value: str, interval_months: int | None) -> tuple[str, int | None]:
    """Customer vocabulary -> (stored interval, months). Raises 422 on bad input."""
    if value not in OVERRIDE_TO_STORED:
        raise HTTPException(
            422, "billing_interval must be one of: " + ", ".join(OVERRIDE_TO_STORED)
        )
    stored = OVERRIDE_TO_STORED[value]
    if stored == "custom":
        if interval_months is None or not 1 <= interval_months <= MAX_CUSTOM_MONTHS:
            raise HTTPException(
                422, f"interval_months (1-{MAX_CUSTOM_MONTHS}) is required for a custom interval"
            )
        return stored, interval_months
    if interval_months is not None:
        raise HTTPException(422, "interval_months is only used with billing_interval=custom")
    return stored, None


def set_line_interval(li: LineItem, interval: str, months: int | None) -> None:
    li.billing_interval = interval
    li.interval_months = months if interval == "custom" else None
    li.monthly_equivalent_cents = monthly_equivalent(li.total_cents, interval, li.interval_months)
    li.interval_overridden = True


def item_fingerprint(db: Session, li: LineItem) -> str:
    """The fingerprint the item is tracked under: its matched baseline's, else its own."""
    baselines = db.scalars(
        select(Baseline).where(
            Baseline.customer_id == li.customer_id, Baseline.vendor_id == li.vendor_id
        )
    ).all()
    base, _ = match_line(baselines, li.fingerprint, li.description_norm)
    return base.fingerprint if base is not None else li.fingerprint


def apply_to_baseline(
    db: Session, customer_id, vendor_id, fingerprint: str, interval: str, months: int | None
) -> None:
    b = db.scalar(
        select(Baseline).where(
            Baseline.customer_id == customer_id,
            Baseline.vendor_id == vendor_id,
            Baseline.fingerprint == fingerprint,
        )
    )
    if b is None:
        return
    b.billing_interval = interval
    b.interval_months = months if interval == "custom" else None
    total = qty_times_price(b.quantity, b.unit_price_cents)
    b.monthly_equivalent_cents = monthly_equivalent(total, interval, b.interval_months)


def upsert_interval_override(
    db: Session,
    customer_id: uuid.UUID,
    vendor_id: uuid.UUID,
    fingerprint: str,
    interval: str,
    months: int | None,
    note: str | None = None,
) -> Expectation:
    """One billing_interval expectation per item: replace any earlier one."""
    for old in db.scalars(
        select(Expectation).where(
            Expectation.customer_id == customer_id,
            Expectation.vendor_id == vendor_id,
            Expectation.fingerprint == fingerprint,
            Expectation.kind == "billing_interval",
        )
    ):
        db.delete(old)
    exp = Expectation(
        customer_id=customer_id,
        vendor_id=vendor_id,
        fingerprint=fingerprint,
        kind="billing_interval",
        billing_interval=interval,
        interval_months=months,
        effective_on=utcnow().date(),
        note=note,
    )
    db.add(exp)
    db.flush()
    apply_to_baseline(db, customer_id, vendor_id, fingerprint, interval, months)
    return exp


def load_overrides(db: Session, customer_id, vendor_id) -> dict[str, tuple[str, int | None]]:
    """{fingerprint: (interval, months)} from the newest expectation that sets an interval."""
    rows = db.scalars(
        select(Expectation)
        .where(
            Expectation.customer_id == customer_id,
            Expectation.vendor_id == vendor_id,
            Expectation.fingerprint.is_not(None),
            Expectation.billing_interval.is_not(None),
        )
        .order_by(Expectation.created_at)
    ).all()
    return {e.fingerprint: (e.billing_interval, e.interval_months) for e in rows}


def apply_overrides(db: Session, invoice: Invoice) -> int:
    """Give new lines the interval the customer set for that item. Returns lines changed."""
    if invoice.vendor_id is None:
        return 0
    overrides = load_overrides(db, invoice.customer_id, invoice.vendor_id)
    if not overrides:
        return 0
    baselines = db.scalars(
        select(Baseline).where(
            Baseline.customer_id == invoice.customer_id,
            Baseline.vendor_id == invoice.vendor_id,
            Baseline.fingerprint.in_(overrides.keys()),
        )
    ).all()
    changed = 0
    for li in invoice.lines:
        fp = li.fingerprint if li.fingerprint in overrides else None
        if fp is None and baselines:
            base, _ = match_line(baselines, li.fingerprint, li.description_norm)
            fp = base.fingerprint if base is not None else None
        if fp is None:
            continue
        interval, months = overrides[fp]
        set_line_interval(li, interval, months)
        changed += 1
    db.flush()
    return changed
