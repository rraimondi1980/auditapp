"""The diff engine: compare a new invoice with the vendor's baselines and record findings.

Always run_diff BEFORE apply_baselines, both inside one transaction (process_invoice does this;
the caller commits).
"""

from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.models import Baseline, Diff, Expectation, Invoice, LineItem, ReviewItem

from . import rules
from .agreements import (
    LINE_FLAGS as AGREEMENT_LINE_FLAGS,
)
from .agreements import (
    REPLACES,
    AgreementHistory,
    AgreementV,
    check_agreement,
)
from .confidence import finding_publishes
from .config import INVOICE_CONFIDENCE_MIN
from .match import match_line
from .rules import Finding
from .types import BaselineV, ExpectationV, InvoiceV, LineV

PRIOR_WINDOW_DAYS = 400  # how far back duplicate detection looks


# --- ORM -> views ---------------------------------------------------------------------------


def invoice_date_of(inv: Invoice) -> date:
    """Invoice date, falling back to the day it was received."""
    if inv.invoice_date:
        return inv.invoice_date
    return inv.created_at.date() if inv.created_at else date.today()


def line_view(li: LineItem) -> LineV:
    return LineV(
        fingerprint=li.fingerprint,
        description=li.description,
        description_norm=li.description_norm,
        quantity=Decimal(li.quantity),
        unit_price_cents=li.unit_price_cents,
        total_cents=li.total_cents,
        monthly_equivalent_cents=li.monthly_equivalent_cents,
        billing_interval=li.billing_interval,
        interval_months=li.interval_months,
        confidence=float(li.parser_confidence) if li.parser_confidence is not None else 0.5,
        period_start=li.period_start,
        period_end=li.period_end,
        position=li.position,
        math_ok=li.math_ok,
    )


def invoice_view(inv: Invoice, confidence_override: float | None = None) -> InvoiceV:
    conf = float(inv.parser_confidence) if inv.parser_confidence is not None else 0.0
    return InvoiceV(
        id=inv.id,
        invoice_date=invoice_date_of(inv),
        invoice_number=inv.invoice_number,
        confidence=confidence_override if confidence_override is not None else conf,
        period_start=inv.period_start,
        period_end=inv.period_end,
        renewal_date=inv.renewal_date,
        currency=inv.currency,
        lines=[line_view(li) for li in inv.lines],
    )


def baseline_view(b: Baseline) -> BaselineV:
    return BaselineV(
        id=b.id,
        fingerprint=b.fingerprint,
        description_norm=b.description_norm,
        display_description=b.display_description,
        quantity=Decimal(b.quantity),
        unit_price_cents=b.unit_price_cents,
        monthly_equivalent_cents=b.monthly_equivalent_cents,
        billing_interval=b.billing_interval,
        interval_months=b.interval_months,
        renewal_date=b.renewal_date,
    )


def load_baselines(db: Session, customer_id, vendor_id) -> list[Baseline]:
    return list(
        db.scalars(
            select(Baseline)
            .where(Baseline.customer_id == customer_id, Baseline.vendor_id == vendor_id)
            .order_by(Baseline.created_at)
        )
    )


def load_expectations(db: Session, customer_id, vendor_id) -> list[ExpectationV]:
    rows = db.scalars(
        select(Expectation).where(
            Expectation.customer_id == customer_id, Expectation.vendor_id == vendor_id
        )
    )
    return [
        ExpectationV(
            kind=e.kind,
            effective_on=e.effective_on,
            fingerprint=e.fingerprint,
            expected_quantity=Decimal(e.expected_quantity)
            if e.expected_quantity is not None
            else None,
        )
        for e in rows
    ]


