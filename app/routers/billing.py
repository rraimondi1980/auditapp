"""Stripe: one Product, one $75.00 USD monthly Price. Checkout + Customer Portal + webhook."""

import json
import logging
from datetime import UTC, datetime

import stripe
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import settings
from app.db import get_db
from app.email.sender import EmailError, render, send_email
from app.models import Customer, StripeEvent
from app.security import current_customer

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api", tags=["billing"])

# Stripe subscription status -> ours (none, trialing, active, past_due, canceled)
STATUS_MAP = {
    "active": "active",
    "trialing": "trialing",
    "past_due": "past_due",
    "unpaid": "past_due",
    "canceled": "canceled",
    "incomplete": "none",
    "incomplete_expired": "canceled",
    "paused": "canceled",
}


def _stripe_client() -> stripe.StripeClient:
    if not settings.STRIPE_SECRET_KEY:
        raise HTTPException(503, "Billing is not configured")
    return stripe.StripeClient(settings.STRIPE_SECRET_KEY)


def ensure_stripe_customer(db: Session, client: stripe.StripeClient, customer: Customer) -> str:
    if customer.stripe_customer_id:
        return customer.stripe_customer_id
    sc = client.v1.customers.create(
        params={"email": customer.email, "metadata": {"customer_id": str(customer.id)}}
    )
    customer.stripe_customer_id = sc.id
    db.commit()
    return sc.id


@router.post("/billing/checkout")
def checkout(customer: Customer = Depends(current_customer), db: Session = Depends(get_db)):
    if customer.is_paid:
        raise HTTPException(409, "You already have an active subscription")
    client = _stripe_client()
    stripe_customer = ensure_stripe_customer(db, client, customer)
    session = client.v1.checkout.sessions.create(
        params={
            "mode": "subscription",
            "customer": stripe_customer,
            "client_reference_id": str(customer.id),
            "line_items": [{"price": settings.STRIPE_PRICE_ID, "quantity": 1}],
            "success_url": f"{settings.APP_BASE_URL}/dashboard.html?checkout=success",
            "cancel_url": f"{settings.APP_BASE_URL}/dashboard.html?checkout=cancelled",
        }
    )
    return {"url": session.url}


@router.post("/billing/portal")
def portal(customer: Customer = Depends(current_customer), db: Session = Depends(get_db)):
    if not customer.stripe_customer_id:
        raise HTTPException(400, "No billing account yet; subscribe first")
    session = _stripe_client().v1.billing_portal.sessions.create(
        params={
            "customer": customer.stripe_customer_id,
            "return_url": f"{settings.APP_BASE_URL}/dashboard.html",
        }
    )
    return {"url": session.url}


# --- webhook --------------------------------------------------------------------------------


def _ts(value) -> datetime | None:
    return datetime.fromtimestamp(int(value), tz=UTC) if value else None


def _period_end(sub: dict) -> datetime | None:
    # Newer Stripe API versions moved current_period_end onto the subscription items.
    if sub.get("current_period_end"):
        return _ts(sub["current_period_end"])
    items = (sub.get("items") or {}).get("data") or []
    ends = [i.get("current_period_end") for i in items if i.get("current_period_end")]
    return _ts(max(ends)) if ends else None


def _customer_for(db: Session, obj: dict) -> Customer | None:
    sc = obj.get("customer")
    if sc:
        c = db.scalar(select(Customer).where(Customer.stripe_customer_id == sc))
        if c is not None:
            return c
    sub_id = obj.get("subscription") or (
        obj.get("id") if obj.get("object") == "subscription" else None
    )
    if sub_id:
        return db.scalar(select(Customer).where(Customer.subscription_id == sub_id))
    return None


def _on_checkout_completed(db: Session, obj: dict) -> None:
    ref = obj.get("client_reference_id")
    customer = db.get(Customer, _uuid(ref)) if ref else None
    if customer is None:
        customer = _customer_for(db, obj)
    if customer is None:
        log.warning("checkout.session.completed for unknown customer %r", ref)
        return
    if obj.get("customer"):
        customer.stripe_customer_id = obj["customer"]
    if obj.get("subscription"):
        customer.subscription_id = obj["subscription"]
    customer.subscription_status = "active"
    db.flush()
    from app.audit import convert_leads_for

    convert_leads_for(db, customer)


