"""Agreed prices end to end: API, worker, matching, review queue, deletion, digest."""

from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from app.agreements import SUPERSEDED, refs_match
from app.deletion import delete_account
from app.digest.builder import send_weekly_digest
from app.jobs import worker
from app.models import Agreement, AgreementLine, Diff, Invoice, Upload
from app.parsing.base import InvoiceParser, ParsedInvoice, ParsedLine, ParseResult
from app.pipeline import store_upload
from tests.helpers import drain_worker, ingest

HEADER = "vendor,invoice number,invoice date,po number,description,quantity,unit price,total\n"


def invoice_csv(rows, number="INV-1", on="2026-11-30", po=""):
    """rows: (description, qty, unit dollars)."""
    out = HEADER
    for desc, qty, unit in rows:
        out += f'Brightway Cleaning,{number},{on},{po},"{desc}",{qty},{unit},{qty * unit}\n'
    return out


def agreement_body(**kw):
    body = {
        "vendor_name": "Brightway Cleaning",
        "reference": "PO-1042",
        "billing": "one_time",
        "lines": [
            {
                "description": "Office cleaning, weekly visit",
                "quantity": 4,
                "unit_price_cents": 18500,
            },
            {"description": "Window cleaning", "quantity": 1, "unit_price_cents": 12000},
        ],
        "confirm": True,
    }
    body.update(kw)
    return body


@pytest.fixture
def owner(make_customer, auth_headers):
    c = make_customer()
    return c, auth_headers(c)


def create(client, headers, **kw):
    r = client.post("/api/agreements", headers=headers, json=agreement_body(**kw))
    assert r.status_code == 201, r.text
    return r.json()


def findings(db, **where):
    q = select(Diff)
    for k, v in where.items():
        q = q.where(getattr(Diff, k) == v)
    return {d.flag: d for d in db.scalars(q)}


# --- creating and confirming ----------------------------------------------------------------


def test_confirm_requires_billing_vendor_and_lines(client, owner):
    _, h = owner
    r = client.post("/api/agreements", headers=h, json=agreement_body(billing=None))
    assert r.status_code == 422 and "one-time or recurring" in r.json()["detail"]
    r = client.post("/api/agreements", headers=h, json=agreement_body(vendor_name=""))
    assert r.status_code == 422 and "vendor" in r.json()["detail"]
    r = client.post("/api/agreements", headers=h, json=agreement_body(lines=[]))
    assert r.status_code == 422 and "at least one line" in r.json()["detail"]
    # Saving without confirming is fine (a draft).
    r = client.post("/api/agreements", headers=h, json=agreement_body(billing=None, confirm=False))
    assert r.status_code == 201 and r.json()["state"] == "draft"


def test_manual_agreement_is_open_with_total_from_lines(client, owner):
    _, h = owner
    ag = create(client, h)
    assert (ag["state"], ag["billing"], ag["total_cents"]) == (
        "open",
        "one_time",
        4 * 18500 + 12000,
    )
    assert [ln["quantity"] for ln in ag["lines"]] == ["4", "1"]
    assert client.get("/api/agreements", headers=h).json()[0]["id"] == ag["id"]


def test_needs_a_subscription(client, make_customer, auth_headers):
    unpaid = make_customer(status="none")
    assert client.get("/api/agreements", headers=auth_headers(unpaid)).status_code == 402


# --- matching and findings ------------------------------------------------------------------


def test_invoice_matched_by_po_number_gets_one_time_findings(client, db, owner):
    c, h = owner
    ag = create(client, h)
    csv = invoice_csv(
        [
            ("Office cleaning, weekly visit", 4, 210),
            ("Window cleaning", 1, 120),
            ("Admin fee", 1, 75),
        ],
        po="1042",
    )
    ingest(db, c, csv)
    inv = db.scalar(select(Invoice))
    assert inv.po_number == "1042" and str(inv.agreement_id) == ag["id"]
    found = findings(db)
    # Billed $1,035 vs the agreed $860: the $175 over is fully explained by the two findings,
    # so there is no separate "over the agreed total".
    assert set(found) == {"above_agreed_price", "not_on_agreement"}
    assert found["above_agreed_price"].one_time_impact_cents == 4 * 2500
    assert found["above_agreed_price"].monthly_impact_cents == 0
    assert found["not_on_agreement"].one_time_impact_cents == 7500
    assert all(d.status == "published" and str(d.agreement_id) == ag["id"] for d in found.values())

    listed = client.get("/api/agreements", headers=h).json()[0]
    assert listed["invoice_count"] == 1 and listed["finding_count"] == 2
    assert listed["findings_one_time_cents"] == 10000 + 7500
    api = client.get("/api/diffs", headers=h).json()
    assert api[0]["one_time_impact_cents"] == 10000  # largest first


