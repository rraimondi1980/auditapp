"""Agreed prices: the four checks as pure functions (no DB)."""

from decimal import Decimal

from app.diff.agreements import (
    AgreementHistory,
    AgreementLineV,
    AgreementV,
    check_agreement,
    is_tax_line,
)
from app.diff.engine import diff_invoice
from app.diff.normalize import normalize_text
from tests.builders import base_from, cancelled, invoice, line


def agreed(desc, qty, unit_cents, id=None):
    ln = line(desc, qty if qty is not None else 1, unit_cents)
    return AgreementLineV(
        id=id or desc,
        fingerprint=ln.fingerprint,
        description=desc,
        description_norm=ln.description_norm,
        quantity=Decimal(str(qty)) if qty is not None else None,
        unit_price_cents=unit_cents,
    )


def agreement(*lines, billing="one_time", total=None, ref="PO-1042"):
    return AgreementV(
        id="ag1", billing_interval=billing, lines=list(lines), total_cents=total, reference=ref
    )


def flags(findings):
    return {f.flag: f for f in findings}


# --- above agreed price ---------------------------------------------------------------------


def test_above_agreed_price_one_time_amount():
    ag = agreement(agreed("Office cleaning, weekly visit", 4, 18500))
    found = flags(check_agreement(invoice(line("Office cleaning, weekly visit", 4, 21000)), ag))
    f = found["above_agreed_price"]
    assert f.one_time_impact_cents == 4 * 2500
    assert (f.monthly_impact_cents, f.annual_impact_cents) == (0, 0)
    assert f.agreement_id == "ag1" and f.old_value["unit_price_cents"] == 18500
    assert "agreed price $185.00" in f.description


def test_price_threshold_is_more_than_1pct_and_more_than_1_dollar():
    ag = agreement(agreed("Gloves", 10, 10000))
    # +0.9%: $9.00 over in total, but under 1% -> ignored
    assert not check_agreement(invoice(line("Gloves", 10, 10090)), ag)
    # +1.01%: $10.10 over -> flagged
    assert flags(check_agreement(invoice(line("Gloves", 10, 10101)), ag))["above_agreed_price"]
    # +20% but only $0.50 in total -> ignored (the $1 floor)
    small = agreement(agreed("Screws", 5, 50))
    assert not check_agreement(invoice(line("Screws", 5, 60)), small)
    # exactly $1.00 over is not "more than" $1
    one = agreement(agreed("Bolts", 1, 5000))
    assert not check_agreement(invoice(line("Bolts", 1, 5100)), one)


# --- more than ordered ----------------------------------------------------------------------


def test_more_than_ordered_counts_partial_invoices():
    ag = agreement(agreed("Paper cases", 40, 3000, id="l1"))
    hist = AgreementHistory(billed_qty={"l1": Decimal(30)})
    f = flags(check_agreement(invoice(line("Paper cases", 16, 3000)), ag, hist))[
        "more_than_ordered"
    ]
    assert f.new_value["extra_quantity"] == "6"
    assert f.one_time_impact_cents == 6 * 3000
    assert "46 billed so far, 40 ordered" in f.description
    # Still within the order: nothing.
    within = AgreementHistory(billed_qty={"l1": Decimal(20)})
    assert not check_agreement(invoice(line("Paper cases", 16, 3000)), ag, within)


def test_extra_units_are_not_double_counted_with_a_price_increase():
    ag = agreement(agreed("Paper cases", 10, 3000))
    found = flags(check_agreement(invoice(line("Paper cases", 12, 3500)), ag))
    assert found["above_agreed_price"].one_time_impact_cents == 12 * 500
    # The 2 extra units count at the agreed price; their +$5 each is already above.
    assert found["more_than_ordered"].one_time_impact_cents == 2 * 3000
    assert 12 * 500 + 2 * 3000 == 12 * 3500 - 10 * 3000


def test_rate_without_quantity_has_no_limit():
    ag = agreement(agreed("Labour per hour", None, 9500))
    assert not check_agreement(invoice(line("Labour per hour", 40, 9500)), ag)


# --- not on the agreement, tax --------------------------------------------------------------


def test_not_on_agreement_and_tax_lines_are_ignored():
    ag = agreement(agreed("Window cleaning", 1, 12000))
    inv = invoice(
        line("Window cleaning", 1, 12000),
        line("Admin fee", 1, 7500, position=1),
        line("Sales tax 8.25%", 1, 1609, position=2),
        line("Credit", 1, -500, position=3),
    )
    found = check_agreement(inv, ag)
    assert [f.flag for f in found] == ["not_on_agreement"]
    assert found[0].one_time_impact_cents == 7500 and "Admin fee" in found[0].description


