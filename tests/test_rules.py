from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import select

from app.diff import rules
from app.diff.engine import diff_invoice
from app.diff.impact import monthly_equivalent
from app.models import Diff, Invoice, Upload
from tests.builders import base_from, cancelled, expected_qty, invoice, line

M365 = "Microsoft 365 Business Premium"


# --- price_increase -------------------------------------------------------------------------


def test_price_up_1_5_pct_is_not_flagged():
    old = line("Adobe Acrobat Pro", 1, 20000)
    new = line("Adobe Acrobat Pro", 1, 20300)  # +1.5%
    assert rules.price_increase(base_from(old), new, invoice(new), 1.0) == []


def test_price_up_2_5_pct_on_200_a_month_is_flagged():
    old = line("Adobe Acrobat Pro", 1, 20000)
    new = line("Adobe Acrobat Pro", 1, 20500)  # +2.5% on $200/month
    [f] = rules.price_increase(base_from(old), new, invoice(new), 1.0)
    assert f.flag == "price_increase"
    assert f.monthly_impact_cents == 500
    assert f.annual_impact_cents == 6000
    assert f.severity == "medium"


def test_price_impact_uses_new_quantity_and_severity_high_at_10_pct():
    old = line("Zoom Workplace Pro", 12, 1333)
    new = line("Zoom Workplace Pro", 12, 1500)  # +12.5%
    [f] = rules.price_increase(base_from(old), new, invoice(new), 1.0)
    assert f.monthly_impact_cents == 12 * (1500 - 1333)
    assert f.severity == "high"


def test_tiny_price_increase_below_one_dollar_impact_is_ignored():
    old = line("Antivirus endpoint", 1, 300)
    new = line("Antivirus endpoint", 1, 330)  # +10% but only $0.30/month
    assert rules.price_increase(base_from(old), new, invoice(new), 1.0) == []


# --- seat_jump ------------------------------------------------------------------------------


def test_seats_20_to_22_not_flagged():
    old, new = line(M365, 20, 2200), line(M365, 22, 2200)
    assert rules.seat_jump(base_from(old), new, invoice(new), 1.0, []) == []


def test_seats_20_to_23_flagged():
    old, new = line(M365, 20, 2200), line(M365, 23, 2200)
    [f] = rules.seat_jump(base_from(old), new, invoice(new), 1.0, [])
    assert f.flag == "seat_jump"
    assert f.monthly_impact_cents == 3 * 2200


def test_seats_going_down_not_flagged():
    old, new = line(M365, 25, 2200), line(M365, 18, 2200)
    assert rules.seat_jump(base_from(old), new, invoice(new), 1.0, []) == []


def test_seat_jump_mentions_expected_quantity():
    old, new = line(M365, 20, 2200), line(M365, 24, 2200)
    exps = [expected_qty(new.fingerprint, 20)]
    [f] = rules.seat_jump(base_from(old), new, invoice(new), 1.0, exps)
    assert "you told us you use 20" in f.description


# --- ghost_charge ---------------------------------------------------------------------------


def test_cancelled_item_still_billed_past_grace_is_a_ghost_charge():
    ln = line("Zoom Workplace Pro", 12, 1333)
    exp = cancelled(ln.fingerprint, on=date(2026, 11, 1))
    inv = invoice(ln, on=date(2026, 11, 1) + timedelta(days=36))
    [f] = rules.ghost_charge(ln, inv, [exp])
    assert f.flag == "ghost_charge"
    assert f.severity == "high"
    assert f.monthly_impact_cents == ln.monthly_equivalent_cents


def test_cancelled_item_within_grace_gives_nothing():
    ln = line("Zoom Workplace Pro", 12, 1333)
    exp = cancelled(ln.fingerprint, on=date(2026, 11, 1))
    inv = invoice(ln, on=date(2026, 11, 1) + timedelta(days=30))
    assert rules.ghost_charge(ln, inv, [exp]) == []


def test_whole_vendor_cancellation_matches_any_line():
    ln = line("Kaseya VSA endpoints", 40, 300)
    inv = invoice(ln, on=date(2027, 1, 15))
    [f] = rules.ghost_charge(ln, inv, [cancelled(None, on=date(2026, 11, 1))])
    assert f.flag == "ghost_charge"


def test_expected_quantity_10_with_14_billed_gives_ghost_of_4_units():
    ln = line(M365, 14, 2200)
    [f] = rules.ghost_charge(ln, invoice(ln), [expected_qty(ln.fingerprint, 10)])
    assert f.flag == "ghost_charge"
    assert f.monthly_impact_cents == 4 * 2200


def test_expected_quantity_ghost_suppresses_seat_jump_for_same_fingerprint():
    """Spec change: expected 10, previous 10, new 14 -> exactly one ghost_charge of 4 x unit
    price and no seat_jump (dedupe() in engine.py)."""
    prev = line(M365, 10, 2200)
    new = line(M365, 14, 2200)
    findings = diff_invoice(
        invoice(new),
        [base_from(prev)],
        [expected_qty(new.fingerprint, 10)],
        [],
        today=date(2027, 1, 1),
    )
    assert [f.flag for f in findings] == ["ghost_charge"]
    assert findings[0].monthly_impact_cents == 4 * 2200


# --- duplicate_charge -----------------------------------------------------------------------