def test_partial_invoices_add_up_and_agreement_becomes_fully_billed(client, db, owner):
    c, h = owner
    ag = create(
        client, h, lines=[{"description": "Paper cases", "quantity": 40, "unit_price_cents": 3000}]
    )
    ingest(
        db, c, invoice_csv([("Paper cases", 30, 30)], number="A1", on="2026-11-01", po="PO 1042")
    )
    assert not findings(db)
    ingest(
        db, c, invoice_csv([("Paper cases", 16, 30)], number="A2", on="2026-11-15", po="PO 1042")
    )
    found = findings(db)
    assert found["more_than_ordered"].one_time_impact_cents == 6 * 3000
    # The 6 extra cases are explained, so nothing is reported for the total.
    assert "over_agreed_total" not in found
    state = client.get(f"/api/agreements/{ag['id']}", headers=h).json()
    assert (state["state"], state["closed_reason"]) == ("closed", "fully_billed")
    assert state["billed_cents"] == 46 * 3000 and len(state["invoices"]) == 2


def test_fallback_match_needs_exactly_one_open_agreement_and_no_other_po(client, db, owner):
    c, h = owner
    ag = create(client, h, reference=None, valid_from="2026-11-01", valid_until="2026-12-31")
    ingest(db, c, invoice_csv([("Window cleaning", 1, 150)], number="B1"))
    assert (
        str(db.scalar(select(Invoice).where(Invoice.invoice_number == "B1")).agreement_id)
        == ag["id"]
    )

    # An invoice naming a PO we don't have is not matched.
    ingest(db, c, invoice_csv([("Window cleaning", 1, 150)], number="B2", po="7777"))
    assert db.scalar(select(Invoice).where(Invoice.invoice_number == "B2")).agreement_id is None

    # Outside the dates: not matched.
    ingest(db, c, invoice_csv([("Window cleaning", 1, 150)], number="B3", on="2027-02-01"))
    assert db.scalar(select(Invoice).where(Invoice.invoice_number == "B3")).agreement_id is None

    # Two open agreements for the vendor: ambiguous, not matched.
    create(client, h, reference=None)
    ingest(db, c, invoice_csv([("Window cleaning", 1, 150)], number="B4", on="2026-12-01"))
    assert db.scalar(select(Invoice).where(Invoice.invoice_number == "B4")).agreement_id is None


def test_closed_agreement_is_not_matched_and_can_be_reopened(client, db, owner):
    c, h = owner
    ag = create(client, h, reference=None)
    r = client.post(f"/api/agreements/{ag['id']}/close", headers=h).json()
    assert (r["state"], r["closed_reason"]) == ("closed", "by_you")
    ingest(db, c, invoice_csv([("Window cleaning", 1, 150)], number="C1"))
    assert db.scalar(select(Invoice)).agreement_id is None
    assert client.post(f"/api/agreements/{ag['id']}/reopen", headers=h).json()["state"] == "open"


def test_ended_agreement_still_matches_by_po_number(client, db, owner):
    c, h = owner
    ag = create(client, h, valid_until="2026-10-31")
    assert client.get(f"/api/agreements/{ag['id']}", headers=h).json()["closed_reason"] == "ended"
    ingest(db, c, invoice_csv([("Window cleaning", 1, 150)], po="PO-1042"))
    assert str(db.scalar(select(Invoice)).agreement_id) == ag["id"]


def test_recurring_agreement_reports_monthly_amounts(client, db, owner):
    c, h = owner
    create(
        client,
        h,
        reference=None,
        billing="monthly",
        lines=[{"description": "Uniform rental", "quantity": 12, "unit_price_cents": 950}],
    )
    ingest(db, c, invoice_csv([("Uniform rental", 14, 9.5)]))
    f = findings(db)["more_than_ordered"]
    assert (f.monthly_impact_cents, f.annual_impact_cents, f.one_time_impact_cents) == (
        1900,
        22800,
        None,
    )


# --- confirming checks invoices that already arrived ----------------------------------------


def test_confirming_checks_existing_invoices_and_replaces_price_increase(client, db, owner):
    c, h = owner
    ingest(
        db,
        c,
        invoice_csv([("Office cleaning, weekly visit", 4, 185)], number="D1", on="2026-10-31"),
    )
    ingest(
        db,
        c,
        invoice_csv([("Office cleaning, weekly visit", 4, 210)], number="D2", on="2026-11-30"),
    )
    before = findings(db)
    assert before["price_increase"].status == "published"

    ag = create(
        client,
        h,
        reference=None,
        billing="monthly",
        lines=[
            {
                "description": "Office cleaning, weekly visit",
                "quantity": 4,
                "unit_price_cents": 18500,
            }
        ],
    )
    r = client.get(f"/api/agreements/{ag['id']}", headers=h).json()
    assert r["invoice_count"] == 2
    db.expire_all()
    after = findings(db)
    assert after["above_agreed_price"].monthly_impact_cents == 4 * 2500
    pi = after["price_increase"]
    assert (pi.status, pi.dismissed_reason) == ("dismissed", SUPERSEDED)


