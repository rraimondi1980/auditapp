"""Detection rules. Pure functions: no DB access. All amounts are integer cents.

"Monthly impact" always uses monthly equivalents so annual and monthly billing compare fairly.
"""

from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from .confidence import finding_confidence
from .config import (
    GHOST_GRACE_DAYS,
    HIGH_MONTHLY_IMPACT_CENTS,
    NEW_ITEM_MEDIUM_CENTS,
    PRICE_HIGH_PCT,
    PRICE_MIN_MONTHLY_IMPACT_CENTS,
    PRICE_PCT_THRESHOLD,
    RENEWAL_WINDOW_DAYS,
    SEAT_JUMP_MIN_UNITS,
    SEAT_JUMP_PCT,
)
from .impact import annual, fmt_usd, interval_length_months, qty_times_price, to_monthly
from .types import BaselineV, ExpectationV, InvoiceV, LineV

FLAGS = (
    "ghost_charge",
    "seat_jump",
    "price_increase",
    "duplicate_charge",
    "new_item",
    "renewal_upcoming",
    # Agreed prices (app/diff/agreements.py)
    "above_agreed_price",
    "more_than_ordered",
    "not_on_agreement",
    "over_agreed_total",
)


@dataclass
class Finding:
    flag: str
    severity: str
    fingerprint: str
    description: str
    old_value: dict
    new_value: dict
    monthly_impact_cents: int
    confidence: float
    annual_impact_cents: int | None = None
    baseline_id: Any = None
    review_reason: str = "low_line_confidence"
    extra: dict = field(default_factory=dict)
    agreement_id: Any = None
    one_time_impact_cents: int | None = None  # one-time overcharge (monthly impact is then 0)

    def __post_init__(self):
        if self.annual_impact_cents is None:
            self.annual_impact_cents = annual(self.monthly_impact_cents)


def _q(v: Decimal) -> str:
    v = Decimal(v)
    return format(v.normalize(), "f") if v == v.to_integral() else str(v)


def _line_value(line: LineV) -> dict:
    return {
        "description": line.description,
        "quantity": _q(line.quantity),
        "unit_price_cents": line.unit_price_cents,
        "total_cents": line.total_cents,
        "monthly_equivalent_cents": line.monthly_equivalent_cents,
        "billing_interval": line.billing_interval,
        "interval_months": line.interval_months,
    }


def _base_value(base: BaselineV) -> dict:
    return {
        "description": base.display_description,
        "description_norm": base.description_norm,
        "fingerprint": base.fingerprint,
        "quantity": _q(base.quantity),
        "unit_price_cents": base.unit_price_cents,
        "monthly_equivalent_cents": base.monthly_equivalent_cents,
        "billing_interval": base.billing_interval,
        "interval_months": base.interval_months,
    }


def _reason(line: LineV) -> str:
    return "low_line_confidence" if line.math_ok else "math_mismatch"


def _conf(invoice: InvoiceV, line: LineV, match_conf: float) -> float:
    return finding_confidence(invoice.confidence, line.confidence, match_conf)


# --- 1. price_increase ----------------------------------------------------------------------


