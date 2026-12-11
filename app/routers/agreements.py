"""Agreed prices: quotes, purchase orders and contracts that invoices are checked against."""

import logging
import uuid

from fastapi import APIRouter, Depends, File, Form, HTTPException, Response, UploadFile
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.agreements import (
    BILLING_CHOICES,
    STORED_TO_BILLING,
    apply_to_existing,
    history,
    lines_total,
    make_line,
    state,
)
from app.db import get_db
from app.diff.impact import qty_times_price
from app.diff.vendors import resolve_vendor
from app.models import Agreement, Customer, Diff, Invoice, Upload, Vendor
from app.models.base import utcnow
from app.parsing.base import detect_content_type
from app.pipeline import store_upload
from app.routers.invoices import read_limited
from app.schemas.out import _qty
from app.schemas.requests import AgreementIn
from app.security import paid_customer
from app.storage import delete_key

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/agreements", tags=["agreements"])

MAX_FILES = 10


def _get(db: Session, customer: Customer, agreement_id: uuid.UUID) -> Agreement:
    ag = db.get(Agreement, agreement_id)
    if ag is None or ag.customer_id != customer.id:
        raise HTTPException(404, "Agreement not found")
    return ag


def agreement_out(db: Session, ag: Agreement, with_lines: bool = False) -> dict:
    hist = history(db, ag)
    st, reason = state(ag, hist)
    vendor = db.get(Vendor, ag.vendor_id) if ag.vendor_id else None
    upload = db.get(Upload, ag.upload_id) if ag.upload_id else None
    count, one_time, monthly = db.execute(
        select(
            func.count(),
            func.coalesce(func.sum(Diff.one_time_impact_cents), 0),
            func.coalesce(func.sum(Diff.monthly_impact_cents), 0),
        ).where(Diff.agreement_id == ag.id, Diff.status == "published")
    ).one()
    invoices = list(
        db.scalars(
            select(Invoice)
            .where(Invoice.agreement_id == ag.id)
            .order_by(Invoice.invoice_date.desc().nulls_last())
        )
    )
    out = {
        "id": str(ag.id),
        "vendor": vendor.display_name if vendor else ag.vendor_name_raw,
        "vendor_name": ag.vendor_name_raw,
        "vendor_id": str(ag.vendor_id) if ag.vendor_id else None,
        "reference": ag.reference,
        "billing": STORED_TO_BILLING.get(ag.billing_interval or ""),
        "valid_from": ag.valid_from.isoformat() if ag.valid_from else None,
        "valid_until": ag.valid_until.isoformat() if ag.valid_until else None,
        "currency": ag.currency,
        "total_cents": ag.total_cents,
        "status": ag.status,
        "state": st,
        "closed_reason": reason,
        "confidence": float(ag.parser_confidence) if ag.parser_confidence is not None else None,
        "filename": upload.filename if upload else None,
        "billed_cents": hist.billed_cents,
        "invoice_count": len(invoices),
        "finding_count": count,
        "findings_one_time_cents": one_time,
        "findings_monthly_cents": monthly,
        "confirmed_at": ag.confirmed_at.isoformat() if ag.confirmed_at else None,
        "created_at": ag.created_at.isoformat() if ag.created_at else None,
    }
    if with_lines:
        out["lines"] = [
            {
                "id": str(li.id),
                "description": li.description,
                "sku": li.sku,
                "quantity": _qty(li.quantity),
                "unit_price_cents": li.unit_price_cents,
                "total_cents": li.total_cents,
                "confidence": float(li.parser_confidence)
                if li.parser_confidence is not None
                else None,
            }
            for li in ag.lines
        ]
        out["invoices"] = [
            {
                "id": str(inv.id),
                "invoice_number": inv.invoice_number,
                "invoice_date": inv.invoice_date.isoformat() if inv.invoice_date else None,
                "total_cents": inv.total_cents,
                "currency": inv.currency,
                "status": inv.status,
            }
            for inv in invoices
        ]
    return out


def _apply(db: Session, customer: Customer, ag: Agreement, body: AgreementIn) -> int:
    """Apply an edit (and confirmation). Returns how many earlier invoices were linked."""
    given = body.model_fields_set
    if "vendor_name" in given:
        ag.vendor_name_raw = (body.vendor_name or "").strip() or None
    if "reference" in given:
        ag.reference = (body.reference or "").strip() or None
    if "billing" in given:
        ag.billing_interval = BILLING_CHOICES[body.billing] if body.billing else None
    if "valid_from" in given:
        ag.valid_from = body.valid_from
    if "valid_until" in given:
        ag.valid_until = body.valid_until
    if body.currency:
        ag.currency = body.currency.upper()
    if body.lines is not None:
        ag.lines.clear()
        db.flush()
        for pos, li in enumerate(body.lines):
            q = li.quantity
            ag.lines.append(
                make_line(
                    pos,
                    {
                        "description": li.description.strip(),
                        "sku": (li.sku or "").strip() or None,
                        "quantity": q,
                        "unit_price_cents": li.unit_price_cents,
                        "total_cents": qty_times_price(q, li.unit_price_cents) if q else None,
                        "parser_confidence": None,
                    },
                )
            )
        db.flush()
    if "total_cents" in given:
        ag.total_cents = body.total_cents
    elif body.lines is not None:
        ag.total_cents = lines_total(ag)
    if ag.valid_from and ag.valid_until and ag.valid_until < ag.valid_from:
        raise HTTPException(422, "The end date is before the start date")

    if not (body.confirm or ag.status == "confirmed"):
        return 0
    if not ag.vendor_name_raw:
        raise HTTPException(422, "Enter the vendor's name")
    if not ag.billing_interval:
        raise HTTPException(422, "Choose whether this agreement is one-time or recurring")
    if not ag.lines:
        raise HTTPException(422, "Add at least one line with the agreed price")
    vendor = resolve_vendor(db, customer.id, ag.vendor_name_raw)
    ag.vendor_id = vendor.id if vendor else None
    first_confirm = ag.confirmed_at is None
    ag.status = "confirmed"
    ag.confirmed_at = ag.confirmed_at or utcnow()
    db.flush()
    # The first time it's confirmed, check invoices from this vendor that already arrived.
    return apply_to_existing(db, ag) if first_confirm else 0