def test_tax_line_detection():
    for text in ("Sales tax 8.25%", "GST/HST", "VAT 20%", "State sales tax", "Tax"):
        assert is_tax_line(normalize_text(text)), text
    for text in ("Tax preparation", "Taxi fare", "Window cleaning"):
        assert not is_tax_line(normalize_text(text)), text


# --- over the agreed total ------------------------------------------------------------------


def test_over_total_across_invoices():
    ag = agreement(agreed("Renovation", None, 850000), total=850000)
    hist = AgreementHistory(billed_cents=750000)
    inv = invoice(line("Renovation", 1, 220000))
    f = flags(check_agreement(inv, ag, hist))["over_agreed_total"]
    assert f.one_time_impact_cents == 120000
    assert f.fingerprint == "agreement:ag1"
    assert (
        "Billed $9,700.00 so far on PO-1042 against the agreed total of $8,500.00" in f.description
    )


def test_over_total_reports_only_what_line_findings_do_not_explain():
    ag = agreement(agreed("Drywall sheets", 100, 1500), total=150000)
    # 100 sheets at $18 instead of $15: $300 above price; the total is $300 over -> explained.
    found = flags(check_agreement(invoice(line("Drywall sheets", 100, 1800)), ag))
    assert found["above_agreed_price"].one_time_impact_cents == 30000
    assert "over_agreed_total" not in found

    # Labour at the agreed hourly rate but more hours than the quote's total allows: only the
    # overage the price finding doesn't explain is reported.
    ag = agreement(
        agreed("Drywall sheets", 100, 1500), agreed("Labour per hour", None, 9500), total=200000
    )
    inv = invoice(line("Drywall sheets", 100, 1800), line("Labour per hour", 20, 9500, position=1))
    found = flags(check_agreement(inv, ag))
    assert found["above_agreed_price"].one_time_impact_cents == 30000
    over = found["over_agreed_total"]
    assert over.one_time_impact_cents == (180000 + 190000) - 200000 - 30000
    assert "not explained by the other findings" in over.description
    # Every dollar billed over the agreed total is counted exactly once.
    assert sum(f.one_time_impact_cents for f in found.values()) == 370000 - 200000


def test_over_total_already_reported_is_not_reported_again():
    ag = agreement(agreed("Renovation", None, 100000), total=100000)
    hist = AgreementHistory(billed_cents=120000, over_total_reported_cents=20000)
    assert not check_agreement(invoice(line("Renovation", 1, 50)), ag, hist)  # under the $1 floor
    f = flags(check_agreement(invoice(line("Renovation", 1, 10000)), ag, hist))["over_agreed_total"]
    assert f.one_time_impact_cents == 10000


# --- recurring ------------------------------------------------------------------------------


def test_recurring_agreement_reports_monthly_per_invoice():
    ag = agreement(agreed("Cleaning seats", 10, 2200), billing="month", total=22000)
    hist = AgreementHistory(billed_qty={"Cleaning seats": Decimal(500)})  # ignored when recurring
    found = flags(check_agreement(invoice(line("Cleaning seats", 12, 2400)), ag, hist))
    assert found["above_agreed_price"].monthly_impact_cents == 12 * 200
    assert found["above_agreed_price"].annual_impact_cents == 12 * 200 * 12
    assert found["above_agreed_price"].one_time_impact_cents is None
    assert found["more_than_ordered"].monthly_impact_cents == 2 * 2200
    assert "over_agreed_total" not in found  # 28,800 - 22,000 is fully explained


def test_quarterly_agreement_converts_to_monthly():
    ag = agreement(agreed("Pest control visit", 1, 30000), billing="quarter")
    f = flags(check_agreement(invoice(line("Pest control visit", 1, 36000)), ag))
    assert f["above_agreed_price"].monthly_impact_cents == 2000


# --- interaction with the month-over-month rules ---------------------------------------------


def test_agreement_findings_replace_price_increase_new_item_and_seat_jump():
    prev = line("Cleaning seats", 10, 2000)
    ag = agreement(agreed("Cleaning seats", 10, 2000), billing="month")
    inv = invoice(line("Cleaning seats", 14, 2500), line("Admin fee", 1, 7500, position=1))
    without = {f.flag for f in diff_invoice(inv, [base_from(prev)], [], [])}
    assert {"price_increase", "seat_jump", "new_item"} <= without
    found = {f.flag for f in diff_invoice(inv, [base_from(prev)], [], [], agreement=ag)}
    assert found == {"above_agreed_price", "more_than_ordered", "not_on_agreement"}


def test_cancelled_item_ghost_charge_wins_over_agreement_findings():
    item = line("Cleaning seats", 10, 2000)
    ag = agreement(agreed("Something else", 1, 100))
    inv = invoice(line("Cleaning seats", 10, 2000))
    found = diff_invoice(inv, [base_from(item)], [cancelled(item.fingerprint)], [], agreement=ag)
    assert [f.flag for f in found] == ["ghost_charge"]