# --- uploading a quote, the worker and the review queue -------------------------------------


QUOTE_CSV = (
    "vendor,quote number,description,quantity,unit price,total\n"
    "Brightway Cleaning,Q-88,Deep clean,1,450.00,450.00\n"
    "Brightway Cleaning,Q-88,Carpet shampoo,3,80.00,240.00\n"
)


def test_uploaded_quote_is_read_into_a_draft_then_confirmed(client, db, owner):
    c, h = owner
    files = [("files", ("quote.csv", QUOTE_CSV.encode(), "text/csv"))]
    r = client.post("/api/agreements/upload", headers=h, files=files)
    assert r.status_code == 202 and r.json()["agreements"][0]["status"] == "queued"
    ag_id = r.json()["agreements"][0]["id"]
    assert client.get("/api/agreements", headers=h).json()[0]["state"] == "reading"
    # Not an invoice: last-received stays empty and the file isn't on the Invoices page.
    db.refresh(c)
    assert c.last_invoice_received_at is None
    assert client.get("/api/uploads", headers=h).json() == []

    drain_worker()
    draft = client.get(f"/api/agreements/{ag_id}", headers=h).json()
    assert draft["state"] == "draft" and draft["vendor_name"] == "Brightway Cleaning"
    assert draft["total_cents"] == 45000 + 24000
    assert [
        (ln["description"], ln["quantity"], ln["unit_price_cents"]) for ln in draft["lines"]
    ] == [
        ("Deep clean", "1", 45000),
        ("Carpet shampoo", "3", 8000),
    ]
    assert db.query(Invoice).count() == 0  # never turned into an invoice

    lines = [
        {k: ln[k] for k in ("description", "quantity", "unit_price_cents")} for ln in draft["lines"]
    ]
    r = client.put(
        f"/api/agreements/{ag_id}",
        headers=h,
        json={"billing": "one_time", "lines": lines, "confirm": True},
    )
    assert r.status_code == 200 and r.json()["state"] == "open"

    # Same file again: reported as a duplicate, not a second agreement.
    again = client.post("/api/agreements/upload", headers=h, files=files).json()["agreements"][0]
    assert again["status"] == "duplicate" and again["id"] == ag_id


def test_quote_number_on_spreadsheet_quote_is_the_reference(client, db, owner):
    _, h = owner
    client.post(
        "/api/agreements/upload",
        headers=h,
        files=[("files", ("q.csv", QUOTE_CSV.encode(), "text/csv"))],
    )
    drain_worker()
    assert client.get("/api/agreements", headers=h).json()[0]["reference"] == "Q-88"


def test_file_already_uploaded_as_invoice_is_refused(client, db, owner):
    c, h = owner
    ingest(db, c, QUOTE_CSV, "same.csv")
    r = client.post(
        "/api/agreements/upload",
        headers=h,
        files=[("files", ("same.csv", QUOTE_CSV.encode(), "text/csv"))],
    )
    assert r.json()["agreements"][0]["status"] == "rejected"


class LowConfidence(InvoiceParser):
    name = "textract"

    def parse(self, data, **kw):
        line = ParsedLine(
            description="Deep clean",
            quantity=None,
            unit_price_cents=45000,
            total_cents=45000,
            field_confidence={"description": 60.0, "unit_price": 55.0, "total": 58.0},
        )
        return ParseResult(invoices=[ParsedInvoice(vendor_name="Brightway", lines=[line])])


