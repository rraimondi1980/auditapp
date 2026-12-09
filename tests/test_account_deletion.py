"""DELETE /api/me removes the account and everything it owns (the privacy policy promises it)."""

from pathlib import Path

import pytest
import stripe
from fastapi import HTTPException

import app.storage
from app.models import (
    AuditLead,
    Baseline,
    Customer,
    Diff,
    Expectation,
    ForwardingAlias,
    Invoice,
    LineItem,
    MagicLink,
    ReviewItem,
    Upload,
    Vendor,
)
from tests.helpers import ingest
from tests.test_audit import _audit

CSV = (
    "vendor,invoice_number,invoice_date,description,quantity,unit_price,total,billing_interval\n"
    "Zoom,Z-{n},2026-{m:02d}-05,Zoom Pro,{q},10.00,{t}.00,monthly\n"
)
OWNED = (Upload, Invoice, LineItem, Vendor, Baseline, Diff, Expectation, MagicLink, ForwardingAlias)


def _stored_files() -> list[Path]:
    return [p for p in Path(app.storage.LOCAL_ROOT).rglob("*") if p.is_file()]


def _customer_with_data(db, make_customer, email):
    c = make_customer(email=email)
    ingest(db, c, CSV.format(n=1, m=10, q=5, t=50), "oct.csv")
    ingest(db, c, CSV.format(n=2, m=11, q=7, t=70), "nov.csv")
    return c


def test_delete_removes_account_data_files_and_audits(client, db, make_customer, auth_headers):
    _audit(client, "Zoom,Z-9,2026-11-05,Zoom Pro,1,10.00,10.00,monthly,USD\n", email="me@ex.com")
    me = _customer_with_data(db, make_customer, "me@ex.com")
    other = _customer_with_data(db, make_customer, "other@ex.com")
    client.post("/api/auth/magic-link", json={"email": "me@ex.com"})
    client.get("/api/forwarding-address", headers=auth_headers(me))
    assert db.query(Diff).filter(Diff.customer_id == me.id).count() > 0
    other_files = {str(p) for p in _stored_files() if str(other.id) in str(p)}
    headers = auth_headers(me)
    me_id, other_id = me.id, other.id

    r = client.request("DELETE", "/api/me", json={"confirm_email": " ME@ex.com "}, headers=headers)
    assert r.status_code == 204

    db.expunge_all()
    assert db.get(Customer, me_id) is None
    for model in OWNED:
        assert db.query(model).filter(model.customer_id == me_id).count() == 0, model
    assert db.query(AuditLead).count() == 0  # the free audit run with the same email is gone
    assert db.query(Customer).filter(Customer.kind == "audit").count() == 0
    assert {str(p) for p in _stored_files()} == other_files  # only the other customer's files
    assert db.query(Invoice).filter(Invoice.customer_id == other_id).count() == 2
    assert client.get("/api/me", headers=headers).status_code == 401


def test_wrong_confirmation_deletes_nothing(client, db, make_customer, auth_headers):
    me = _customer_with_data(db, make_customer, "me@ex.com")
    r = client.request(
        "DELETE", "/api/me", json={"confirm_email": "nope@ex.com"}, headers=auth_headers(me)
    )
    assert r.status_code == 400 and "email" in r.json()["detail"]
    assert db.get(Customer, me.id) is not None and len(_stored_files()) == 2


def test_requires_sign_in(client):
    assert (
        client.request("DELETE", "/api/me", json={"confirm_email": "x@ex.com"}).status_code == 401
    )


def test_subscription_is_cancelled_at_stripe_first(
    client, db, make_customer, auth_headers, monkeypatch
):
    import app.routers.billing as billing

    me = make_customer(email="me@ex.com", stripe_customer_id="cus_123")
    deleted = []

    class FakeCustomers:
        def delete(self, cid):
            deleted.append(cid)

    class FakeClient:
        v1 = type("V1", (), {"customers": FakeCustomers()})()

    monkeypatch.setattr(billing, "_stripe_client", lambda: FakeClient())
    r = client.request(
        "DELETE", "/api/me", json={"confirm_email": "me@ex.com"}, headers=auth_headers(me)
    )
    assert r.status_code == 204 and deleted == ["cus_123"]


def test_stripe_failure_deletes_nothing(client, db, make_customer, auth_headers, monkeypatch):
    import app.routers.billing as billing

    me = make_customer(email="me@ex.com", stripe_customer_id="cus_123")

    class Boom:
        def delete(self, cid):
            raise stripe.APIConnectionError("network down")

    monkeypatch.setattr(
        billing,
        "_stripe_client",
        lambda: type("C", (), {"v1": type("V", (), {"customers": Boom()})()})(),
    )
    r = client.request(
        "DELETE", "/api/me", json={"confirm_email": "me@ex.com"}, headers=auth_headers(me)
    )
    assert r.status_code == 502 and "nothing was deleted" in r.json()["detail"]
    db.expire_all()
    assert db.get(Customer, me.id) is not None


def test_stripe_not_configured_blocks_delete_for_billed_accounts(db, make_customer):
    from app.deletion import delete_account
    from app.routers.billing import cancel_stripe_customer

    me = make_customer(email="me@ex.com", stripe_customer_id="cus_123")
    with pytest.raises(HTTPException) as exc:
        delete_account(db, me, cancel_billing=cancel_stripe_customer)
    assert exc.value.status_code == 503
    db.rollback()
    assert db.get(Customer, me.id) is not None


def test_admin_who_resolved_reviews_can_delete(client, db, make_customer, auth_headers):
    admin = make_customer(email="admin@ex.com", is_admin=True)
    owner = _customer_with_data(db, make_customer, "owner@ex.com")
    item = ReviewItem(
        customer_id=owner.id, reason="parse_failed", status="resolved", resolved_by=admin.id
    )
    db.add(item)
    db.commit()
    r = client.request(
        "DELETE", "/api/me", json={"confirm_email": "admin@ex.com"}, headers=auth_headers(admin)
    )
    assert r.status_code == 204
    db.expire_all()
    assert db.get(ReviewItem, item.id).resolved_by is None
    assert db.get(Customer, owner.id) is not None
