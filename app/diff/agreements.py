"""Agreed prices: check an invoice against the quote / PO / contract it belongs to.

Pure functions, no DB (the DB side is app/agreements.py). All amounts are integer cents.

Four findings, all on the invoice being checked:
- above_agreed_price: unit price above the agreed price, by more than 1% AND more than $1 in
  total on the line (AGREED_PRICE_MIN_PCT / AGREED_MIN_CENTS). Impact: the difference x quantity.
- more_than_ordered: quantity above the agreed quantity. One-time agreements count quantities
  across all invoices on the agreement (partial deliveries); recurring ones compare each invoice
  with the agreed quantity per period. Impact: the extra units at the lower of the billed and
  agreed price (the price difference on them is already in above_agreed_price).
- not_on_agreement: a charge with no matching agreement line. Impact: the line total.
- over_agreed_total: billed (before tax) more than the agreed total. One-time agreements count
  across all invoices; recurring ones per invoice. Only the part NOT already explained by the
  other three findings is reported, so no dollar is counted twice.

Tax lines are left out of every comparison. One-time agreements report one-time amounts
(monthly impact 0); recurring agreements report monthly equivalents like the other rules.
"""

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from .confidence import finding_confidence
from .config import AGREED_MIN_CENTS, AGREED_PRICE_MIN_PCT, HIGH_MONTHLY_IMPACT_CENTS
from .impact import fmt_usd, qty_times_price, to_monthly
from .match import match_line
from .rules import Finding, _line_value, _q, _reason
from .types import InvoiceV, LineV

LINE_FLAGS = ("above_agreed_price", "more_than_ordered", "not_on_agreement")
AGREEMENT_FLAGS = (*LINE_FLAGS, "over_agreed_total")

# Which existing rule each agreement finding replaces on the same line (no double counting).
REPLACES = {
    "above_agreed_price": "price_increase",
    "more_than_ordered": "seat_jump",
    "not_on_agreement": "new_item",
}


@dataclass
class AgreementLineV:
    id: Any
    fingerprint: str
    description: str
    description_norm: str
    quantity: Decimal | None  # None = no quantity limit
    unit_price_cents: int


@dataclass
class AgreementV:
    id: Any
    billing_interval: str  # one_time, month, quarter, year
    lines: list[AgreementLineV] = field(default_factory=list)
    total_cents: int | None = None  # agreed total before tax (per period when recurring)
    reference: str | None = None
    currency: str = "USD"

    @property
    def one_time(self) -> bool:
        return self.billing_interval == "one_time"


@dataclass
class AgreementHistory:
    """What earlier invoices on a one-time agreement already billed and reported."""

    billed_cents: int = 0
    billed_qty: dict[Any, Decimal] = field(default_factory=dict)  # agreement line id -> qty
    explained_cents: int = 0  # line findings already reported (not rejected)
    over_total_reported_cents: int = 0


# --- tax lines ------------------------------------------------------------------------------

_TAX_WORDS = {"tax", "taxes", "gst", "hst", "pst", "qst", "vat"}
_TAX_FILLER = {"sales", "state", "provincial", "federal", "local", "city", "county", "rate"}


def is_tax_line(description_norm: str) -> bool:
    """'Sales tax 8.25%', 'GST/HST', 'VAT 20%' yes; 'Tax preparation' no."""
    words = description_norm.split()
    if not any(w in _TAX_WORDS for w in words):
        return False
    return all(w in _TAX_WORDS or w in _TAX_FILLER or w.isdigit() for w in words)


def billable_lines(inv: InvoiceV) -> list[LineV]:
    return [ln for ln in inv.lines if not is_tax_line(ln.description_norm)]


def billed_total(inv: InvoiceV) -> int:
    """Invoice amount compared with the agreed total: every line except tax (credits count)."""
    return sum(ln.total_cents for ln in billable_lines(inv))


# --- the check ------------------------------------------------------------------------------


def _impact(ag: AgreementV, amount: int) -> dict:
    if ag.one_time:
        return {
            "monthly_impact_cents": 0,
            "annual_impact_cents": 0,
            "one_time_impact_cents": amount,
        }
    return {"monthly_impact_cents": to_monthly(amount, ag.billing_interval)}


def _severity(ag: AgreementV, amount: int) -> str:
    size = amount if ag.one_time else to_monthly(amount, ag.billing_interval)
    return "high" if size >= HIGH_MONTHLY_IMPACT_CENTS else "medium"


def _agreed_value(ag: AgreementV, al: AgreementLineV) -> dict:
    return {
        "agreement_id": str(ag.id),
        "reference": ag.reference,
        "description": al.description,
        "quantity": _q(al.quantity) if al.quantity is not None else None,
        "unit_price_cents": al.unit_price_cents,
    }


