"""Small builders for the pure rule tests (no DB)."""

from datetime import date
from decimal import Decimal

from app.diff.impact import monthly_equivalent, qty_times_price
from app.diff.normalize import fingerprint, normalize_text
from app.diff.types import BaselineV, ExpectationV, InvoiceV, LineV


def line(
    desc,
    qty,
    unit_cents,
    *,
    interval="month",
    sku=None,
    total=None,
    conf=1.0,
    position=0,
    period=(None, None),
    renewal=None,
    math_ok=True,
) -> LineV:
    qty = Decimal(str(qty))
    total = qty_times_price(qty, unit_cents) if total is None else total
    return LineV(
        fingerprint=fingerprint(sku, desc),
        description=desc,
        description_norm=normalize_text(desc),
        quantity=qty,
        unit_price_cents=unit_cents,
        total_cents=total,
        monthly_equivalent_cents=monthly_equivalent(total, interval),
        billing_interval=interval,
        confidence=conf,
        period_start=period[0],
        period_end=period[1],
        renewal_date=renewal,
        position=position,
        math_ok=math_ok,
    )


def base_from(ln: LineV, id="b1") -> BaselineV:
    return BaselineV(
        id=id,
        fingerprint=ln.fingerprint,
        description_norm=ln.description_norm,
        display_description=ln.description,
        quantity=ln.quantity,
        unit_price_cents=ln.unit_price_cents,
        monthly_equivalent_cents=ln.monthly_equivalent_cents,
        billing_interval=ln.billing_interval,
    )


def invoice(
    *lines,
    id="inv-new",
    on=date(2027, 1, 1),
    number=None,
    conf=1.0,
    period=(None, None),
    renewal=None,
) -> InvoiceV:
    return InvoiceV(
        id=id,
        invoice_date=on,
        invoice_number=number,
        confidence=conf,
        period_start=period[0],
        period_end=period[1],
        renewal_date=renewal,
        lines=list(lines),
    )


def cancelled(fp=None, on=date(2026, 11, 1)) -> ExpectationV:
    return ExpectationV(kind="cancelled", effective_on=on, fingerprint=fp)


def expected_qty(fp, qty, on=date(2026, 11, 1)) -> ExpectationV:
    return ExpectationV(
        kind="expected_quantity",
        effective_on=on,
        fingerprint=fp,
        expected_quantity=Decimal(str(qty)),
    )
