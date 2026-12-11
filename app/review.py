"""Review-queue resolution (admin). Approving or editing re-runs the diff for that invoice."""

from decimal import Decimal, InvalidOperation

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.agreements import STORED_TO_BILLING, agreement_context
from app.diff import rules
from app.diff.agreements import AGREEMENT_FLAGS, check_agreement
from app.diff.engine import (
    invoice_view,
    load_baselines,
    load_expectations,
    prior_invoices,
    process_invoice,
)
from app.diff.impact import MAX_CUSTOM_MONTHS, STORED_INTERVALS, monthly_equivalent
from app.diff.normalize import fingerprint, normalize_text
from app.diff.types import BaselineV
from app.diff.vendors import resolve_vendor
from app.models import Agreement, Customer, Diff, Invoice, ParseJob, ReviewItem
from app.models.base import utcnow
from app.parsing.normalize_output import parse_date

INTERVALS = set(STORED_INTERVALS)


def _close(item: ReviewItem, admin: Customer, action: str, extra: dict | None = None) -> None:
    item.status = "resolved"
    item.resolved_by = admin.id
    item.resolved_at = utcnow()
    item.resolution = {**(item.resolution or {}), "action": action, **(extra or {})}


def _dec(v, field: str) -> Decimal:
    try:
        return Decimal(str(v))
    except (InvalidOperation, ValueError) as exc:
        raise HTTPException(422, f"{field} must be a number") from exc


def _int(v, field: str) -> int:
    try:
        return int(v)
    except (TypeError, ValueError) as exc:
        raise HTTPException(422, f"{field} must be an integer number of cents") from exc


def apply_line_corrections(db: Session, invoice: Invoice, corrected_lines: list[dict]) -> None:
    by_id = {str(li.id): li for li in invoice.lines}
    for c in corrected_lines:
        li = by_id.get(str(c.get("id")))
        if li is None:
            raise HTTPException(422, f"Line {c.get('id')} is not on this invoice")
        if "description" in c and c["description"]:
            li.description = str(c["description"])[:500]
        if "quantity" in c:
            li.quantity = _dec(c["quantity"], "quantity")
        if "unit_price_cents" in c:
            li.unit_price_cents = _int(c["unit_price_cents"], "unit_price_cents")
        if "total_cents" in c:
            li.total_cents = _int(c["total_cents"], "total_cents")
        if "billing_interval" in c:
            if c["billing_interval"] not in INTERVALS:
                raise HTTPException(
                    422, "billing_interval must be one of: " + ", ".join(STORED_INTERVALS)
                )
            li.billing_interval = c["billing_interval"]
            months = c.get("interval_months")
            if li.billing_interval == "custom":
                months = _int(months, "interval_months")
                if not 1 <= months <= MAX_CUSTOM_MONTHS:
                    raise HTTPException(422, f"interval_months must be 1-{MAX_CUSTOM_MONTHS}")
                li.interval_months = months
            else:
                li.interval_months = None
        li.description_norm = normalize_text(li.description)
        li.fingerprint = fingerprint(li.sku, li.description)
        li.monthly_equivalent_cents = monthly_equivalent(
            li.total_cents, li.billing_interval, li.interval_months
        )
        li.math_ok = True
        li.parser_confidence = Decimal("1.000")  # checked by a human
    db.flush()


def apply_invoice_corrections(db: Session, invoice: Invoice, corrected: dict) -> None:
    if corrected.get("vendor_name"):
        vendor = resolve_vendor(db, invoice.customer_id, str(corrected["vendor_name"]))
        invoice.vendor_id = vendor.id if vendor else None
        for li in invoice.lines:
            li.vendor_id = invoice.vendor_id
    if "invoice_date" in corrected:
        invoice.invoice_date = parse_date(corrected["invoice_date"])
    if "invoice_number" in corrected:
        invoice.invoice_number = str(corrected["invoice_number"]).strip() or None
    if "total_cents" in corrected:
        invoice.total_cents = _int(corrected["total_cents"], "total_cents")
    apply_line_corrections(db, invoice, corrected.get("lines") or [])


def apply_agreement_corrections(agreement: Agreement, corrected: dict) -> None:
    """Admin fixes to a misread quote / PO before the customer sees it."""
    if corrected.get("vendor_name"):
        agreement.vendor_name_raw = str(corrected["vendor_name"]).strip()[:200]
    if "reference" in corrected:
        agreement.reference = str(corrected["reference"] or "").strip()[:100] or None
    if "total_cents" in corrected:
        agreement.total_cents = (
            None
            if corrected["total_cents"] in (None, "")
            else _int(corrected["total_cents"], "total_cents")
        )
    by_id = {str(li.id): li for li in agreement.lines}
    for c in corrected.get("lines") or []:
        li = by_id.get(str(c.get("id")))
        if li is None:
            raise HTTPException(422, f"Line {c.get('id')} is not on this agreement")
        if c.get("description"):
            li.description = str(c["description"])[:500]
        if "quantity" in c:
            li.quantity = None if c["quantity"] in (None, "") else _dec(c["quantity"], "quantity")
        if "unit_price_cents" in c:
            li.unit_price_cents = _int(c["unit_price_cents"], "unit_price_cents")
        if "total_cents" in c:
            li.total_cents = (
                None if c["total_cents"] in (None, "") else _int(c["total_cents"], "total_cents")
            )
        li.description_norm = normalize_text(li.description)
        li.fingerprint = fingerprint(li.sku, li.description)
        li.parser_confidence = Decimal("1.000")