def prior_invoices(db: Session, invoice: Invoice) -> list[InvoiceV]:
    since = invoice_date_of(invoice) - timedelta(days=PRIOR_WINDOW_DAYS)
    rows = db.scalars(
        select(Invoice)
        .options(selectinload(Invoice.lines))
        .where(
            Invoice.customer_id == invoice.customer_id,
            Invoice.vendor_id == invoice.vendor_id,
            Invoice.id != invoice.id,
            # Only already-processed invoices, so a duplicate pair is flagged once (on the
            # later one) even when invoices are processed in a batch.
            Invoice.status == "published",
        )
    ).all()
    return [invoice_view(r) for r in rows if invoice_date_of(r) >= since]


def _latest_seen(baselines: list[Baseline]) -> date | None:
    return max((b.last_seen_on for b in baselines), default=None)


def is_current(invoice: Invoice, baselines: list[Baseline]) -> bool:
    """Price/seat/new-item rules and baseline updates only run on an invoice that is not older
    than the vendor's latest baseline (same date counts, so a re-sent copy is still checked)."""
    latest = _latest_seen(baselines)
    return latest is None or invoice_date_of(invoice) >= latest


# --- the diff -------------------------------------------------------------------------------


def dedupe(findings: list[Finding]) -> list[Finding]:
    """One finding per (flag, fingerprint), and no double counting of the same dollars:

    - ghost_charge because billed quantity > expected_quantity drops seat_jump for that
      fingerprint (the ghost already counts the extra seats).
    - ghost_charge because the item was cancelled drops seat_jump, price_increase and new_item
      for that fingerprint (the ghost already counts the whole line), and the agreed-prices line
      findings too.
    - ghost_charge because of expected_quantity also drops more_than_ordered.
    (Agreed-prices findings replacing price_increase / seat_jump / new_item on the same line is
    handled in diff_invoice, which knows which line each baseline finding came from.)
    """
    seen: set[tuple[str, str]] = set()
    unique: list[Finding] = []
    for f in findings:
        key = (f.flag, f.fingerprint)
        if key in seen:
            continue
        seen.add(key)
        unique.append(f)

    qty_ghosts = {
        f.fingerprint
        for f in unique
        if f.flag == "ghost_charge" and f.new_value.get("reason") == "expected_quantity"
    }
    cancel_ghosts = {
        f.fingerprint
        for f in unique
        if f.flag == "ghost_charge" and f.new_value.get("reason") == "cancelled"
    }
    out = []
    for f in unique:
        if f.flag in ("seat_jump", "more_than_ordered") and f.fingerprint in qty_ghosts:
            continue
        if (
            f.flag in ("seat_jump", "price_increase", "new_item", *AGREEMENT_LINE_FLAGS)
            and f.fingerprint in cancel_ghosts
        ):
            continue
        out.append(f)
    return out


def diff_invoice(
    inv: InvoiceV,
    baselines: list[BaselineV],
    expectations: list[ExpectationV],
    priors: list[InvoiceV],
    *,
    current: bool = True,
    today: date | None = None,
    agreement: AgreementV | None = None,
    history: AgreementHistory | None = None,
) -> list[Finding]:
    """Pure core of run_diff (no DB). First invoice for a vendor (no baselines): only in-invoice
    duplicates, renewals and (when the invoice belongs to an agreement) agreed-prices findings,
    which don't need any history."""
    findings: list[Finding] = []
    agreed = check_agreement(inv, agreement, history) if agreement is not None else []
    # An agreed-prices finding on a line replaces the month-over-month rule for the same dollars.
    replaced = {(REPLACES[f.flag], f.fingerprint) for f in agreed if f.flag in REPLACES}
    findings += rules.find_duplicates(inv, priors if baselines else [])
    for line in inv.lines:
        base, match_conf = match_line(baselines, line.fingerprint, line.description_norm)
        if baselines and current:
            if base is None:
                if ("new_item", line.fingerprint) not in replaced:
                    findings.append(rules.new_item(line, inv))
            else:
                if ("price_increase", line.fingerprint) not in replaced:
                    findings += rules.price_increase(base, line, inv, match_conf)
                if ("seat_jump", line.fingerprint) not in replaced:
                    findings += rules.seat_jump(base, line, inv, match_conf, expectations)
            findings += rules.ghost_charge(line, inv, expectations, base, match_conf or 1.0)
        findings += rules.renewal(line, inv, base, today)
    findings += agreed
    return dedupe(findings)