def price_increase(
    base: BaselineV, line: LineV, invoice: InvoiceV, match_conf: float
) -> list[Finding]:
    base_len = interval_length_months(base.billing_interval, base.interval_months)
    line_len = interval_length_months(line.billing_interval, line.interval_months)
    if base_len == line_len or None in (base_len, line_len):
        old, new = base.unit_price_cents, line.unit_price_cents
        interval, months = line.billing_interval, line.interval_months
    else:
        # Billing interval changed (e.g. monthly -> annual): compare monthly unit prices.
        old = to_monthly(base.unit_price_cents, base.billing_interval, base.interval_months)
        new = to_monthly(line.unit_price_cents, line.billing_interval, line.interval_months)
        interval, months = "month", None
    if new <= old:
        return []
    pct = (Decimal(new - old) / old) if old > 0 else None
    if pct is not None and pct < Decimal(str(PRICE_PCT_THRESHOLD)):
        return []
    monthly = to_monthly(qty_times_price(line.quantity, new - old), interval, months)
    if monthly < PRICE_MIN_MONTHLY_IMPACT_CENTS:
        return []
    high = (
        pct is None or pct >= Decimal(str(PRICE_HIGH_PCT)) or monthly >= HIGH_MONTHLY_IMPACT_CENTS
    )
    pct_text = f" (+{pct * 100:.1f}%)" if pct is not None else ""
    return [
        Finding(
            flag="price_increase",
            severity="high" if high else "medium",
            fingerprint=base.fingerprint,
            description=(
                f"{line.description}: unit price went from {fmt_usd(old)} to {fmt_usd(new)}"
                f"{pct_text} on {_q(line.quantity)} units"
            ),
            old_value=_base_value(base),
            new_value={**_line_value(line), "pct": str(round(pct, 4)) if pct is not None else None},
            monthly_impact_cents=monthly,
            confidence=_conf(invoice, line, match_conf),
            baseline_id=base.id,
            review_reason=_reason(line),
        )
    ]


# --- 2. seat_jump ---------------------------------------------------------------------------


def _latest(exps: list[ExpectationV], kind: str, fps: set[str], allow_vendor_wide: bool):
    matches = [
        e
        for e in exps
        if e.kind == kind
        and (e.fingerprint in fps or (allow_vendor_wide and e.fingerprint is None))
    ]
    return max(matches, key=lambda e: e.effective_on) if matches else None


def seat_jump(
    base: BaselineV,
    line: LineV,
    invoice: InvoiceV,
    match_conf: float,
    expectations: list[ExpectationV],
) -> list[Finding]:
    old_q, new_q = Decimal(base.quantity), Decimal(line.quantity)
    delta = new_q - old_q
    if delta <= 0:
        return []  # quantity decreases are never flagged
    by_units = delta >= SEAT_JUMP_MIN_UNITS
    by_pct = old_q > 0 and (delta / old_q) >= Decimal(str(SEAT_JUMP_PCT))
    if not (by_units or by_pct or old_q == 0):
        return []
    monthly = to_monthly(
        qty_times_price(delta, line.unit_price_cents), line.billing_interval, line.interval_months
    )
    desc = f"{line.description}: quantity went from {_q(old_q)} to {_q(new_q)} (+{_q(delta)})"
    exp = _latest(expectations, "expected_quantity", {line.fingerprint, base.fingerprint}, False)
    new_value = _line_value(line)
    if exp is not None and exp.expected_quantity is not None and new_q > exp.expected_quantity:
        desc += f"; you told us you use {_q(exp.expected_quantity)}"
        new_value["expected_quantity"] = _q(exp.expected_quantity)
    return [
        Finding(
            flag="seat_jump",
            severity="high" if monthly >= HIGH_MONTHLY_IMPACT_CENTS else "medium",
            fingerprint=base.fingerprint,
            description=desc,
            old_value=_base_value(base),
            new_value=new_value,
            monthly_impact_cents=monthly,
            confidence=_conf(invoice, line, match_conf),
            baseline_id=base.id,
            review_reason=_reason(line),
        )
    ]


# --- 3. ghost_charge ------------------------------------------------------------------------


