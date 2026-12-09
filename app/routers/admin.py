import uuid

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import get_db
from app.models import Customer, ReviewItem
from app.review import item_out, resolve
from app.schemas.requests import ReviewResolveIn
from app.security import admin_customer

router = APIRouter(prefix="/api/admin", tags=["admin"])


@router.get("/review")
def review_queue(
    status: str = "open",
    admin: Customer = Depends(admin_customer),
    db: Session = Depends(get_db),
):
    items = db.scalars(
        select(ReviewItem)
        .where(ReviewItem.status == status)
        .order_by(ReviewItem.created_at)
        .limit(200)
    )
    return [item_out(db, i) for i in items]


@router.post("/review/{item_id}/resolve")
def resolve_item(
    item_id: uuid.UUID,
    body: ReviewResolveIn,
    admin: Customer = Depends(admin_customer),
    db: Session = Depends(get_db),
):
    item = db.get(ReviewItem, item_id)
    if item is None:
        raise HTTPException(404, "Review item not found")
    result = resolve(db, item, admin, body.action, body.corrected)
    db.commit()
    return {"ok": True, **result, "item": item_out(db, item)}