def _on_subscription_updated(db: Session, obj: dict) -> None:
    customer = _customer_for(db, obj)
    if customer is None:
        return
    customer.subscription_id = obj.get("id") or customer.subscription_id
    customer.subscription_status = STATUS_MAP.get(
        obj.get("status", ""), customer.subscription_status
    )
    customer.current_period_end = _period_end(obj) or customer.current_period_end


def _on_subscription_deleted(db: Session, obj: dict) -> None:
    customer = _customer_for(db, obj)
    if customer is not None:
        customer.subscription_status = "canceled"


def _on_payment_failed(db: Session, obj: dict) -> None:
    customer = _customer_for(db, obj)
    if customer is None:
        return
    customer.subscription_status = "past_due"
    link = f"{settings.APP_BASE_URL}/dashboard.html?billing=portal"
    try:
        send_email(
            customer.email,
            f"Your {settings.APP_NAME} payment failed",
            render("payment_failed.html.j2", link=link),
            f"We couldn't charge your card for {settings.APP_NAME} ($75.00/month).\n"
            f"Update your card in the billing portal: {link}\n",
            tag="payment_failed",
        )
    except EmailError:
        log.exception("payment failed email not sent for %s", customer.id)


HANDLERS = {
    "checkout.session.completed": _on_checkout_completed,
    "customer.subscription.updated": _on_subscription_updated,
    "customer.subscription.deleted": _on_subscription_deleted,
    "invoice.payment_failed": _on_payment_failed,
}


def _uuid(value):
    import uuid

    try:
        return uuid.UUID(str(value))
    except ValueError:
        return None


@router.post("/stripe/webhook")
async def stripe_webhook(request: Request, db: Session = Depends(get_db)):
    payload = await request.body()
    sig = request.headers.get("stripe-signature", "")
    try:
        stripe.Webhook.construct_event(payload, sig, settings.STRIPE_WEBHOOK_SECRET)
    except (ValueError, stripe.SignatureVerificationError) as exc:
        raise HTTPException(400, "Invalid signature") from exc
    # Verified; work with plain JSON (stripe objects are not dicts in recent library versions).
    event = json.loads(payload)
    event_id, event_type = event["id"], event["type"]

    if db.get(StripeEvent, event_id) is not None:
        return {"ok": True, "duplicate": True}
    db.add(StripeEvent(event_id=event_id, type=event_type))
    try:
        db.flush()
    except IntegrityError:  # a concurrent delivery got there first
        db.rollback()
        return {"ok": True, "duplicate": True}

    handler = HANDLERS.get(event_type)
    if handler is not None:
        handler(db, event["data"]["object"])
    # The event row and its effects commit together; if handling raised, nothing is recorded
    # and Stripe retries.
    db.commit()
    return {"ok": True}


def cancel_stripe_customer(stripe_customer_id: str) -> None:
    """Delete the Stripe customer when an account is deleted. Stripe cancels its subscriptions
    immediately (no further charges, no refund for the current period) and removes saved cards;
    Stripe keeps its own payment records as the law requires. Raises HTTPException (and the
    caller deletes nothing) if Stripe can't be reached."""
    client = _stripe_client()
    try:
        client.v1.customers.delete(stripe_customer_id)
    except stripe.InvalidRequestError as exc:
        if getattr(exc, "code", None) == "resource_missing":
            return  # already gone at Stripe
        log.exception("Stripe customer delete failed for %s", stripe_customer_id)
        raise HTTPException(502, _CANCEL_FAILED) from exc
    except stripe.StripeError as exc:
        log.exception("Stripe customer delete failed for %s", stripe_customer_id)
        raise HTTPException(502, _CANCEL_FAILED) from exc


_CANCEL_FAILED = (
    "We couldn't cancel your subscription with our payment provider, so nothing was deleted. "
    "Please try again in a few minutes."
)