def ghost_charge(
    line: LineV,
    invoice: InvoiceV,
    expectations: list[ExpectationV],
    base: BaselineV | None = None,
    match_conf: float = 1.0,
) -> list[Finding]:
    fps = {line.fingerprint} | ({base.fingerprint} if base else set())
    fp = base.fingerprint if base else line.fingerprint
    inv_date = invoice.invoice_date
    base_id = base.id if base else None

    cancelled = _latest(expectations, "cancelled", fps, True)
    if (
        cancelled is not None
        and inv_date is not None
        and inv_date > cancelled.effective_on + timedelta(days=GHOST_GRACE_DAYS)
        and line.total_cents > 0
    ):
        monthly = line.monthly_equivalent_cents or line.total_cents
        return [
            Finding(
                flag="ghost_charge",
                severity="high",
                fingerprint=fp,
                description=(
                    f"{line.description}: still billed {fmt_usd(line.total_cents)} although you "
                    f"cancelled it on {cancelled.effective_on.isoformat()}"
                ),
                old_value={"cancelled_on": cancelled.effective_on.isoformat()},
                new_value={**_line_value(line), "reason": "cancelled"},
                monthly_impact_cents=monthly,
                confidence=_conf(invoice, line, match_conf),
                baseline_id=base_id,
                review_reason=_reason(line),
            )
        ]

    qexp = _latest(expectations, "expected_quantity", fps, False)
    if (
        qexp is not None
        and qexp.expected_quantity is not None
        and (inv_date is None or inv_date >= qexp.effective_on)
        and Decimal(line.quantity) > qexp.expected_quantity
    ):
        extra = Decimal(line.quantity) - qexp.expected_quantity
        monthly = to_monthly(
            qty_times_price(extra, line.unit_price_cents),
            line.billing_interval,
            line.interval_months,
        )
        return [
            Finding(
                flag="ghost_charge",
                severity="high",
                fingerprint=fp,
                description=(
                    f"{line.description}: billed for {_q(line.quantity)} but you use "
                    f"{_q(qexp.expected_quantity)} ({_q(extra)} extra at "
                    f"{fmt_usd(line.unit_price_cents)} each)"
                ),
                old_value={"expected_quantity": _q(qexp.expected_quantity)},
                new_value={
                    **_line_value(line),
                    "reason": "expected_quantity",
                    "extra_quantity": _q(extra),
                },
                monthly_impact_cents=monthly,
                confidence=_conf(invoice, line, match_conf),
                baseline_id=base_id,
                review_reason=_reason(line),
            )
        ]
    return []


# --- 4. duplicate_charge --------------------------------------------------------------------


def _line_period(line: LineV, invoice: InvoiceV) -> tuple[date | None, date | None]:
    start = line.period_start or invoice.period_start or invoice.invoice_date
    end = line.period_end or invoice.period_end or invoice.invoice_date
    return start, end


def periods_overlap(a: tuple[date | None, date | None], b: tuple[date | None, date | None]) -> bool:
    """Ranges overlap by at least a day. Single-date 'periods' (no period known, so the invoice
    date stands in) overlap only when the dates are equal. Unknown dates never overlap."""
    (a0, a1), (b0, b1) = a, b
    if None in (a0, a1, b0, b1):
        return False
    if a0 == a1 and b0 == b1:
        return a0 == b0
    if a0 == a1 or b0 == b1:  # point vs range: inside it
        point, (lo, hi) = (a0, (b0, b1)) if a0 == a1 else (b0, (a0, a1))
        return lo <= point <= hi
    return (min(a1, b1) - max(a0, b0)).days >= 1


def _dup_amount(line: LineV) -> int:
    return line.monthly_equivalent_cents or line.total_cents


