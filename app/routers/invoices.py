import uuid
from datetime import date

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.db import get_db
from app.models import Baseline, Customer, Expectation, Invoice, ParseJob, Upload, Vendor
from app.parsing.base import detect_content_type
from app.pipeline import MAX_FILE_BYTES, store_upload
from app.schemas.out import baseline_out, invoice_out
from app.schemas.requests import ExpectationIn
from app.security import paid_customer

router = APIRouter(prefix="/api", tags=["invoices"])

MAX_FILES = 10


async def read_limited(f: UploadFile, limit: int = MAX_FILE_BYTES) -> bytes | None:
    """Read an upload, or return None if it is larger than `limit`."""
    data = await f.read(limit + 1)
    return None if len(data) > limit else data


async def accept_files(
    db: Session,
    customer: Customer,
    files: list[UploadFile],
    *,
    source: str,
    max_files: int,
    vendor_hint: str | None = None,
) -> list[dict]:
    if not files:
        raise HTTPException(400, "No files uploaded")
    if len(files) > max_files:
        raise HTTPException(400, f"Upload at most {max_files} files at a time")
    results = []
    for f in files:
        name = f.filename or "upload"
        ctype = detect_content_type(name, f.content_type)
        if ctype is None:
            results.append(
                {
                    "id": None,
                    "filename": name,
                    "status": "rejected",
                    "detail": "Accepted types: PDF, PNG, JPG, CSV, XLSX",
                }
            )
            continue
        data = await read_limited(f)
        if data is None:
            results.append(
                {
                    "id": None,
                    "filename": name,
                    "status": "rejected",
                    "detail": "File is larger than 10 MB",
                }
            )
            continue
        if not data:
            results.append(
                {"id": None, "filename": name, "status": "rejected", "detail": "File is empty"}
            )
            continue
        upload, created = store_upload(
            db,
            customer,
            data=data,
            filename=name,
            content_type=ctype,
            source=source,
            vendor_hint=vendor_hint,
        )
        results.append(
            {"id": str(upload.id), "filename": name, "status": "queued" if created else "duplicate"}
        )
    db.commit()
    return results


@router.post("/invoices/upload", status_code=202)
async def upload_invoices(
    files: list[UploadFile] = File(...),
    vendor_hint: str | None = Form(None),
    customer: Customer = Depends(paid_customer),
    db: Session = Depends(get_db),
):
    hint = (vendor_hint or "").strip()[:200] or None
    uploads = await accept_files(
        db, customer, files, source="portal", max_files=MAX_FILES, vendor_hint=hint
    )
    return {"uploads": uploads}


@router.get("/uploads")
def recent_uploads(customer: Customer = Depends(paid_customer), db: Session = Depends(get_db)):
    """Recent uploads with their parse status (so the portal can show files still processing)."""
    rows = db.execute(
        select(Upload, ParseJob)
        .join(ParseJob, ParseJob.upload_id == Upload.id, isouter=True)
        .where(Upload.customer_id == customer.id)
        .order_by(Upload.created_at.desc())
        .limit(50)
    ).all()
    return [
        {
            "id": str(u.id),
            "filename": u.filename,
            "source": u.source,
            "created_at": u.created_at.isoformat() if u.created_at else None,
            "status": j.status if j else "stored",
            "error": j.last_error if j and j.status == "failed" else None,
        }
        for u, j in rows
    ]


def _vendor_names(db: Session, customer_id: uuid.UUID) -> dict[uuid.UUID, str]:
    rows = db.execute(
        select(Vendor.id, Vendor.display_name).where(Vendor.customer_id == customer_id)
    ).all()
    return dict(rows)


@router.get("/invoices")
def list_invoices(
    vendor_id: uuid.UUID | None = None,
    status: str | None = None,
    customer: Customer = Depends(paid_customer),
    db: Session = Depends(get_db),
):
    q = select(Invoice).where(Invoice.customer_id == customer.id)
    if vendor_id:
        q = q.where(Invoice.vendor_id == vendor_id)
    if status:
        q = q.where(Invoice.status == status)
    q = q.order_by(Invoice.invoice_date.desc().nulls_last(), Invoice.created_at.desc()).limit(500)
    names = _vendor_names(db, customer.id)
    return [invoice_out(inv, names.get(inv.vendor_id)) for inv in db.scalars(q)]


@router.get("/invoices/{invoice_id}")
def get_invoice(
    invoice_id: uuid.UUID,
    customer: Customer = Depends(paid_customer),
    db: Session = Depends(get_db),
):
    inv = db.scalar(
        select(Invoice)
        .options(selectinload(Invoice.lines))
        .where(Invoice.id == invoice_id, Invoice.customer_id == customer.id)
    )
    if inv is None:
        raise HTTPException(404, "Invoice not found")
    vendor = db.get(Vendor, inv.vendor_id) if inv.vendor_id else None
    return invoice_out(inv, vendor.display_name if vendor else None, with_lines=True)


def _expectation_out(e: Expectation) -> dict:
    return {
        "id": str(e.id),
        "vendor_id": str(e.vendor_id),
        "fingerprint": e.fingerprint,
        "kind": e.kind,
        "expected_quantity": str(e.expected_quantity) if e.expected_quantity is not None else None,
        "effective_on": e.effective_on.isoformat(),
        "note": e.note,
    }


@router.get("/items")
def list_items(customer: Customer = Depends(paid_customer), db: Session = Depends(get_db)):
    names = _vendor_names(db, customer.id)
    exps = db.scalars(select(Expectation).where(Expectation.customer_id == customer.id)).all()
    baselines = db.scalars(
        select(Baseline)
        .where(Baseline.customer_id == customer.id)
        .order_by(Baseline.status, Baseline.monthly_equivalent_cents.desc())
    ).all()
    out = []
    for b in baselines:
        mine = [
            _expectation_out(e)
            for e in exps
            if e.vendor_id == b.vendor_id and e.fingerprint in (None, b.fingerprint)
        ]
        out.append(baseline_out(b, names.get(b.vendor_id, ""), mine))
    return out


@router.post("/expectations", status_code=201)
def create_expectation(
    body: ExpectationIn,
    customer: Customer = Depends(paid_customer),
    db: Session = Depends(get_db),
):
    vendor = db.get(Vendor, body.vendor_id)
    if vendor is None or vendor.customer_id != customer.id:
        raise HTTPException(404, "Vendor not found")
    if body.kind == "expected_quantity":
        if body.expected_quantity is None:
            raise HTTPException(422, "expected_quantity is required for this kind")
        if not body.fingerprint:
            raise HTTPException(422, "fingerprint is required for expected_quantity")
    exp = Expectation(
        customer_id=customer.id,
        vendor_id=vendor.id,
        fingerprint=body.fingerprint or None,
        kind=body.kind,
        expected_quantity=body.expected_quantity if body.kind == "expected_quantity" else None,
        effective_on=body.effective_on or date.today(),
        note=body.note,
    )
    db.add(exp)
    db.commit()
    return _expectation_out(exp)


@router.delete("/expectations/{expectation_id}", status_code=204)
def delete_expectation(
    expectation_id: uuid.UUID,
    customer: Customer = Depends(paid_customer),
    db: Session = Depends(get_db),
):
    exp = db.get(Expectation, expectation_id)
    if exp is None or exp.customer_id != customer.id:
        raise HTTPException(404, "Expectation not found")
    db.delete(exp)
    db.commit()