def _snapshot(old_value: dict | None) -> BaselineV | None:
    ov = old_value or {}
    if "unit_price_cents" not in ov or "fingerprint" not in ov:
        return None
    return BaselineV(
        id=None,
        fingerprint=ov["fingerprint"],
        description_norm=ov.get("description_norm", ""),
        display_description=ov.get("description", ""),
        quantity=Decimal(str(ov.get("quantity", "1"))),
        unit_price_cents=int(ov["unit_price_cents"]),
        monthly_equivalent_cents=int(ov.get("monthly_equivalent_cents", 0)),
        billing_interval=ov.get("billing_interval", "month"),
        interval_months=ov.get("interval_months"),
    )


def rerun_finding(db: Session, diff: Diff, invoice: Invoice) -> None:
    """Re-evaluate one finding after its line was corrected, against the baseline as it was when
    the finding was made (stored in old_value). Publishes it, or rejects it if the correction
    makes the issue disappear."""
    base = _snapshot(diff.old_value)
    iv = invoice_view(invoice, confidence_override=1.0)
    line = next(
        (ln for ln in iv.lines if ln.fingerprint == diff.fingerprint),
        None,
    ) or next(
        (ln for ln in iv.lines if base and ln.description_norm == base.description_norm), None
    )
    found: list[rules.Finding] = []
    if diff.flag in AGREEMENT_FLAGS:
        agreement = db.get(Agreement, diff.agreement_id) if diff.agreement_id else None
        if agreement is not None:
            agv, hist = agreement_context(db, agreement, invoice)
            found = [
                f
                for f in check_agreement(iv, agv, hist)
                if f.flag == diff.flag and f.fingerprint == diff.fingerprint
            ]
    elif line is not None:
        exps = load_expectations(db, invoice.customer_id, invoice.vendor_id)
        if diff.flag == "price_increase" and base:
            found = rules.price_increase(base, line, iv, 1.0)
        elif diff.flag == "seat_jump" and base:
            found = rules.seat_jump(base, line, iv, 1.0, exps)
        elif diff.flag == "ghost_charge":
            found = rules.ghost_charge(line, iv, exps, base, 1.0)
        elif diff.flag == "new_item":
            found = [rules.new_item(line, iv)]
        elif diff.flag == "renewal_upcoming":
            found = rules.renewal(line, iv, base)
    if diff.flag == "duplicate_charge":
        found = rules.find_duplicates(iv, prior_invoices(db, invoice))
    match = next((f for f in found if f.flag == diff.flag), None)
    if match is None:
        diff.status = "rejected"
        return
    diff.description = match.description
    diff.new_value = match.new_value
    diff.monthly_impact_cents = match.monthly_impact_cents
    diff.annual_impact_cents = match.annual_impact_cents
    diff.one_time_impact_cents = match.one_time_impact_cents
    diff.severity = match.severity
    diff.confidence = Decimal("1.000")
    diff.status = "published"
    # Keep the baseline in step with the corrected line if this invoice set it.
    for b in load_baselines(db, invoice.customer_id, invoice.vendor_id):
        if b.last_invoice_id == invoice.id and b.fingerprint == diff.fingerprint:
            li = next(li for li in invoice.lines if li.fingerprint == line.fingerprint)
            b.quantity, b.unit_price_cents = li.quantity, li.unit_price_cents
            b.monthly_equivalent_cents = li.monthly_equivalent_cents