def run_diff(
    db: Session,
    invoice: Invoice,
    *,
    today: date | None = None,
    confidence_override: float | None = None,
    agreement_ctx: tuple[AgreementV, AgreementHistory] | None = None,
) -> list[Finding]:
    baselines = load_baselines(db, invoice.customer_id, invoice.vendor_id)
    findings = diff_invoice(
        invoice_view(invoice, confidence_override),
        [baseline_view(b) for b in baselines],
        load_expectations(db, invoice.customer_id, invoice.vendor_id),
        prior_invoices(db, invoice),
        current=is_current(invoice, baselines),
        today=today,
        agreement=agreement_ctx[0] if agreement_ctx else None,
        history=agreement_ctx[1] if agreement_ctx else None,
    )
    # Renewal: skip if a finding for the same item and renewal date already exists.
    renewals = [f for f in findings if f.flag == "renewal_upcoming"]
    if renewals:
        existing = {
            (d.fingerprint, (d.new_value or {}).get("renewal_date"))
            for d in db.scalars(
                select(Diff).where(
                    Diff.customer_id == invoice.customer_id,
                    Diff.vendor_id == invoice.vendor_id,
                    Diff.flag == "renewal_upcoming",
                    Diff.invoice_id != invoice.id,
                )
            )
        }
        findings = [
            f
            for f in findings
            if f.flag != "renewal_upcoming"
            or (f.fingerprint, f.new_value.get("renewal_date")) not in existing
        ]
    return findings


def apply_baselines(db: Session, invoice: Invoice) -> None:
    """Upsert baselines from this invoice's lines. Mark baselines not on this invoice 'absent'
    only if the vendor bills monthly and this invoice covers a full period."""
    baselines = load_baselines(db, invoice.customer_id, invoice.vendor_id)
    if not is_current(invoice, baselines):
        return
    inv_date = invoice_date_of(invoice)
    views = {b.id: baseline_view(b) for b in baselines}
    by_id = {b.id: b for b in baselines}
    seen: set = set()
    recurring = [li for li in invoice.lines if li.billing_interval != "one_time"]
    for li in recurring:
        bv, _ = match_line(list(views.values()), li.fingerprint, li.description_norm)
        if bv is not None and bv.id in seen:
            continue  # a duplicate line on the same invoice: keep the first
        renewal = rules.line_renewal_date(line_view(li), invoice_view(invoice))
        if bv is not None:
            b = by_id[bv.id]
            b.description_norm = (
                li.description_norm if b.fingerprint == li.fingerprint else (b.description_norm)
            )
            b.display_description = li.description
            b.quantity = li.quantity
            b.unit_price_cents = li.unit_price_cents
            b.monthly_equivalent_cents = li.monthly_equivalent_cents
            b.billing_interval = li.billing_interval
            b.interval_months = li.interval_months
            b.renewal_date = renewal or b.renewal_date
            b.last_invoice_id = invoice.id
            b.last_seen_on = max(b.last_seen_on, inv_date)
            b.status = "active"
            seen.add(b.id)
        else:
            b = Baseline(
                customer_id=invoice.customer_id,
                vendor_id=invoice.vendor_id,
                fingerprint=li.fingerprint,
                description_norm=li.description_norm,
                display_description=li.description,
                quantity=li.quantity,
                unit_price_cents=li.unit_price_cents,
                monthly_equivalent_cents=li.monthly_equivalent_cents,
                billing_interval=li.billing_interval,
                interval_months=li.interval_months,
                renewal_date=renewal,
                first_seen_invoice_id=invoice.id,
                last_invoice_id=invoice.id,
                first_seen_on=inv_date,
                last_seen_on=inv_date,
                status="active",
            )
            db.add(b)
            db.flush()
            by_id[b.id] = b
            views[b.id] = baseline_view(b)
            seen.add(b.id)

    monthly_vendor = bool(recurring) and all(li.billing_interval == "month" for li in recurring)
    full_period = (
        invoice.period_start is not None
        and invoice.period_end is not None
        and (invoice.period_end - invoice.period_start).days >= 27
    )
    if monthly_vendor and full_period:
        for b in baselines:
            if b.id not in seen and b.status == "active":
                b.status = "absent"
    db.flush()


