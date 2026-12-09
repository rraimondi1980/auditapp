import hashlib
import hmac
import json
import time
from datetime import UTC, datetime
from types import SimpleNamespace

from app.config import settings
from app.email.sender import OUTBOX
from app.models import StripeEvent
from app.models.base import as_utc


def _signed(payload: dict, secret: str | None = None) -> tuple[bytes, dict]:
    body = json.dumps(payload).encode()
    ts = int(time.time())
    secret = secret or settings.STRIPE_WEBHOOK_SECRET
    sig = hmac.new(secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    return body, {"stripe-signature": f"t={ts},v1={sig}", "content-type": "application/json"}


def _event(event_id, type_, obj):
    return {"id": event_id, "object": "event", "type": type_, "data": {"object": obj}}


def _post(client, payload, secret=None):
    body, headers = _signed(payload, secret)
    return client.post("/api/stripe/webhook", content=body, headers=headers)


def test_bad_signature_gets_400(client):
    r = _post(client, _event("evt_1", "customer.subscription.deleted", {}), secret="whsec_wrong")
    assert r.status_code == 400
    r = client.post("/api/stripe/webhook", content=b"{}", headers={"stripe-signature": "nope"})
    assert r.status_code == 400


def test_repeated_event_id_is_ignored(client, db, make_customer):
    c = make_customer(status="active", stripe_customer_id="cus_1", subscription_id="sub_1")
    evt = _event(
        "evt_dup",
        "customer.subscription.deleted",
        {"object": "subscription", "id": "sub_1", "customer": "cus_1"},
    )
    assert _post(client, evt).json() == {"ok": True}
    db.refresh(c)
    assert c.subscription_status == "canceled"

    # Someone reactivates; then Stripe re-delivers the old event: it must not cancel again.
    c.subscription_status = "active"
    db.commit()
    assert _post(client, evt).json() == {"ok": True, "duplicate": True}
    db.refresh(c)
    assert c.subscription_status == "active"
    assert db.query(StripeEvent).count() == 1


def test_subscription_lifecycle(client, db, make_customer):
    c = make_customer(status="none")
    _post(
        client,
        _event(
            "evt_a",
            "checkout.session.completed",
            {
                "object": "checkout.session",
                "client_reference_id": str(c.id),
                "customer": "cus_9",
                "subscription": "sub_9",
            },
        ),
    )
    db.refresh(c)
    assert (c.subscription_status, c.stripe_customer_id, c.subscription_id) == (
        "active",
        "cus_9",
        "sub_9",
    )

    period_end = 1798761600  # 2027-01-01
    _post(
        client,
        _event(
            "evt_b",
            "customer.subscription.updated",
            {
                "object": "subscription",
                "id": "sub_9",
                "customer": "cus_9",
                "status": "past_due",
                "items": {"data": [{"current_period_end": period_end}]},
            },
        ),
    )
    db.refresh(c)
    assert c.subscription_status == "past_due"
    assert as_utc(c.current_period_end) == datetime(2027, 1, 1, tzinfo=UTC)

    _post(
        client,
        _event(
            "evt_c",
            "invoice.payment_failed",
            {"object": "invoice", "customer": "cus_9", "subscription": "sub_9"},
        ),
    )
    db.refresh(c)
    assert c.subscription_status == "past_due"
    assert OUTBOX[-1].subject == "Your InvoiceDrift payment failed"

    _post(
        client,
        _event(
            "evt_d",
            "customer.subscription.deleted",
            {"object": "subscription", "id": "sub_9", "customer": "cus_9", "status": "canceled"},
        ),
    )
    db.refresh(c)
    assert c.subscription_status == "canceled"


def test_unhandled_event_type_returns_200(client):
    assert _post(client, _event("evt_x", "charge.refunded", {})).status_code == 200


def test_checkout_creates_stripe_customer_and_session(
    client, db, make_customer, auth_headers, monkeypatch
):
    calls = {}

    class FakeClient:
        def __init__(self, key):
            self.v1 = SimpleNamespace(
                customers=SimpleNamespace(create=self._cust),
                checkout=SimpleNamespace(sessions=SimpleNamespace(create=self._sess)),
            )

        def _cust(self, params):
            calls["customer"] = params
            return SimpleNamespace(id="cus_new")

        def _sess(self, params):
            calls["session"] = params
            return SimpleNamespace(url="https://checkout.stripe.test/s")

    monkeypatch.setattr(settings, "STRIPE_SECRET_KEY", "sk_test_x")
    monkeypatch.setattr(settings, "STRIPE_PRICE_ID", "price_75")
    monkeypatch.setattr("app.routers.billing.stripe.StripeClient", FakeClient)
    c = make_customer(status="none")
    r = client.post("/api/billing/checkout", headers=auth_headers(c))
    assert r.json() == {"url": "https://checkout.stripe.test/s"}
    s = calls["session"]
    assert s["mode"] == "subscription"
    assert s["line_items"] == [{"price": "price_75", "quantity": 1}]
    assert s["client_reference_id"] == str(c.id)
    assert s["success_url"].endswith("/dashboard.html?checkout=success")
    db.refresh(c)
    assert c.stripe_customer_id == "cus_new"
