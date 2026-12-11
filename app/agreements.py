"""Agreed prices, DB side: build agreements from reads, match invoices to them, history, state.

The checks themselves are pure (app/diff/agreements.py). Rules the owner set (2026-12-11):
- Nothing is used until the customer confirms the agreement, and confirming requires marking it
  one-time or recurring (monthly, quarterly or yearly).
- An agreement is "open" only if the customer hasn't closed it, its end date hasn't passed and
  it isn't fully billed.
- Low-confidence reads go to the admin review queue before the customer can confirm them.

Matching an invoice (process_invoice calls match_agreement):
1. The invoice's PO / quote number (or the agreement's reference printed anywhere on it) matches
   exactly one confirmed agreement of that vendor that the customer hasn't closed. This still
   links when the agreement is past its end date or fully billed, so billing beyond the order
   is caught.
2. Otherwise, only if the invoice names no PO / quote number: exactly one agreement of that
   vendor is open on the invoice date.
3. Anything less certain: no match. We never guess.
"""

import re
from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.diff.agreements import (
    LINE_FLAGS,
    REPLACES,
    AgreementHistory,
    AgreementLineV,
    AgreementV,
    billable_lines,
    billed_total,
    check_agreement,
)
from app.diff.confidence import (
    invoice_confidence,
    line_confidence,
    math_ok,
    spreadsheet_line_confidence,
)
from app.diff.config import INVOICE_CONFIDENCE_MIN
from app.diff.engine import invoice_date_of, invoice_view, save_findings
from app.diff.impact import qty_times_price, round_cents
from app.diff.match import match_line
from app.diff.normalize import fingerprint, normalize_text
from app.diff.rules import Finding
from app.models import Agreement, AgreementLine, Diff, Invoice, ReviewItem, Upload
from app.models.base import utcnow
from app.parsing.base import ParsedInvoice, ParsedLine

# Customer-facing choice -> stored billing_interval.
BILLING_CHOICES = {
    "one_time": "one_time",
    "monthly": "month",
    "quarterly": "quarter",
    "yearly": "year",
}
STORED_TO_BILLING = {v: k for k, v in BILLING_CHOICES.items()}
SUPERSEDED = "Replaced by an Agreed prices finding"
REVIEW_REASON = "low_agreement_confidence"

# --- references (PO / quote numbers) --------------------------------------------------------

_PREFIX = re.compile(r"^(purchaseorder|po|quote|qt|q|ref|no|number)+(?=\d)")


