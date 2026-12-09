import hmac
import uuid

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import get_db
from app.digest.builder import build_digest, unsubscribe_token
from app.models import Customer, Diff, Digest, Vendor
from app.schemas.out import diff_out, digest_summary_out
from app.security import paid_customer

router = APIRouter(prefix="/api", tags=["digests"])


@router.get("/digests")
def list_digests(customer: Customer = Depends(paid_customer), db: Session = Depends(get_db)):
    rows = db.scalars(
        select(Digest)
        .where(Digest.customer_id == customer.id, Digest.status != "skipped")
        .order_by(Digest.created_at.desc())
        .limit(104)
    )
    return [digest_summary_out(d) for d in rows]


def _totals(monthly: int, annual: int, count: int) -> dict:
    return {"monthly_impact_cents": monthly, "annual_impact_cents": annual, "diff_count": count}


@router.get("/digests/{digest_id}")
def get_digest(
    digest_id: uuid.UUID,
    customer: Customer = Depends(paid_customer),
    db: Session = Depends(get_db),
):
    dg = db.get(Digest, digest_id)
    if dg is None or dg.customer_id != customer.id:
        raise HTTPException(404, "Digest not found")
    names = dict(
        db.execute(
            select(Vendor.id, Vendor.display_name).where(Vendor.customer_id == customer.id)
        ).all()
    )
    diffs = db.scalars(
        select(Diff).where(Diff.digest_id == dg.id).order_by(Diff.monthly_impact_cents.desc())
    )
    return {
        **digest_summary_out(dg),
        "html": dg.html,
        "text": dg.text,
        "totals": _totals(
            dg.total_monthly_impact_cents, dg.total_annual_impact_cents, dg.diff_count
        ),
        "diffs": [diff_out(d, names.get(d.vendor_id)) for d in diffs],
    }


@router.post("/digests/preview")
def preview_digest(customer: Customer = Depends(paid_customer), db: Session = Depends(get_db)):
    """Build this week's digest without sending it or marking findings."""
    built = build_digest(db, customer)
    names = dict(
        db.execute(
            select(Vendor.id, Vendor.display_name).where(Vendor.customer_id == customer.id)
        ).all()
    )
    return {
        "subject": built.subject,
        "html": built.html,
        "text": built.text,
        "would_send": built.should_send,
        "totals": _totals(
            built.content.total_monthly_cents, built.content.total_annual_cents, built.content.count
        ),
        "diffs": [diff_out(d, names.get(d.vendor_id)) for d in built.diffs],
    }


@router.get("/unsubscribe", response_class=HTMLResponse)
def unsubscribe(c: uuid.UUID, t: str, db: Session = Depends(get_db)):
    """One-click unsubscribe from the weekly digest (signed link in the email footer)."""
    if not hmac.compare_digest(t, unsubscribe_token(c)):
        raise HTTPException(400, "Invalid unsubscribe link")
    customer = db.get(Customer, c)
    if customer is not None:
        customer.digest_enabled = False
        db.commit()
    return HTMLResponse(
        "<!doctype html><meta name=viewport content='width=device-width'>"
        "<link rel=stylesheet href='/styles.css'><main class='narrow'>"
        "<h1>Unsubscribed</h1><p>You will no longer receive the weekly digest. "
        "You can turn it back on from your dashboard.</p>"
        "<p><a href='/dashboard.html'>Open dashboard</a></p></main>"
    )