def resolve(db: Session, item: ReviewItem, admin: Customer, action: str, corrected: dict | None):
    if item.status != "open":
        raise HTTPException(409, "Already resolved")
    corrected = corrected or {}

    # Finding-level item.
    if item.diff_id:
        diff = db.get(Diff, item.diff_id)
        invoice = db.get(Invoice, diff.invoice_id)
        if action == "reject":
            diff.status = "rejected"
        elif action == "approve":
            diff.status = "published"
        else:  # edit
            if corrected.get("lines"):
                apply_line_corrections(db, invoice, corrected["lines"])
            if "monthly_impact_cents" in corrected:
                m = _int(corrected["monthly_impact_cents"], "monthly_impact_cents")
                if diff.one_time_impact_cents is not None:  # one-time finding: edit the amount
                    diff.one_time_impact_cents = m
                else:
                    diff.monthly_impact_cents, diff.annual_impact_cents = m, m * 12
                diff.confidence, diff.status = Decimal("1.000"), "published"
            else:
                rerun_finding(db, diff, invoice)
        _close(item, admin, action)
        db.flush()
        return {"diff_status": diff.status}

    # Invoice-level item (held invoice).
    if item.invoice_id:
        invoice = db.get(Invoice, item.invoice_id)
        if action == "reject":
            invoice.status = "rejected"
        else:
            if action == "edit":
                apply_invoice_corrections(db, invoice, corrected)
            if invoice.vendor_id is None:
                raise HTTPException(422, "Set corrected.vendor_name to resolve the vendor first")
            invoice.status = "parsed"
            db.flush()
            # Close every open invoice-level item first so process_invoice doesn't reopen them.
            for other in db.scalars(
                select(ReviewItem).where(
                    ReviewItem.invoice_id == invoice.id,
                    ReviewItem.diff_id.is_(None),
                    ReviewItem.status == "open",
                )
            ):
                _close(other, admin, action)
            process_invoice(db, invoice, approved=True)
        _close(item, admin, action)
        db.flush()
        return {"invoice_status": invoice.status}

    # Agreement read with low confidence: once checked it goes to the customer to confirm.
    if item.agreement_id:
        agreement = db.get(Agreement, item.agreement_id)
        if action == "reject":
            agreement.status = "rejected"
        else:
            if action == "edit":
                apply_agreement_corrections(agreement, corrected)
            agreement.status = "draft"
        _close(item, admin, action)
        db.flush()
        return {"agreement_status": agreement.status}

    # Upload-level item (parse failed / email body).
    if item.reason == "parse_failed" and action == "approve" and item.upload_id:
        job = db.scalar(select(ParseJob).where(ParseJob.upload_id == item.upload_id))
        if job is not None:
            job.status, job.attempts, job.external_job_id = "queued", 0, None
            job.last_error = None
            _close(item, admin, action, {"requeued": True})
            return {"requeued": True}
    if action == "edit":
        raise HTTPException(422, "Nothing to edit on this item; approve or reject it")
    _close(item, admin, action)
    return {}


def item_out(db: Session, item: ReviewItem) -> dict:
    out = {
        "id": str(item.id),
        "reason": item.reason,
        "status": item.status,
        "created_at": item.created_at.isoformat() if item.created_at else None,
        "resolution": item.resolution,
        "invoice": None,
        "diff": None,
        "agreement": None,
        "upload_id": str(item.upload_id) if item.upload_id else None,
    }
    if item.agreement_id:
        ag = db.get(Agreement, item.agreement_id)
        out["agreement"] = {
            "id": str(ag.id),
            "vendor_name": ag.vendor_name_raw,
            "reference": ag.reference,
            "billing": STORED_TO_BILLING.get(ag.billing_interval or ""),
            "total_cents": ag.total_cents,
            "currency": ag.currency,
            "confidence": float(ag.parser_confidence or 0),
            "status": ag.status,
            "lines": [
                {
                    "id": str(li.id),
                    "description": li.description,
                    "quantity": str(li.quantity) if li.quantity is not None else None,
                    "unit_price_cents": li.unit_price_cents,
                    "total_cents": li.total_cents,
                    "confidence": float(li.parser_confidence or 0),
                }
                for li in ag.lines
            ],
        }
    customer = db.get(Customer, item.customer_id)
    out["customer"] = {"id": str(customer.id), "email": customer.email, "kind": customer.kind}
    inv_id = item.invoice_id
    if item.diff_id:
        d = db.get(Diff, item.diff_id)
        inv_id = inv_id or d.invoice_id
        out["diff"] = {
            "id": str(d.id),
            "flag": d.flag,
            "description": d.description,
            "monthly_impact_cents": d.monthly_impact_cents,
            "one_time_impact_cents": d.one_time_impact_cents,
            "confidence": float(d.confidence),
            "old_value": d.old_value,
            "new_value": d.new_value,
            "status": d.status,
        }
    if inv_id:
        inv = db.get(Invoice, inv_id)
        out["upload_id"] = out["upload_id"] or str(inv.upload_id)
        out["invoice"] = {
            "id": str(inv.id),
            "vendor_name": inv.vendor_name_raw,
            "vendor_id": str(inv.vendor_id) if inv.vendor_id else None,
            "invoice_number": inv.invoice_number,
            "invoice_date": inv.invoice_date.isoformat() if inv.invoice_date else None,
            "total_cents": inv.total_cents,
            "currency": inv.currency,
            "confidence": float(inv.parser_confidence or 0),
            "status": inv.status,
            "lines": [
                {
                    "id": str(li.id),
                    "description": li.description,
                    "quantity": str(li.quantity),
                    "unit_price_cents": li.unit_price_cents,
                    "total_cents": li.total_cents,
                    "billing_interval": li.billing_interval,
                    "interval_months": li.interval_months,
                    "confidence": float(li.parser_confidence or 0),
                    "math_ok": li.math_ok,
                }
                for li in inv.lines
            ],
        }
    return out