def _alnum(s: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def refs_match(a: str | None, b: str | None) -> bool:
    """'PO-1042' = 'po 1042' = '1042'; 'Q-1042' = '1042'. Very short numbers must match exactly."""
    na, nb = _alnum(a), _alnum(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    ca, cb = _PREFIX.sub("", na), _PREFIX.sub("", nb)
    return len(ca) >= 3 and ca == cb


def ref_in_text(ref: str | None, text: str) -> bool:
    """The agreement's reference, as written, appears on the invoice (at least 4 characters and
    a digit, so it can't be a stray word or amount)."""
    ref = (ref or "").strip()
    if len(_alnum(ref)) < 4 or not re.search(r"\d", ref) or not text:
        return False
    return re.search(rf"(?<![A-Za-z0-9]){re.escape(ref)}(?![A-Za-z0-9])", text, re.I) is not None


# --- building lines -------------------------------------------------------------------------


def parsed_line_values(pl: ParsedLine) -> dict:
    """A read quote / PO line -> AgreementLine values. Quantity rules: a lump sum (total only, or
    unit == total) is quantity 1; unit and total that differ give quantity = total / unit; a
    price with no total is a rate with no quantity limit."""
    qty = pl.quantity if pl.quantity else None
    unit, total = pl.unit_price_cents, pl.total_cents
    if qty is None and total is not None:
        if unit and unit > 0 and total != unit:
            inferred = Decimal(total) / Decimal(unit)
            if inferred == inferred.quantize(Decimal("0.001")):
                qty = inferred.quantize(Decimal("0.001"))
        else:
            qty = Decimal(1)
    if unit is None and total is not None:
        unit = round_cents(Decimal(total) / (qty or 1))
    unit = unit or 0
    if total is None and qty is not None:
        total = qty_times_price(qty, unit)
    ok = True
    if pl.quantity and pl.unit_price_cents is not None and pl.total_cents is not None:
        ok = math_ok(pl.quantity, pl.unit_price_cents, pl.total_cents)
    if pl.confidence_override is not None:
        conf = spreadsheet_line_confidence(pl.confidence_override, ok)
    else:
        fields = {
            k: pl.field_confidence.get(k)
            for k in ("description", "quantity", "unit_price", "total")
        }
        conf = line_confidence(fields, ok)
    return {
        "sku": pl.sku,
        "description": pl.description[:500],
        "quantity": qty,
        "unit_price_cents": unit,
        "total_cents": total,
        "parser_confidence": Decimal(str(conf)),
    }


def make_line(position: int, values: dict) -> AgreementLine:
    return AgreementLine(
        position=position,
        sku=values.get("sku"),
        description=values["description"],
        description_norm=normalize_text(values["description"]),
        fingerprint=fingerprint(values.get("sku"), values["description"]),
        quantity=values.get("quantity"),
        unit_price_cents=values["unit_price_cents"],
        total_cents=values.get("total_cents"),
        parser_confidence=values.get("parser_confidence"),
    )


def lines_total(ag: Agreement) -> int | None:
    """Sum of line totals, or None if any line is a rate without a quantity."""
    if not ag.lines or any(li.total_cents is None for li in ag.lines):
        return None
    return sum(li.total_cents for li in ag.lines)


def build_agreement(db: Session, upload: Upload, parsed: list[ParsedInvoice]) -> Agreement:
    """Turn a read quote / PO / contract into a draft agreement (or re-read an existing one).
    A low-confidence read goes to the admin review queue first."""
    ag = db.scalar(select(Agreement).where(Agreement.upload_id == upload.id))
    if ag is None:
        ag = Agreement(customer_id=upload.customer_id, upload_id=upload.id)
        db.add(ag)
    else:
        ag.lines.clear()
    db.flush()
    head = parsed[0]
    values = [parsed_line_values(pl) for doc in parsed for pl in doc.lines]
    vendor_name = next((p.vendor_name for p in parsed if p.vendor_name), None) or upload.vendor_hint
    ag.vendor_name_raw = vendor_name
    ag.reference = head.po_number or head.invoice_number
    ag.currency = head.currency or "USD"
    subtotal = head.subtotal_cents
    if subtotal is None and head.total_cents is not None:
        subtotal = head.total_cents - (head.tax_cents or 0)
    for pos, v in enumerate(values):
        ag.lines.append(make_line(pos, v))
    db.flush()
    ag.total_cents = (subtotal if len(parsed) == 1 else None) or lines_total(ag)
    conf = invoice_confidence(
        [float(v["parser_confidence"]) for v in values],
        missing_total=head.total_cents is None,
        missing_date=False,
        missing_vendor=not vendor_name,
    )
    ag.parser_confidence = Decimal(str(conf))
    if values and conf >= INVOICE_CONFIDENCE_MIN:
        ag.status = "draft"
    else:
        ag.status = "needs_review"
        db.add(
            ReviewItem(
                customer_id=ag.customer_id,
                agreement_id=ag.id,
                upload_id=upload.id,
                reason=REVIEW_REASON,
                status="open",
            )
        )
    db.flush()
    return ag


# --- views and history ----------------------------------------------------------------------


def agreement_view(ag: Agreement) -> AgreementV:
    return AgreementV(
        id=ag.id,
        billing_interval=ag.billing_interval or "one_time",
        total_cents=ag.total_cents,
        reference=ag.reference,
        currency=ag.currency,
        lines=[
            AgreementLineV(
                id=li.id,
                fingerprint=li.fingerprint,
                description=li.description,
                description_norm=li.description_norm,
                quantity=Decimal(li.quantity) if li.quantity is not None else None,
                unit_price_cents=li.unit_price_cents,
            )
            for li in ag.lines
        ],
    )


def _billed_invoices(db: Session, ag: Agreement, before: Invoice | None) -> list[Invoice]:
    q = (
        select(Invoice)
        .options(selectinload(Invoice.lines))
        .where(Invoice.agreement_id == ag.id, Invoice.status == "published")
    )
    if before is not None:
        q = q.where(Invoice.id != before.id)
    rows = list(db.scalars(q))
    if before is not None:
        cutoff = invoice_date_of(before)
        rows = [r for r in rows if invoice_date_of(r) <= cutoff]
    return rows


def history(db: Session, ag: Agreement, before: Invoice | None = None) -> AgreementHistory:
    """What the agreement's published invoices billed and what was already reported. With
    `before`, only invoices dated on or before it (and not it)."""
    agv = agreement_view(ag)
    hist = AgreementHistory()
    invoices = _billed_invoices(db, ag, before)
    for inv in invoices:
        iv = invoice_view(inv)
        hist.billed_cents += billed_total(iv)
        for line in billable_lines(iv):
            if line.total_cents <= 0:
                continue
            al, _ = match_line(agv.lines, line.fingerprint, line.description_norm)
            if al is not None and al.quantity is not None:
                hist.billed_qty[al.id] = hist.billed_qty.get(al.id, Decimal(0)) + line.quantity
    if invoices:
        diffs = db.scalars(
            select(Diff).where(
                Diff.agreement_id == ag.id,
                Diff.invoice_id.in_([i.id for i in invoices]),
                Diff.status != "rejected",
            )
        )
        for d in diffs:
            amount = d.one_time_impact_cents or 0
            if d.flag in LINE_FLAGS:
                hist.explained_cents += amount
            elif d.flag == "over_agreed_total":
                hist.over_total_reported_cents += amount
    return hist


def agreement_context(
    db: Session, ag: Agreement, invoice: Invoice
) -> tuple[AgreementV, AgreementHistory]:
    return agreement_view(ag), history(db, ag, invoice)


def fully_billed(ag: Agreement, hist: AgreementHistory) -> bool:
    """One-time agreements only: the agreed total is reached, or every line has a quantity and
    all of it has been billed. Recurring agreements are never fully billed."""
    if (ag.billing_interval or "one_time") != "one_time":
        return False
    if ag.total_cents is not None and ag.total_cents > 0 and hist.billed_cents >= ag.total_cents:
        return True
    lines = agreement_view(ag).lines
    return bool(lines) and all(
        al.quantity is not None and hist.billed_qty.get(al.id, Decimal(0)) >= al.quantity
        for al in lines
    )


def open_on(ag: Agreement, on: date, hist: AgreementHistory) -> bool:
    return (
        ag.status == "confirmed"
        and ag.closed_at is None
        and (ag.valid_from is None or ag.valid_from <= on)
        and (ag.valid_until is None or on <= ag.valid_until)
        and not fully_billed(ag, hist)
    )


def state(
    ag: Agreement, hist: AgreementHistory, today: date | None = None
) -> tuple[str, str | None]:
    """(state, closed_reason). state is the stored status until confirmed, then open or closed;
    closed_reason is by_you, ended or fully_billed."""
    today = today or date.today()
    if ag.status != "confirmed":
        return ag.status, None
    if ag.closed_at is not None:
        return "closed", "by_you"
    if ag.valid_until is not None and ag.valid_until < today:
        return "closed", "ended"
    if fully_billed(ag, hist):
        return "closed", "fully_billed"
    return "open", None


# --- matching -------------------------------------------------------------------------------


def match_agreement(db: Session, invoice: Invoice) -> Agreement | None:
    if invoice.vendor_id is None:
        return None
    candidates = list(
        db.scalars(
            select(Agreement)
            .options(selectinload(Agreement.lines))
            .where(
                Agreement.customer_id == invoice.customer_id,
                Agreement.vendor_id == invoice.vendor_id,
                Agreement.status == "confirmed",
                Agreement.closed_at.is_(None),
            )
        )
    )
    if not candidates:
        return None
    text = str((invoice.raw_json or {}).get("text") or "")
    by_ref = [
        a
        for a in candidates
        if a.reference
        and (refs_match(a.reference, invoice.po_number) or ref_in_text(a.reference, text))
    ]
    if len(by_ref) == 1:
        return by_ref[0]
    if by_ref or invoice.po_number:
        return None  # ambiguous, or the invoice names an order we don't have
    on = invoice_date_of(invoice)
    open_now = [a for a in candidates if open_on(a, on, history(db, a, invoice))]
    return open_now[0] if len(open_now) == 1 else None


def _supersede(db: Session, invoice: Invoice, found: list[Finding]) -> None:
    """Dismiss month-over-month findings on this invoice that an agreed-prices finding now
    covers (only ones not emailed yet), so the same dollars are not counted twice."""
    by_fp = {(REPLACES[f.flag], f.fingerprint) for f in found if f.flag in REPLACES}
    by_desc = {
        (REPLACES[f.flag], (f.new_value or {}).get("description"))
        for f in found
        if f.flag in REPLACES
    }
    rows = db.scalars(
        select(Diff).where(
            Diff.invoice_id == invoice.id,
            Diff.flag.in_(tuple(REPLACES.values())),
            Diff.status.in_(("published", "needs_review")),
            Diff.digest_id.is_(None),
        )
    )
    for d in rows:
        desc = (d.new_value or {}).get("description")
        if (d.flag, d.fingerprint) in by_fp or (d.flag, desc) in by_desc:
            d.status, d.dismissed_reason = "dismissed", SUPERSEDED
            for item in db.scalars(
                select(ReviewItem).where(ReviewItem.diff_id == d.id, ReviewItem.status == "open")
            ):
                item.status, item.resolved_at = "resolved", utcnow()
                item.resolution = {"action": "superseded"}


def apply_to_existing(db: Session, ag: Agreement) -> int:
    """When an agreement is first confirmed, check the vendor's invoices that already arrived
    (oldest first) and belong to it. Returns how many invoices were linked."""
    invoices = sorted(
        db.scalars(
            select(Invoice)
            .options(selectinload(Invoice.lines))
            .where(
                Invoice.customer_id == ag.customer_id,
                Invoice.vendor_id == ag.vendor_id,
                Invoice.status == "published",
                Invoice.agreement_id.is_(None),
            )
        ),
        key=lambda i: (invoice_date_of(i), i.created_at),
    )
    linked = 0
    for inv in invoices:
        match = match_agreement(db, inv)
        if match is None or match.id != ag.id:
            continue
        inv.agreement_id = ag.id
        agv, hist = agreement_context(db, ag, inv)
        found = check_agreement(invoice_view(inv), agv, hist)
        _supersede(db, inv, found)
        save_findings(db, inv, found)
        db.flush()
        linked += 1
    return linked
