import uuid
from datetime import date

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db import get_db
from app.models import Customer, Diff, ReviewItem, Vendor
from app.models.base import utcnow
from app.schemas.out import diff_out
from app.schemas.requests import DismissIn
from app.security import paid_customer

router = APIRouter(prefix="/api", tags=["diffs"])

# Customers see published and dismissed findings; review-queue findings stay hidden.
CUSTOMER_VISIBLE = ("published", "dismissed")


@router.get("/diffs")
def list_diffs(
    status: str | None = "published",
    since: date | None = None,
    customer: Customer = Depends(paid_customer),
    db: Session = Depends(get_db),
):
    q = select(Diff).where(Diff.customer_id == customer.id)
    if status and status != "all":
        if status not in CUSTOMER_VISIBLE:
            raise HTTPException(422, f"status must be one of: {', '.join(CUSTOMER_VISIBLE)}, all")
        q = q.where(Diff.status == status)
    else:
        q = q.where(Diff.status.in_(CUSTOMER_VISIBLE))
    if since:
        q = q.where(Diff.created_at >= since)
    # Largest first; one-time overcharges (agreed prices) rank by their one-time amount.
    size = func.coalesce(Diff.one_time_impact_cents, Diff.monthly_impact_cents)
    q = q.order_by(size.desc()).limit(500)
    names = dict(
        db.execute(
            select(Vendor.id, Vendor.display_name).where(Vendor.customer_id == customer.id)
        ).all()
    )
    return [diff_out(d, names.get(d.vendor_id)) for d in db.scalars(q)]


@router.post("/diffs/{diff_id}/dismiss")
def dismiss_diff(
    diff_id: uuid.UUID,
    body: DismissIn,
    customer: Customer = Depends(paid_customer),
    db: Session = Depends(get_db),
):
    d = db.get(Diff, diff_id)
    if d is None or d.customer_id != customer.id or d.status not in CUSTOMER_VISIBLE:
        raise HTTPException(404, "Finding not found")
    d.status = "dismissed"
    d.dismissed_reason = (body.reason or "").strip() or None
    for item in db.scalars(
        select(ReviewItem).where(ReviewItem.diff_id == d.id, ReviewItem.status == "open")
    ):
        item.status = "resolved"
        item.resolved_at = utcnow()
    db.commit()
    vendor = db.get(Vendor, d.vendor_id)
    return diff_out(d, vendor.display_name if vendor else None)
