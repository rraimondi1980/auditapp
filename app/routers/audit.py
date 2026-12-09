"""Free audit (no auth). Never returns line-level details before the visitor subscribes."""

from datetime import timedelta

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.audit import MAX_AUDIT_FILES, result_payload
from app.db import get_db
from app.models import AuditLead, Customer, Upload
from app.models.base import utcnow
from app.routers.invoices import accept_files
from app.schemas.requests import AuditStartIn
from app.security import client_ip, ip_hash, new_public_token, rate_limit

router = APIRouter(prefix="/api/audit", tags=["audit"])

HOUR = timedelta(hours=1)


def _lead(db: Session, token: str) -> AuditLead:
    lead = db.scalar(select(AuditLead).where(AuditLead.token == token))
    if lead is None:
        raise HTTPException(404, "Audit not found")
    return lead


@router.post("/start")
def start(body: AuditStartIn, request: Request, db: Session = Depends(get_db)):
    ip = ip_hash(client_ip(request))
    rate_limit(db, f"audit:start:{ip}", 5, HOUR)
    token = new_public_token()
    # The audit customer only carries the pipeline; the visitor's real email lives on the lead
    # (customers.email is unique and the visitor may already be, or later become, a customer).
    customer = Customer(
        email=f"audit-{token[:20].lower()}@audit.invalid",
        kind="audit",
        industry=body.industry,
        digest_enabled=False,
    )
    db.add(customer)
    db.flush()
    db.add(
        AuditLead(
            email=body.email,
            customer_id=customer.id,
            token=token,
            industry=body.industry,
            status="collecting",
            ip_hash=ip,
        )
    )
    db.commit()
    return {"audit_token": token, "max_files": MAX_AUDIT_FILES}


@router.post("/{audit_token}/upload", status_code=202)
async def upload(
    audit_token: str,
    request: Request,
    files: list[UploadFile] = File(...),
    db: Session = Depends(get_db),
):
    rate_limit(db, f"audit:upload:{ip_hash(client_ip(request))}", 30, HOUR)
    lead = _lead(db, audit_token)
    if lead.status != "collecting":
        raise HTTPException(409, "This audit is already being processed")
    have = db.scalar(
        select(func.count()).select_from(Upload).where(Upload.customer_id == lead.customer_id)
    )
    room = MAX_AUDIT_FILES - (have or 0)
    if room <= 0 or len(files) > room:
        raise HTTPException(400, f"An audit takes at most {MAX_AUDIT_FILES} files")
    customer = db.get(Customer, lead.customer_id)
    uploads = await accept_files(db, customer, files, source="audit", max_files=room)
    return {"uploads": uploads}


@router.post("/{audit_token}/finish", status_code=202)
def finish(audit_token: str, request: Request, db: Session = Depends(get_db)):
    rate_limit(db, f"audit:finish:{ip_hash(client_ip(request))}", 10, HOUR)
    lead = _lead(db, audit_token)
    if lead.status == "collecting":
        has_files = db.scalar(
            select(func.count()).select_from(Upload).where(Upload.customer_id == lead.customer_id)
        )
        if not has_files:
            raise HTTPException(400, "Upload at least one invoice first")
        lead.status = "processing"
        lead.updated_at = utcnow()
        db.commit()
    return {"status": lead.status}


@router.get("/{audit_token}")
def result(audit_token: str, request: Request, db: Session = Depends(get_db)):
    rate_limit(db, f"audit:poll:{ip_hash(client_ip(request))}", 600, HOUR)
    lead = _lead(db, audit_token)
    db.commit()
    payload = result_payload(lead)
    if lead.status != "done":
        payload.update(overpayment_cents=None, counts={}, recurring_monthly_cents={})
    return payload