def check_agreement(
    inv: InvoiceV, ag: AgreementV, history: AgreementHistory | None = None
) -> list[Finding]:
    history = history or AgreementHistory()
    cur = ag.currency
    findings: list[Finding] = []
    explained = 0
    billed_qty = dict(history.billed_qty)

    def add(flag, line, amount, desc, old, new, conf, reason="low_line_confidence", fp=None):
        nonlocal explained
        findings.append(
            Finding(
                flag=flag,
                severity=_severity(ag, amount),
                fingerprint=fp or line.fingerprint,
                description=desc,
                old_value=old,
                new_value=new,
                confidence=conf,
                review_reason=reason,
                agreement_id=ag.id,
                **_impact(ag, amount),
            )
        )
        if flag in LINE_FLAGS:
            explained += amount

    for line in billable_lines(inv):
        if line.total_cents <= 0:
            continue  # credits and free lines are never overcharges
        al, match_conf = match_line(ag.lines, line.fingerprint, line.description_norm)
        reason = _reason(line)
        if al is None:
            conf = finding_confidence(inv.confidence, line.confidence, 1.0)
            add(
                "not_on_agreement",
                line,
                line.total_cents,
                f"{line.description}: not on the agreement ({fmt_usd(line.total_cents, cur)})",
                {"agreement_id": str(ag.id), "reference": ag.reference},
                _line_value(line),
                conf,
                reason,
            )
            continue
        conf = finding_confidence(inv.confidence, line.confidence, match_conf)

        # 1. Above agreed price
        agreed, billed = al.unit_price_cents, line.unit_price_cents
        if billed > agreed:
            over = qty_times_price(line.quantity, billed - agreed)
            pct_floor = qty_times_price(line.quantity, agreed) * Decimal(str(AGREED_PRICE_MIN_PCT))
            floor = max(pct_floor, Decimal(AGREED_MIN_CENTS))
            if over > floor:
                pct = (Decimal(billed - agreed) / agreed * 100) if agreed else None
                pct_text = f" (+{pct:.1f}%)" if pct is not None else ""
                add(
                    "above_agreed_price",
                    line,
                    over,
                    f"{line.description}: billed {fmt_usd(billed, cur)} each, agreed price "
                    f"{fmt_usd(agreed, cur)}{pct_text} on {_q(line.quantity)} units",
                    _agreed_value(ag, al),
                    _line_value(line),
                    conf,
                    reason,
                )

        # 2. More than ordered
        if al.quantity is not None:
            if ag.one_time:
                before = billed_qty.get(al.id, Decimal(0))
                after = before + line.quantity
                billed_qty[al.id] = after
                extra = after - max(al.quantity, before)
                so_far = f"{_q(after)} billed so far, {_q(al.quantity)} ordered"
            else:
                extra = line.quantity - al.quantity
                so_far = f"billed for {_q(line.quantity)}, agreement says {_q(al.quantity)}"
            if extra > 0:
                amount = qty_times_price(extra, min(billed, agreed))
                if amount > 0:
                    add(
                        "more_than_ordered",
                        line,
                        amount,
                        f"{line.description}: {so_far} ({_q(extra)} extra)",
                        _agreed_value(ag, al),
                        {**_line_value(line), "extra_quantity": _q(extra)},
                        conf,
                        reason,
                    )

    # 4. Over the agreed total (only what the line findings don't already explain)
    if ag.total_cents is not None:
        now = billed_total(inv)
        on = f" on {ag.reference}" if ag.reference else ""
        if ag.one_time:
            after = history.billed_cents + now
            over = max(0, after - ag.total_cents)
            unexplained = (
                over - history.explained_cents - explained - history.over_total_reported_cents
            )
            desc = (
                f"Billed {fmt_usd(after, cur)} so far{on} against the agreed total of "
                f"{fmt_usd(ag.total_cents, cur)}"
            )
        else:
            after = now
            unexplained = now - ag.total_cents - explained
            desc = (
                f"Billed {fmt_usd(now, cur)} this period{on} against the agreed "
                f"{fmt_usd(ag.total_cents, cur)}"
            )
        if unexplained > AGREED_MIN_CENTS:
            if explained or history.explained_cents:
                desc += f" ({fmt_usd(unexplained, cur)} not explained by the other findings)"
            add(
                "over_agreed_total",
                None,
                unexplained,
                desc,
                {
                    "agreement_id": str(ag.id),
                    "reference": ag.reference,
                    "total_cents": ag.total_cents,
                },
                {"billed_cents": after, "over_cents": unexplained},
                inv.confidence,
                "low_invoice_confidence",
                fp=f"agreement:{ag.id}",
            )
    return findings
