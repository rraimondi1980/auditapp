"""The dashboard's "Delete Data" button (DELETE /api/me/data): invoices and everything worked out
from them go; the account, subscription, forwarding address and Agreed prices stay."""

from datetime import UTC, date, datetime
from pathlib import Path

import app.storage
from app.digest.builder import send_weekly_digest
from app.models import (
    Agreement,
    AuditLead,
    Baseline,
    Customer,
    Diff,
    Digest,
    Expectation,
    ForwardingAlias,
    Invoice,
    LineItem,
    ReviewItem,
    Upload,
    Vendor,
)
from app.pipeline import store_upload
from tests.helpers import ingest
from tests.test_audit import _audit

CSV = (
    "vendor,invoice_number,invoice_date,description,quantity,unit_price,total,billing_interval\n"
    "Zoom,Z-{n},2026-{m:02d}-05,Zoom Pro,{q},10.00,{t}.00,monthly\n"
)
GONE = (Upload, Invoice, LineItem, Baseline, Diff, Expectation, Digest)


def _files() -> set[str]:
    return {str(p) for p in Path(app.storage.LOCAL_ROOT).rglob("*") if p.is_file()}


def _with_invoices(db, make_customer, email):
    c = make_customer(email=email)
    ingest(db, c, CSV.format(n=1, m=10, q=5, t=50), "oct.csv")
    ingest(db, c, CSV.format(n=2, m=11, q=7, t=70), "nov.csv")
    return c


def test_delete_data_keeps_account_and_agreed_prices(client, db, make_customer, auth_headers):
    _audit(client, "Zoom,Z-9,2026-11-05,Zoom Pro,1,10.00,10.00,monthly,USD\n", email="me@ex.com")
    me = _with_invoices(db, make_customer, "me@ex.com")
    other = _with_invoices(db, make_customer, "other@ex.com")
    h = auth_headers(me)
    alias = client.get("/api/forwarding-address", headers=h).json()["address"]
    zoom = db.query(Vendor).filter_by(customer_id=me.id).one()
    db.add(
        Expectation(
            customer_id=me.id, vendor_id=zoom.id, kind="cancelled", effective_on=date(2026, 11, 1)
        )
    )
    db.commit()
    send_weekly_digest(db, me, datetime(2026, 12, 7, tzinfo=UTC))
    # An agreement (typed in) and an agreement file; both stay.
    r = client.post(
        "/api/agreements",
        headers=h,
        json={
            "vendor_name": "Brightway Cleaning",
            "reference": "PO-1",
            "billing": "one_time",
            "lines": [{"description": "Cleaning", "quantity": 1, "unit_price_cents": 1000}],
            "confirm": True,
        },
    )
    assert r.status_code == 201
    ag_upload, _ = store_upload(
        db,
        me,
        data=b"%PDF quote",
        filename="quote.pdf",
        content_type="application/pdf",
        source="agreement",
        queue_parse=False,
    )
    db.add(ReviewItem(customer_id=me.id, upload_id=ag_upload.id, reason="parse_failed"))
    db.commit()
    for model in GONE:
        assert db.query(model).filter(model.customer_id == me.id).count() > 0, model
    me_files = {f for f in _files() if str(me.id) in f}
    kept_file = next(f for f in me_files if ag_upload.storage_key.split("/")[-1] in f)
    other_files = {f for f in _files() if str(other.id) in f}
    me_id, other_id = me.id, other.id

    r = client.delete("/api/me/data", headers=h)
    assert r.status_code == 200 and r.json() == {"uploads_deleted": 2}

    db.expunge_all()
    for model in GONE[1:]:
        assert db.query(model).filter(model.customer_id == me_id).count() == 0, model
    assert [u.source for u in db.query(Upload).filter_by(customer_id=me_id)] == ["agreement"]
    assert db.query(ReviewItem).filter_by(customer_id=me_id).count() == 1  # the agreement's
    assert db.query(Agreement).filter_by(customer_id=me_id).count() == 1
    assert [v.display_name for v in db.query(Vendor).filter_by(customer_id=me_id)] == [
        "Brightway Cleaning"
    ]
    assert db.query(AuditLead).count() == 0  # the free audit with the same email is gone
    me = db.get(Customer, me_id)
    assert me is not None and me.subscription_status == "active"
    assert me.last_invoice_received_at is None
    assert db.query(ForwardingAlias).filter_by(customer_id=me_id).count() == 1
    assert client.get("/api/forwarding-address", headers=h).json()["address"] == alias
    assert _files() == other_files | {kept_file}
    assert db.query(Invoice).filter_by(customer_id=other_id).count() == 2

    # Starting again works, including the same file as before.
    ingest(db, me, CSV.format(n=1, m=10, q=5, t=50), "oct.csv")
    assert db.query(Invoice).filter_by(customer_id=me_id).count() == 1


def test_delete_data_works_without_a_subscription(client, db, make_customer, auth_headers):
    me = make_customer(email="me@ex.com", status="canceled")
    r = client.delete("/api/me/data", headers=auth_headers(me))
    assert r.status_code == 200 and r.json() == {"uploads_deleted": 0}


def test_delete_data_requires_sign_in(client):
    assert client.delete("/api/me/data").status_code == 401


def test_customers_cannot_delete_their_whole_account(client, make_customer, auth_headers):
    me = make_customer(email="me@ex.com")
    r = client.request(
        "DELETE", "/api/me", json={"confirm_email": "me@ex.com"}, headers=auth_headers(me)
    )
    assert r.status_code == 405