def test_duplicate_lines_in_one_invoice():
    a = line("Dentrix Ascend Subscription", 1, 49900, position=0)
    b = line("Dentrix Ascend Subscription", 1, 49900, position=1)
    other = line("Dentrix eClaims", 1, 2500, position=2)
    [f] = rules.find_duplicates(invoice(a, b, other), [])
    assert f.flag == "duplicate_charge"
    assert f.severity == "high"
    assert f.monthly_impact_cents == 49900


def test_same_item_on_consecutive_monthly_invoices_is_not_a_duplicate():
    nov = line(
        "Acronis Cyber Protect Backup", 30, 350, period=(date(2026, 11, 1), date(2026, 11, 30))
    )
    dec = line(
        "Acronis Cyber Protect Backup", 30, 350, period=(date(2026, 12, 1), date(2026, 12, 31))
    )
    prior = invoice(nov, id="nov", on=date(2026, 11, 1), number="ACR-11")
    assert rules.find_duplicates(invoice(dec, on=date(2026, 12, 1), number="ACR-12"), [prior]) == []


def test_same_invoice_number_across_invoices_is_a_duplicate():
    a = line("Acronis Cyber Protect Backup", 30, 350)
    prior = invoice(a, id="first", number="ACR-11", on=date(2026, 11, 9))
    again = invoice(
        line("Acronis Cyber Protect Backup", 30, 350), number="ACR-11", on=date(2026, 11, 9)
    )
    [f] = rules.find_duplicates(again, [prior])
    assert f.monthly_impact_cents == 30 * 350


def test_different_file_with_same_invoice_number_is_stored_and_flagged(db, make_customer):
    """Spec change: invoice numbers are not unique. A different file with the same number from
    the same vendor is stored and flagged duplicate_charge; the identical file is ignored."""
    from tests.helpers import ingest

    customer = make_customer()
    header = "vendor,invoice_number,invoice_date,description,quantity,unit_price,total\n"
    row = "Acronis,ACR-11,2026-11-09,Acronis Cyber Protect Backup 30 devices,30,3.50,105.00\n"
    original = header + row
    resent = header + row.replace("3.50,105.00", "3.50,105.00 ")  # different bytes, same bill

    ingest(db, customer, original, "acronis-nov.csv")
    ingest(db, customer, original, "acronis-nov-copy.csv")  # identical file: sha256 dedupe
    ingest(db, customer, resent, "acronis-nov-resent.csv")

    assert db.scalar(select(Upload).where(Upload.filename == "acronis-nov-copy.csv")) is None
    invoices = db.scalars(select(Invoice).where(Invoice.invoice_number == "ACR-11")).all()
    assert len(invoices) == 2
    diffs = db.scalars(select(Diff)).all()
    assert [d.flag for d in diffs] == ["duplicate_charge"]
    assert diffs[0].monthly_impact_cents == 10500
    assert diffs[0].status == "published"


# --- new_item -------------------------------------------------------------------------------


def test_new_item_only_when_vendor_has_a_baseline():
    known = line(M365, 20, 2200)
    phone = line("Microsoft Teams Phone Standard", 4, 800, position=1)
    first = diff_invoice(invoice(known, phone), [], [], [], today=date(2027, 1, 1))
    assert first == []  # first invoice from a vendor: no noise
    later = diff_invoice(invoice(known, phone), [base_from(known)], [], [], today=date(2027, 1, 1))
    assert [f.flag for f in later] == ["new_item"]
    assert later[0].severity == "medium"  # $32/month >= $25


# --- renewal_upcoming -----------------------------------------------------------------------


def test_renewal_in_30_days_is_flagged_and_60_is_not():
    today = date(2026, 12, 9)
    soon = line(
        "Zoom Webinars 500 annual", 1, 69000, interval="year", renewal=today + timedelta(days=30)
    )
    later = line(
        "Zoom Webinars 500 annual", 1, 69000, interval="year", renewal=today + timedelta(days=60)
    )
    [f] = rules.renewal(soon, invoice(soon), None, today)
    assert f.flag == "renewal_upcoming"
    assert f.severity == "low"
    assert f.annual_impact_cents == 69000
    assert rules.renewal(later, invoice(later), None, today) == []


def test_renewal_from_yearly_period_end():
    today = date(2026, 12, 9)
    ln = line(
        "QuickBooks Online Advanced annual",
        1,
        220000,
        interval="year",
        period=(date(2026, 1, 10), date(2027, 1, 9)),
    )
    [f] = rules.renewal(ln, invoice(ln), None, today)
    assert f.new_value["renewal_date"] == "2027-01-09"


# --- monthly equivalents --------------------------------------------------------------------


def test_yearly_line_gives_right_monthly_equivalent():
    assert monthly_equivalent(120000, "year") == 10000
    assert monthly_equivalent(69000, "year") == 5750
    assert monthly_equivalent(4999, "month") == 4999
    assert monthly_equivalent(25000, "one_time") == 0
    ln = line("Adobe Creative Cloud All Apps annual", 1, 71988, interval="year")
    assert ln.monthly_equivalent_cents == 5999


def test_quantities_are_decimals_not_floats():
    ln = line(M365, "2.5", 1000)
    assert isinstance(ln.quantity, Decimal)
    assert ln.total_cents == 2500