@router.get("")
def list_agreements(customer: Customer = Depends(paid_customer), db: Session = Depends(get_db)):
    rows = db.scalars(
        select(Agreement)
        .where(Agreement.customer_id == customer.id)
        .order_by(Agreement.created_at.desc())
    )
    return [agreement_out(db, ag) for ag in rows]


@router.get("/{agreement_id}")
def get_agreement(
    agreement_id: uuid.UUID,
    customer: Customer = Depends(paid_customer),
    db: Session = Depends(get_db),
):
    return agreement_out(db, _get(db, customer, agreement_id), with_lines=True)


@router.post("/upload", status_code=202)
async def upload_agreements(
    files: list[UploadFile] = File(...),
    vendor_hint: str | None = Form(None),
    customer: Customer = Depends(paid_customer),
    db: Session = Depends(get_db),
):
    """Each file becomes one agreement, read in the background like an invoice."""
    if not files:
        raise HTTPException(400, "No files uploaded")
    if len(files) > MAX_FILES:
        raise HTTPException(400, f"Upload at most {MAX_FILES} files at a time")
    hint = (vendor_hint or "").strip()[:200] or None
    results = []
    for f in files:
        name = f.filename or "upload"
        ctype = detect_content_type(name, f.content_type)
        data = await read_limited(f) if ctype else None
        if ctype is None or not data:
            detail = (
                "Accepted types: PDF, PNG, JPG, CSV, XLSX"
                if ctype is None
                else "File is empty or larger than 10 MB"
            )
            results.append({"id": None, "filename": name, "status": "rejected", "detail": detail})
            continue
        upload, created = store_upload(
            db,
            customer,
            data=data,
            filename=name,
            content_type=ctype,
            source="agreement",
            vendor_hint=hint,
        )
        if not created:
            existing = db.scalar(select(Agreement).where(Agreement.upload_id == upload.id))
            if existing is not None:
                results.append({"id": str(existing.id), "filename": name, "status": "duplicate"})
            else:
                results.append(
                    {
                        "id": None,
                        "filename": name,
                        "status": "rejected",
                        "detail": "This file was already uploaded as an invoice",
                    }
                )
            continue
        ag = Agreement(
            customer_id=customer.id, upload_id=upload.id, status="reading", vendor_name_raw=hint
        )
        db.add(ag)
        db.flush()
        results.append({"id": str(ag.id), "filename": name, "status": "queued"})
    db.commit()
    return {"agreements": results}


@router.post("", status_code=201)
def create_agreement(
    body: AgreementIn,
    customer: Customer = Depends(paid_customer),
    db: Session = Depends(get_db),
):
    """Type an agreement in by hand."""
    ag = Agreement(customer_id=customer.id, status="draft")
    db.add(ag)
    db.flush()
    linked = _apply(db, customer, ag, body)
    db.commit()
    return {**agreement_out(db, ag, with_lines=True), "invoices_linked": linked}


@router.put("/{agreement_id}")
def update_agreement(
    agreement_id: uuid.UUID,
    body: AgreementIn,
    customer: Customer = Depends(paid_customer),
    db: Session = Depends(get_db),
):
    ag = _get(db, customer, agreement_id)
    if ag.status == "reading":
        raise HTTPException(409, "We're still reading this document. Try again in a minute.")
    if ag.status == "needs_review":
        raise HTTPException(409, "We're double-checking how we read this document first.")
    linked = _apply(db, customer, ag, body)
    db.commit()
    return {**agreement_out(db, ag, with_lines=True), "invoices_linked": linked}


@router.post("/{agreement_id}/close")
def close_agreement(
    agreement_id: uuid.UUID,
    customer: Customer = Depends(paid_customer),
    db: Session = Depends(get_db),
):
    ag = _get(db, customer, agreement_id)
    if ag.status != "confirmed":
        raise HTTPException(409, "Only a confirmed agreement can be closed")
    ag.closed_at = ag.closed_at or utcnow()
    db.commit()
    return agreement_out(db, ag)


@router.post("/{agreement_id}/reopen")
def reopen_agreement(
    agreement_id: uuid.UUID,
    customer: Customer = Depends(paid_customer),
    db: Session = Depends(get_db),
):
    ag = _get(db, customer, agreement_id)
    ag.closed_at = None
    db.commit()
    return agreement_out(db, ag)


@router.delete("/{agreement_id}", status_code=204)
def delete_agreement(
    agreement_id: uuid.UUID,
    customer: Customer = Depends(paid_customer),
    db: Session = Depends(get_db),
):
    """Deletes the agreement, its findings and its uploaded file. Invoices stay."""
    ag = _get(db, customer, agreement_id)
    upload = db.get(Upload, ag.upload_id) if ag.upload_id else None
    key = upload.storage_key if upload else None
    db.delete(ag)
    if upload is not None:
        db.delete(upload)
    db.commit()
    if key:
        try:
            delete_key(key)
        except Exception:
            log.exception("could not delete agreement file %s", key)
    return Response(status_code=204)
