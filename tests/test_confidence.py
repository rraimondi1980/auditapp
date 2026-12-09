from decimal import Decimal

from app.diff.confidence import (
    finding_confidence,
    finding_publishes,
    invoice_confidence,
    invoice_is_held,
    line_confidence,
    math_ok,
)
from app.diff.engine import save_findings
from app.diff.rules import Finding
from app.models import Diff, ReviewItem


def test_math_mismatch_lowers_confidence():
    fields = {"description": 98.0, "quantity": 95.0, "unit_price": 96.0, "total": 97.0}
    good = line_confidence(fields, math_ok=True)
    bad = line_confidence(fields, math_ok=False)
    assert good == 0.95
    assert bad == round(0.95 * 0.7, 3)
    assert bad < good


def test_math_check_tolerance():
    assert math_ok(Decimal(20), 2200, 44000)
    assert math_ok(Decimal(20), 2200, 44800)  # 1.8% off: within 2%
    assert not math_ok(Decimal(2), 440, 1000)


def test_missing_field_counts_as_half():
    assert line_confidence({"description": 99.0, "quantity": None}, True) == 0.5


def test_invoice_confidence_penalised_when_total_date_or_vendor_missing():
    assert (
        invoice_confidence(
            [0.9, 0.8], missing_total=False, missing_date=False, missing_vendor=False
        )
        == 0.85
    )
    assert (
        invoice_confidence([0.9, 0.8], missing_total=True, missing_date=False, missing_vendor=False)
        == 0.68
    )
    assert invoice_is_held(0.74) and not invoice_is_held(0.75)


def test_finding_confidence_formula():
    assert finding_confidence(0.9, 0.95, 0.9) == 0.81


def test_finding_at_0_79_goes_to_review_and_0_80_publishes(db, make_customer):
    from app.models import Invoice, Upload, Vendor

    assert not finding_publishes(0.79)
    assert finding_publishes(0.80)

    customer = make_customer()
    vendor = Vendor(customer_id=customer.id, display_name="Zoom", normalized_name="zoom")
    db.add(vendor)
    db.flush()
    upload = Upload(
        customer_id=customer.id,
        source="portal",
        filename="z.pdf",
        content_type="application/pdf",
        size_bytes=1,
        storage_key="k",
        sha256="x",
    )
    db.add(upload)
    db.flush()
    inv = Invoice(
        customer_id=customer.id,
        vendor_id=vendor.id,
        upload_id=upload.id,
        status="parsed",
        parser_confidence=Decimal("0.9"),
    )
    db.add(inv)
    db.flush()

    def finding(fp, conf):
        return Finding(
            flag="new_item",
            severity="low",
            fingerprint=fp,
            description="x",
            old_value={},
            new_value={},
            monthly_impact_cents=100,
            confidence=conf,
        )

    save_findings(db, inv, [finding("desc:a", 0.79), finding("desc:b", 0.80)])
    db.commit()
    by_fp = {d.fingerprint: d for d in db.query(Diff).all()}
    assert by_fp["desc:a"].status == "needs_review"
    assert by_fp["desc:b"].status == "published"
    reviews = db.query(ReviewItem).all()
    assert len(reviews) == 1
    assert reviews[0].diff_id == by_fp["desc:a"].id
    assert reviews[0].reason == "low_line_confidence"
