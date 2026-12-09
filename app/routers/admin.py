import uuid

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import get_db
from app.models import Customer, ReviewItem, Upload
from app.review import item_out, resolve
from app.schemas.requests import ReviewResolveIn
from app.security import admin_customer
from app.storage import get_bytes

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


# Raw files are served as downloads of a safe type: never let an uploaded or emailed HTML body
# render inside our origin.
_INLINE_SAFE = {"application/pdf", "image/png", "image/jpeg", "text/csv", "text/plain"}
_XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


@router.get("/uploads/{upload_id}/file")
def upload_file(
    upload_id: uuid.UUID,
    admin: Customer = Depends(admin_customer),
    db: Session = Depends(get_db),
):
    """The original file behind a review item, so the reviewer can compare it with the read."""
    up = db.get(Upload, upload_id)
    if up is None:
        raise HTTPException(404, "Upload not found")
    try:
        data = get_bytes(up.storage_key)
    except (FileNotFoundError, OSError) as exc:
        raise HTTPException(404, "File is no longer stored") from exc
    safe_name = "".join(c if c.isalnum() or c in "._-" else "_" for c in up.filename)[:120]
    if up.content_type in _INLINE_SAFE:
        ctype, disposition = up.content_type, "inline"
    elif up.content_type == _XLSX:
        ctype, disposition = _XLSX, "attachment"
    else:  # e.g. an emailed HTML body: show as text, never as a page
        ctype, disposition = "text/plain", "inline"
    return Response(
        content=data,
        media_type=ctype,
        headers={
            "Content-Disposition": f'{disposition}; filename="{safe_name}"',
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "sandbox",
            "Cache-Control": "private, no-store",
        },
    )