def find_duplicates(invoice: InvoiceV, prior_invoices: list[InvoiceV]) -> list[Finding]:
    """Within one invoice: same fingerprint, same unit price, overlapping period.
    Across invoices from the same vendor: same fingerprint, same total, and overlapping billing
    period or the same invoice number. Impact = the duplicate (later) line. One finding per
    fingerprint per invoice (the DB keeps (invoice, flag, fingerprint) unique)."""
    dup_lines: dict[str, list[tuple[LineV, str]]] = {}

    lines = sorted(invoice.lines, key=lambda ln: ln.position)
    for i, later in enumerate(lines):
        for earlier in lines[:i]:
            if (
                earlier.fingerprint == later.fingerprint
                and earlier.unit_price_cents == later.unit_price_cents
                and periods_overlap(_line_period(earlier, invoice), _line_period(later, invoice))
            ):
                dup_lines.setdefault(later.fingerprint, []).append((later, "same_invoice"))
                break

    for line in lines:
        if any(ln is line for ln, _ in dup_lines.get(line.fingerprint, [])):
            continue
        for prior in prior_invoices:
            if prior.id == invoice.id:
                continue
            same_number = bool(
                invoice.invoice_number
                and prior.invoice_number
                and invoice.invoice_number.strip().lower() == prior.invoice_number.strip().lower()
            )
            hit = next(
                (
                    p
                    for p in prior.lines
                    if p.fingerprint == line.fingerprint
                    and p.total_cents == line.total_cents
                    and (
                        same_number
                        or periods_overlap(_line_period(p, prior), _line_period(line, invoice))
                    )
                ),
                None,
            )
            if hit is not None:
                dup_lines.setdefault(line.fingerprint, []).append(
                    (line, f"invoice:{prior.invoice_number or prior.id}")
                )
                break

    findings = []
    for fp, items in dup_lines.items():
        monthly = sum(_dup_amount(ln) for ln, _ in items)
        total = sum(ln.total_cents for ln, _ in items)
        first = items[0][0]
        where = items[0][1]
        if where == "same_invoice":
            desc = (
                f"{first.description}: charged twice on the same invoice ({fmt_usd(total)} extra)"
            )
        else:
            desc = (
                f"{first.description}: {fmt_usd(total)} also billed on an earlier invoice "
                f"for the same period"
            )
        findings.append(
            Finding(
                flag="duplicate_charge",
                severity="high",
                fingerprint=fp,
                description=desc,
                old_value={"matched": where},
                new_value={
                    **_line_value(first),
                    "duplicate_total_cents": total,
                    "duplicate_count": len(items),
                },
                monthly_impact_cents=monthly,
                confidence=min(_conf(invoice, ln, 1.0) for ln, _ in items),
                review_reason=_reason(first),
            )
        )
    return findings


# --- 5. new_item ----------------------------------------------------------------------------


def new_item(line: LineV, invoice: InvoiceV) -> Finding:
    monthly = line.monthly_equivalent_cents
    return Finding(
        flag="new_item",
        severity="medium" if monthly >= NEW_ITEM_MEDIUM_CENTS else "low",
        fingerprint=line.fingerprint,
        description=f"New charge: {line.description} ({fmt_usd(line.total_cents)})",
        old_value={},
        new_value=_line_value(line),
        monthly_impact_cents=monthly,
        confidence=_conf(invoice, line, 1.0),
        review_reason=_reason(line),
    )


# --- 6. renewal_upcoming --------------------------------------------------------------------


def line_renewal_date(line: LineV, invoice: InvoiceV) -> date | None:
    if line.renewal_date:
        return line.renewal_date
    if invoice.renewal_date:
        return invoice.renewal_date
    length = interval_length_months(line.billing_interval, line.interval_months) or 0
    if length >= 12 and line.period_end:
        return line.period_end
    return None


def renewal(
    line: LineV, invoice: InvoiceV, base: BaselineV | None, today: date | None = None
) -> list[Finding]:
    today = today or date.today()
    rd = line_renewal_date(line, invoice)
    if rd is None:
        return []
    days = (rd - today).days
    if not 0 <= days <= RENEWAL_WINDOW_DAYS:
        return []
    monthly = line.monthly_equivalent_cents
    return [
        Finding(
            flag="renewal_upcoming",
            severity="low",
            fingerprint=base.fingerprint if base else line.fingerprint,
            description=(
                f"{line.description} renews on {rd.isoformat()} (in {days} days), "
                f"about {fmt_usd(annual(monthly))}/year"
            ),
            old_value={},
            new_value={**_line_value(line), "renewal_date": rd.isoformat()},
            monthly_impact_cents=monthly,
            confidence=_conf(invoice, line, 1.0),
            baseline_id=base.id if base else None,
            review_reason=_reason(line),
        )
    ]
