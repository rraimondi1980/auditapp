import logging
from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.accounts import alias_address, get_or_create_alias
from app.config import settings
from app.db import get_db
from app.deletion import delete_account
from app.email.sender import EmailError, render, send_email
from app.models import Customer, EmailEvent, MagicLink
from app.models.base import utcnow
from app.routers.billing import cancel_stripe_customer
from app.schemas.out import customer_out
from app.schemas.requests import CustomerUpdateIn, DeleteAccountIn, MagicLinkIn, VerifyIn
from app.security import (
    MAGIC_LINK_TTL,
    client_ip,
    create_jwt,
    current_customer,
    ip_hash,
    new_magic_token,
    rate_limit,
    sha256_hex,
)

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api", tags=["auth"])


@router.post("/auth/magic-link", status_code=202)
def request_magic_link(body: MagicLinkIn, request: Request, db: Session = Depends(get_db)):
    rate_limit(db, f"magic:email:{body.email}", 5, timedelta(hours=1))
    rate_limit(db, f"magic:ip:{ip_hash(client_ip(request))}", 5, timedelta(hours=1))

    customer = db.scalar(select(Customer).where(Customer.email == body.email))
    if customer is None:
        customer = Customer(email=body.email, industry=body.industry, kind="customer")
        db.add(customer)
        db.flush()
    elif body.industry and not customer.industry:
        customer.industry = body.industry

    raw, hashed = new_magic_token()
    db.add(
        MagicLink(customer_id=customer.id, token_hash=hashed, expires_at=utcnow() + MAGIC_LINK_TTL)
    )
    db.commit()

    link = f"{settings.APP_BASE_URL}/auth.html?token={raw}"
    try:
        msg_id = send_email(
            customer.email,
            f"Your {settings.APP_NAME} sign-in link",
            render("magic_link.html.j2", link=link),
            f"Sign in to {settings.APP_NAME} (link valid 15 minutes, single use):\n{link}\n",
            tag="magic_link",
        )
        db.add(
            EmailEvent(
                customer_id=customer.id,
                kind="magic_link",
                postmark_message_id=msg_id,
                sent_at=utcnow(),
            )
        )
        db.commit()
    except EmailError:
        log.exception("magic link email failed for customer %s", customer.id)
    return {"ok": True}


@router.post("/auth/verify")
def verify(body: VerifyIn, db: Session = Depends(get_db)):
    now = utcnow()
    hashed = sha256_hex(body.token)
    # Atomic single use: only one request can flip used_at from NULL.
    result = db.execute(
        update(MagicLink)
        .where(
            MagicLink.token_hash == hashed,
            MagicLink.used_at.is_(None),
            MagicLink.expires_at > now,
        )
        .values(used_at=now)
        .returning(MagicLink.customer_id)
    )
    row = result.first()
    if row is None:
        db.rollback()
        raise HTTPException(400, "This sign-in link is invalid or has expired")
    customer = db.get(Customer, row[0])
    if customer is None or customer.kind != "customer":
        db.rollback()
        raise HTTPException(400, "This sign-in link is invalid or has expired")
    if customer.email.lower() in settings.admin_emails:
        customer.is_admin = True
    db.commit()
    return {
        "access_token": create_jwt(customer.id),
        "token_type": "bearer",
        "customer": customer_out(customer, _address_if_paid(db, customer)),
    }


def _address_if_paid(db: Session, customer: Customer) -> str | None:
    if not customer.is_paid:
        return None
    alias = get_or_create_alias(db, customer)
    db.commit()
    return alias_address(alias.token)


@router.get("/me")
def me(customer: Customer = Depends(current_customer), db: Session = Depends(get_db)):
    return customer_out(customer, _address_if_paid(db, customer))


@router.patch("/me")
def update_me(
    body: CustomerUpdateIn,
    customer: Customer = Depends(current_customer),
    db: Session = Depends(get_db),
):
    for field in ("name", "industry", "digest_enabled", "timezone"):
        value = getattr(body, field)
        if value is not None:
            setattr(customer, field, value)
    db.commit()
    return customer_out(customer, _address_if_paid(db, customer))


@router.delete("/me", status_code=204)
def delete_me(
    body: DeleteAccountIn,
    customer: Customer = Depends(current_customer),
    db: Session = Depends(get_db),
):
    """Delete the account and all its data. The customer types their email to confirm.
    Any subscription is cancelled at Stripe first; if that fails, nothing is deleted."""
    if body.confirm_email.strip().lower() != customer.email.lower():
        raise HTTPException(400, "Type your account's email address exactly to confirm")
    result = delete_account(db, customer, cancel_billing=cancel_stripe_customer)
    log.info("account deleted: %s", result)
    return Response(status_code=204)
