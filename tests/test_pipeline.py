import json
from datetime import date

from sqlalchemy import select

from app.models import Baseline, Diff, Invoice, LineItem, Vendor
from app.parsing.textract import expense_documents_to_invoices, pdf_page_count
from app.pipeline import build_line
from tests.conftest import FIXTURES
from tests.helpers import ingest


def test_three_months_of_invoices_end_to_end(db, make_customer):
    customer = make_customer(industry="dental")
    ingest(db, customer, (FIXTURES / "invoices_3_months.csv").read_text(), "export.csv")

    assert db.query(Invoice).count() == 15
    assert db.query(Vendor).count() == 5
    assert {i.status for i in db.query(Invoice)} == {"published"}

    found = {(d.flag, d.fingerprint): d for d in db.scalars(select(Diff))}
    seat = found[("seat_jump", "desc:microsoft 365 business premium")]
    assert seat.monthly_impact_cents == 3 * 2200
    exch = found[("price_increase", "desc:exchange online plan 1")]
    assert exch.monthly_impact_cents == 5 * 40 and exch.severity == "high"
    adobe = found[("price_increase", "desc:adobe acrobat pro")]
    assert adobe.monthly_impact_cents == 10 * 100 and adobe.severity == "medium"
    dup = found[("duplicate_charge", "desc:dentrix ascend subscription")]
    assert dup.monthly_impact_cents == 49900
    new = found[("new_item", "desc:microsoft teams phone standard")]
    assert new.monthly_impact_cents == 3200
    assert len(found) == 5, sorted(found)

    m365 = db.scalar(
        select(Baseline).where(Baseline.fingerprint == "desc:microsoft 365 business premium")
    )
    assert m365.quantity == 23 and m365.last_seen_on == date(2026, 12, 1)


def test_industry_never_changes_behavior(db, make_customer):
    a = make_customer(email="a@example.com", industry="msp")
    b = make_customer(email="b@example.com", industry="home")
    csv = (FIXTURES / "invoices_3_months.csv").read_text()
    ingest(db, a, csv, "a.csv")
    ingest(db, b, csv, "b.csv")

    def summary(c):
        return sorted(
            (d.flag, d.fingerprint, d.monthly_impact_cents)
            for d in db.scalars(select(Diff).where(Diff.customer_id == c.id))
        )

    assert summary(a) == summary(b) != []


def test_textract_output_maps_to_parsed_invoice():
    doc = json.loads((FIXTURES / "textract_m365.json").read_text())
    [inv] = expense_documents_to_invoices(doc["ExpenseDocuments"])
    assert inv.vendor_name == "Microsoft Corporation"
    assert inv.invoice_number == "E0100004"
    assert inv.invoice_date == date(2027, 1, 1)
    assert (inv.period_start, inv.period_end) == (date(2027, 1, 1), date(2027, 1, 31))
    assert inv.renewal_date == date(2027, 2, 15)
    assert inv.total_cents == 56000
    first, second = inv.lines
    assert first.quantity == 25 and first.unit_price_cents == 2200 and first.total_cents == 55000

    lv = build_line(first, inv)
    assert lv["fingerprint"] == "desc:microsoft 365 business premium"
    assert lv["billing_interval"] == "month"  # from the 31-day period
    assert lv["parser_confidence"] == 0.954  # min field confidence / 100
    assert lv["math_ok"]

    bad = build_line(second, inv)  # 2 x $4.40 != $10.00
    assert not bad["math_ok"]
    assert bad["parser_confidence"] == round(0.94 * 0.7, 3)


def test_pdf_page_count():
    one = b"%PDF-1.4 1 0 obj << /Type /Pages /Kids [2 0 R] >> 2 0 obj << /Type /Page >>"
    assert pdf_page_count(one) == 1
    assert pdf_page_count(one + b" 3 0 obj << /Type/Page >>") == 2


def test_spreadsheet_synonym_columns_get_lower_confidence(db, make_customer):
    customer = make_customer()
    csv = "Supplier,Date,Item,Qty,Price,Amount\nAdobe,2026-11-03,Acrobat Pro,10,20.99,209.90\n"
    ingest(db, customer, csv, "synonyms.csv")
    li = db.scalar(select(LineItem))
    assert float(li.parser_confidence) == 0.80
    assert li.total_cents == 20990
    inv = db.scalar(select(Invoice))
    assert inv.status == "published"  # 0.80 >= 0.75 invoice threshold


def test_low_confidence_invoice_is_held_and_not_diffed(db, make_customer):
    from app.models import ReviewItem

    customer = make_customer()
    # No vendor column and no vendor hint -> vendor_unresolved review, nothing diffed.
    ingest(db, customer, "description,total\nMystery charge,50.00\n", "mystery.csv")
    inv = db.scalar(select(Invoice))
    assert inv.status == "needs_review"
    assert db.scalar(select(ReviewItem)).reason == "vendor_unresolved"
    assert db.query(Baseline).count() == 0
