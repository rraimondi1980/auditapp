from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.accounts import forwarding_payload, get_or_create_alias, rotate_alias
from app.db import get_db
from app.models import Customer
from app.security import paid_customer

router = APIRouter(prefix="/api", tags=["forwarding"])


@router.get("/forwarding-address")
def get_forwarding_address(
    customer: Customer = Depends(paid_customer), db: Session = Depends(get_db)
):
    alias = get_or_create_alias(db, customer)
    db.commit()
    return forwarding_payload(alias)


@router.post("/forwarding-address/rotate")
def rotate_forwarding_address(
    customer: Customer = Depends(paid_customer), db: Session = Depends(get_db)
):
    alias = rotate_alias(db, customer)
    db.commit()
    return forwarding_payload(alias)