# --- persistence + publish gate -------------------------------------------------------------


def _open_review(db: Session, invoice: Invoice, reason: str, diff_id=None) -> None:
    q = select(ReviewItem).where(
        ReviewItem.invoice_id == invoice.id,
        ReviewItem.reason == reason,
        ReviewItem.status == "open",
    )
    q = q.where(ReviewItem.diff_id == diff_id) if diff_id else q.where(ReviewItem.diff_id.is_(None))
    if db.scalar(q) is None:
        db.add(
            ReviewItem(
                customer_id=invoice.customer_id,
                invoice_id=invoice.id,
                diff_id=diff_id,
                reason=reason,
                status="open",
            )
        )


def save_findings(db: Session, invoice: Invoice, findings: list[Finding]) -> list[Diff]:
    """Upsert findings (unique per invoice, flag, fingerprint). Confidence >= CONFIDENCE_PUBLISH
    publishes; below that the finding waits in the review queue."""
    saved = []
    for f in findings:
        d = db.scalar(
            select(Diff).where(
                Diff.invoice_id == invoice.id,
                Diff.flag == f.flag,
                Diff.fingerprint == f.fingerprint,
            )
        )
        if d is not None and (d.status in ("dismissed", "rejected") or d.digest_id is not None):
            continue  # a human already decided, or it was already emailed
        status = "published" if finding_publishes(f.confidence) else "needs_review"
        values = dict(
            customer_id=invoice.customer_id,
            vendor_id=invoice.vendor_id,
            invoice_id=invoice.id,
            baseline_id=f.baseline_id,
            fingerprint=f.fingerprint,
            flag=f.flag,
            severity=f.severity,
            description=f.description,
            old_value=f.old_value,
            new_value=f.new_value,
            monthly_impact_cents=f.monthly_impact_cents,
            annual_impact_cents=f.annual_impact_cents,
            one_time_impact_cents=f.one_time_impact_cents,
            agreement_id=f.agreement_id,
            confidence=Decimal(str(f.confidence)),
            status=status,
        )
        if d is None:
            d = Diff(**values)
            db.add(d)
        else:
            for k, v in values.items():
                setattr(d, k, v)
        db.flush()
        if status == "needs_review":
            _open_review(db, invoice, f.review_reason, d.id)
        saved.append(d)
    return saved


def process_invoice(
    db: Session, invoice: Invoice, *, today: date | None = None, approved: bool = False
) -> list[Diff]:
    """Publish gate + diff + baselines for one invoice. The caller commits.

    approved=True means a human has checked the invoice read (admin review): the invoice-level
    hold is skipped and the invoice counts as fully confident when scoring findings.
    """
    if invoice.vendor_id is None:
        invoice.status = "needs_review"
        _open_review(db, invoice, "vendor_unresolved")
        db.flush()
        return []
    conf = float(invoice.parser_confidence or 0)
    if not approved and conf < INVOICE_CONFIDENCE_MIN:
        invoice.status = "needs_review"
        _open_review(db, invoice, "low_invoice_confidence")
        db.flush()
        return []

    from app.agreements import agreement_context, match_agreement  # (circular at import time)

    agreement = match_agreement(db, invoice)
    invoice.agreement_id = agreement.id if agreement is not None else None
    findings = run_diff(
        db,
        invoice,
        today=today,
        confidence_override=1.0 if approved else None,
        agreement_ctx=agreement_context(db, agreement, invoice) if agreement else None,
    )
    diffs = save_findings(db, invoice, findings)
    apply_baselines(db, invoice)
    invoice.status = "published"
    db.flush()
    return diffs