def test_low_confidence_read_goes_to_admin_review_first(
    client, db, owner, make_customer, auth_headers, monkeypatch
):
    c, h = owner
    monkeypatch.setattr(worker, "get_parser", lambda name: LowConfidence())
    pdf = b"%PDF-1.4 1 0 obj << /Type /Page >> %%EOF"
    r = client.post(
        "/api/agreements/upload", headers=h, files=[("files", ("q.pdf", pdf, "application/pdf"))]
    )
    ag_id = r.json()["agreements"][0]["id"]
    drain_worker()
    ag = client.get(f"/api/agreements/{ag_id}", headers=h).json()
    assert ag["state"] == "needs_review"
    assert ag["lines"][0]["quantity"] == "1"  # a lump sum
    # The customer can't confirm until it has been checked.
    assert (
        client.put(f"/api/agreements/{ag_id}", headers=h, json={"confirm": True}).status_code == 409
    )

    admin = make_customer(email="admin@example.com", is_admin=True)
    ah = auth_headers(admin)
    queue = client.get("/api/admin/review", headers=ah).json()
    item = next(i for i in queue if i["reason"] == "low_agreement_confidence")
    assert item["agreement"]["lines"][0]["description"] == "Deep clean"
    line_id = item["agreement"]["lines"][0]["id"]
    r = client.post(
        f"/api/admin/review/{item['id']}/resolve",
        headers=ah,
        json={
            "action": "edit",
            "corrected": {
                "vendor_name": "Brightway Cleaning",
                "lines": [{"id": line_id, "unit_price_cents": 42500, "total_cents": 42500}],
            },
        },
    )
    assert r.status_code == 200 and r.json()["agreement_status"] == "draft"
    draft = client.get(f"/api/agreements/{ag_id}", headers=h).json()
    assert draft["state"] == "draft" and draft["vendor_name"] == "Brightway Cleaning"
    assert draft["lines"][0]["unit_price_cents"] == 42500


def test_unreadable_document_fails_and_can_be_typed_in(client, db, owner, monkeypatch):
    c, h = owner

    class Empty(InvoiceParser):
        name = "textract"

        def parse(self, data, **kw):
            return ParseResult(invoices=[])

    monkeypatch.setattr(worker, "get_parser", lambda name: Empty())
    r = client.post(
        "/api/agreements/upload",
        headers=h,
        files=[("files", ("x.pdf", b"%PDF-1.4", "application/pdf"))],
    )
    ag_id = r.json()["agreements"][0]["id"]
    drain_worker()
    assert client.get(f"/api/agreements/{ag_id}", headers=h).json()["state"] == "failed"
    r = client.put(f"/api/agreements/{ag_id}", headers=h, json=agreement_body())
    assert r.status_code == 200 and r.json()["state"] == "open"


# --- deleting -------------------------------------------------------------------------------


def test_deleting_an_agreement_removes_its_findings_and_file_but_keeps_invoices(client, db, owner):
    c, h = owner
    client.post(
        "/api/agreements/upload",
        headers=h,
        files=[("files", ("q.csv", QUOTE_CSV.encode(), "text/csv"))],
    )
    drain_worker()
    ag_id = client.get("/api/agreements", headers=h).json()[0]["id"]
    client.put(f"/api/agreements/{ag_id}", headers=h, json={"billing": "one_time", "confirm": True})
    ingest(db, c, invoice_csv([("Deep clean", 1, 500)], po="Q-88"))
    assert findings(db)["above_agreed_price"]

    assert client.delete(f"/api/agreements/{ag_id}", headers=h).status_code == 204
    db.expire_all()
    assert db.query(Agreement).count() == 0 and db.query(AgreementLine).count() == 0
    assert not findings(db, flag="above_agreed_price")
    inv = db.scalar(select(Invoice))
    assert inv is not None and inv.agreement_id is None
    assert db.scalar(select(Upload).where(Upload.source == "agreement")) is None


def test_account_deletion_removes_agreements(client, db, owner):
    c, h = owner
    create(client, h)
    store_upload(
        db, c, data=b"x", filename="q.pdf", content_type="application/pdf", source="agreement"
    )
    db.commit()
    delete_account(db, c, cancel_billing=lambda _id: None)
    db.expire_all()
    assert db.query(Agreement).count() == 0 and db.query(Upload).count() == 0


# --- digest ---------------------------------------------------------------------------------


def test_digest_totals_one_time_overcharges_separately(client, db, owner):
    c, h = owner
    create(client, h)
    ingest(db, c, invoice_csv([("Window cleaning", 1, 150)], po="1042"))
    dg = send_weekly_digest(db, c, datetime(2026, 12, 7, tzinfo=UTC))
    assert dg.status == "sent"
    assert (dg.total_monthly_impact_cents, dg.total_one_time_cents) == (0, 3000)
    assert "found $30.00 in overcharges" in dg.subject
    assert "$30.00 in one-time overcharges" in dg.text
    assert "Above agreed price" in dg.html and "one-time overcharge" in dg.html
    assert "action=cancelled" not in dg.html  # "I cancelled this" makes no sense for a one-off


# --- references -----------------------------------------------------------------------------


def test_reference_matching():
    assert refs_match("PO-1042", "1042") and refs_match("po 1042", "PO#1042")
    assert refs_match("Q-1042", "1042") and refs_match("Quote 00881", "00881")
    assert not refs_match("PO-1042", "1043") and not refs_match("12", "PO12")
    assert not refs_match(None, "1042") and not refs_match("noble1", "ble1")
