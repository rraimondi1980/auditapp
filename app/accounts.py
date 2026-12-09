"""Customer and forwarding-address helpers shared by several routers."""

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.models import Customer, ForwardingAlias
from app.models.base import utcnow
from app.security import new_alias_token


def alias_address(token: str) -> str:
    return f"invoices+{token}@{settings.INBOUND_DOMAIN}"


def active_alias(db: Session, customer: Customer) -> ForwardingAlias | None:
    return db.scalar(
        select(ForwardingAlias)
        .where(ForwardingAlias.customer_id == customer.id, ForwardingAlias.is_active.is_(True))
        .order_by(ForwardingAlias.created_at.desc())
    )


def get_or_create_alias(db: Session, customer: Customer) -> ForwardingAlias:
    alias = active_alias(db, customer)
    if alias is None:
        alias = ForwardingAlias(customer_id=customer.id, token=new_alias_token(), is_active=True)
        db.add(alias)
        db.flush()
    return alias


def rotate_alias(db: Session, customer: Customer) -> ForwardingAlias:
    current = active_alias(db, customer)
    if current is not None:
        current.is_active = False
        current.rotated_at = utcnow()
    alias = ForwardingAlias(customer_id=customer.id, token=new_alias_token(), is_active=True)
    db.add(alias)
    db.flush()
    return alias


def forwarding_payload(alias: ForwardingAlias) -> dict:
    return {
        "address": alias_address(alias.token),
        "token": alias.token,
        "is_active": alias.is_active,
    }
