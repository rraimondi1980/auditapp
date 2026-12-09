"""Billing intervals: unknown = monthly, quarter/custom math, and customer overrides."""

from datetime import date

from sqlalchemy import select

from app.diff import rules
from app.diff.impact import monthly_equivalent, to_monthly
from app.models import Baseline, Diff, Expectation, LineItem
from app.parsing.normalize_output import infer_interval, normalize_interval
from tests.builders import expected_qty, invoice, line
from tests.helpers import ingest

HEADER = "vendor,invoice_number,invoice_date,description,quantity,unit_price,total\n"


# --- math -----------------------------------------------------------------------------------


def test_unknown_interval_is_treated_as_monthly():
    assert monthly_equivalent(4999, "unknown") == monthly_equivalent(4999, "month") == 4999


def test_quarterly_custom_and_one_time_monthly_equivalents():
    assert monthly_equivalent(30000, "quarter") == 10000
    assert monthly_equivalent(60000, "custom", 6) == 10000
    assert monthly_equivalent(240000, "custom", 24) == 10000
    assert monthly_equivalent(120000, "year") == 10000
    assert monthly_equivalent(50000, "one_time") == 0


def test_quarterly_is_detected_from_wording_and_period():
    assert normalize_interval("Quarterly") == "quarter"
    assert infer_interval("Backup storage, billed quarterly", None, None) == "quarter"
    assert infer_interval("Backup storage", date(2026, 10, 1), date(2026, 12, 31)) == "quarter"
    assert infer_interval("Backup storage", None, None) == "unknown"


def test_rules_use_custom_interval_length():
    ln = line("Datto backup appliance", 14, 6000, interval="custom")
    ln.interval_months = 6
    [f] = rules.ghost_charge(ln, invoice(ln), [expected_qty(ln.fingerprint, 10)])
    assert f.monthly_impact_cents == to_monthly(4 * 6000, "custom", 6) == 4000


# --- overrides through the API --------------------------------------------------------------


def _setup(client, db, make_customer, auth_headers):
    c = make_customer()
    ingest(db, c, HEADER + "Adobe,A-1,2026-10-03,Adobe Acrobat Pro,1,240.00,240.00\n", "oct.csv")
    return c, auth_headers(c)


def test_line_override_to_yearly_updates_line_baseline_and_sticks(
    client, db, make_customer, auth_headers
):
    c, h = _setup(client, db, make_customer, auth_headers)
    li = db.scalar(select(LineItem))
    assert li.billing_interval == "unknown" and li.monthly_equivalent_cents == 24000

    r = client.patch(f"/api/line-items/{li.id}", headers=h, json={"billing_interval": "yearly"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["billing_interval"] == "year"
    assert body["monthly_equivalent_cents"] == 2000
    assert body["interval_overridden"] is True

    db.expire_all()
    base = db.scalar(select(Baseline))
    assert (base.billing_interval, base.monthly_equivalent_cents) == ("year", 2000)
    exp = db.scalar(select(Expectation))
    assert exp.kind == "billing_interval" and exp.billing_interval == "year"

    # Next year's invoice for the same item is read as yearly too: same price, no findings.
    ingest(db, c, HEADER + "Adobe,A-2,2027-10-03,Adobe Acrobat Pro,1,240.00,240.00\n", "y2.csv")
    newest = db.scalars(select(LineItem).order_by(LineItem.created_at.desc())).first()
    assert newest.billing_interval == "year" and newest.monthly_equivalent_cents == 2000
    assert db.query(Diff).count() == 0


def test_custom_interval_needs_a_length(client, db, make_customer, auth_headers):
    c, h = _setup(client, db, make_customer, auth_headers)
    li = db.scalar(select(LineItem))
    url = f"/api/line-items/{li.id}"
    assert client.patch(url, headers=h, json={"billing_interval": "custom"}).status_code == 422
    bad = {"billing_interval": "monthly", "interval_months": 3}
    assert client.patch(url, headers=h, json=bad).status_code == 422
    assert client.patch(url, headers=h, json={"billing_interval": "weekly"}).status_code == 422
    ok = client.patch(url, headers=h, json={"billing_interval": "custom", "interval_months": 6})
    assert ok.status_code == 200
    assert ok.json()["monthly_equivalent_cents"] == 4000
    assert ok.json()["interval_months"] == 6


def test_expectation_can_set_interval(client, db, make_customer, auth_headers):
    c, h = _setup(client, db, make_customer, auth_headers)
    item = client.get("/api/items", headers=h).json()[0]
    r = client.post(
        "/api/expectations",
        headers=h,
        json={
            "vendor_id": item["vendor_id"],
            "fingerprint": item["fingerprint"],
            "kind": "billing_interval",
            "billing_interval": "quarterly",
        },
    )
    assert r.status_code == 201, r.text
    assert r.json()["billing_interval"] == "quarterly"
    item = client.get("/api/items", headers=h).json()[0]
    assert item["billing_interval"] == "quarter"
    assert item["monthly_cost_cents"] == 8000

    # An expected_quantity expectation can carry an interval too (custom, 6 months).
    r = client.post(
        "/api/expectations",
        headers=h,
        json={
            "vendor_id": item["vendor_id"],
            "fingerprint": item["fingerprint"],
            "kind": "expected_quantity",
            "expected_quantity": 1,
            "billing_interval": "custom",
            "interval_months": 6,
        },
    )
    assert r.status_code == 201, r.text
    assert r.json()["interval_months"] == 6
    item = client.get("/api/items", headers=h).json()[0]
    assert (item["billing_interval"], item["interval_months"]) == ("custom", 6)
    assert item["monthly_cost_cents"] == 4000


def test_billing_interval_kind_requires_interval(client, db, make_customer, auth_headers):
    c, h = _setup(client, db, make_customer, auth_headers)
    item = client.get("/api/items", headers=h).json()[0]
    r = client.post(
        "/api/expectations",
        headers=h,
        json={
            "vendor_id": item["vendor_id"],
            "fingerprint": item["fingerprint"],
            "kind": "billing_interval",
        },
    )
    assert r.status_code == 422
