import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import select

from app.digest.builder import assemble, send_weekly_digest, should_send
from app.email import sender
from app.email.sender import OUTBOX
from app.jobs import digest as digest_job
from app.jobs import nudge as nudge_job
from app.models import Diff, Digest, EmailEvent, Invoice, Upload, Vendor

NOW = datetime(2026, 12, 14, 14, 0, tzinfo=UTC)
VENDOR = uuid.uuid4()


def _diff(flag, monthly, **kw):
    return Diff(
        id=uuid.uuid4(),
        vendor_id=kw.pop("vendor_id", VENDOR),
        flag=flag,
        fingerprint=kw.pop("fingerprint", f"desc:{flag}:{monthly}"),
        severity="high",
        description=f"{flag} {monthly}",
        old_value={},
        new_value={},
        monthly_impact_cents=monthly,
        annual_impact_cents=monthly * 12,
        confidence=Decimal("0.9"),
        status="published",
        **kw,
    )


# --- pure ---------------------------------------------------------------------------------


def test_findings_sort_by_dollar_impact_within_sections():
    diffs = [_diff("price_increase", 500), _diff("price_increase", 9000), _diff("new_item", 100)]
    content = assemble(diffs, {VENDOR: "Adobe"}, "https://x")
    headings = [h for h, _ in content.sections]
    assert headings == ["Price increases", "New items"]
    assert [i.monthly_impact_cents for i in content.sections[0][1]] == [9000, 500]
    assert content.sections[0][1][0].vendor == "Adobe"


def test_section_order_puts_renewals_last():
    diffs = [
        _diff("renewal_upcoming", 99999),
        _diff("new_item", 1),
        _diff("ghost_charge", 50),
        _diff("duplicate_charge", 70),
        _diff("seat_jump", 60),
    ]
    headings = [h for h, _ in assemble(diffs, {}, "").sections]
    assert headings == [
        "Ghost charges",
        "Seat-count changes",
        "Duplicate charges",
        "New items",
        "Upcoming renewals",
    ]


def test_totals_exclude_renewals():
    diffs = [_diff("ghost_charge", 4400), _diff("seat_jump", 6600), _diff("renewal_upcoming", 5750)]
    content = assemble(diffs, {}, "")
    assert content.total_monthly_cents == 11000
    assert content.total_annual_cents == 132000
    assert content.count == 3


def test_no_email_when_nothing_to_report():
    assert should_send(0, 0) is False
    assert should_send(0, 2) is True  # "All clear"
    assert should_send(3, 0) is True


# --- DB / sending ---------------------------------------------------------------------------


def _setup(db, customer, flags_and_amounts, invoice_age_days=10):
    vendor = Vendor(customer_id=customer.id, display_name="Microsoft 365", normalized_name="m365")
    db.add(vendor)
    db.flush()
    up = Upload(
        customer_id=customer.id,
        source="portal",
        filename="a.pdf",
        content_type="application/pdf",
        size_bytes=1,
        storage_key="k",
        sha256=str(uuid.uuid4()),
    )
    db.add(up)
    db.flush()
    inv = Invoice(
        customer_id=customer.id,
        vendor_id=vendor.id,
        upload_id=up.id,
        status="published",
        created_at=NOW - timedelta(days=invoice_age_days),
    )
    db.add(inv)
    db.flush()
    for flag, amount, status in flags_and_amounts:
        d = _diff(flag, amount, vendor_id=vendor.id)
        d.customer_id = customer.id
        d.invoice_id = inv.id
        d.status = status
        db.add(d)
    db.commit()
    return inv


def test_digest_sends_marks_and_excludes_review_and_renewals(db, make_customer):
    c = make_customer()
    _setup(
        db,
        c,
        [
            ("seat_jump", 6600, "published"),
            ("price_increase", 500, "published"),
            ("renewal_upcoming", 5750, "published"),
            ("ghost_charge", 99999, "needs_review"),  # never in a digest until approved
            ("new_item", 3200, "dismissed"),
        ],
    )
    dg = send_weekly_digest(db, c, NOW)
    assert dg.status == "sent"
    assert dg.diff_count == 3
    assert dg.total_monthly_impact_cents == 7100
    assert "InvoiceDrift found $71.00/month ($852.00/year) in changes this week." in dg.html
    assert len(OUTBOX) == 1 and OUTBOX[0].to == c.email
    marked = db.scalars(select(Diff).where(Diff.digest_id == dg.id)).all()
    assert len(marked) == 3
    assert "Unsubscribe" in dg.html and "waiting on review" in dg.text


def test_no_findings_and_no_invoices_skips_email(db, make_customer):
    c = make_customer()
    dg = send_weekly_digest(db, c, NOW)
    assert dg.status == "skipped"
    assert OUTBOX == []


def test_no_findings_but_invoice_this_week_sends_all_clear(db, make_customer):
    c = make_customer()
    _setup(db, c, [], invoice_age_days=2)
    dg = send_weekly_digest(db, c, NOW)
    assert dg.status == "sent"
    assert "all clear" in dg.subject.lower()


def test_send_failure_leaves_findings_for_next_run(db, make_customer, monkeypatch):
    c = make_customer()
    _setup(db, c, [("seat_jump", 6600, "published")])

    class Boom(sender.EmailSender):
        def send(self, email):
            raise sender.EmailError("postmark down")

    monkeypatch.setattr("app.digest.builder.send_email", lambda *a, **k: Boom().send(None))
    dg = send_weekly_digest(db, c, NOW)
    assert dg.status == "failed"
    assert db.scalar(select(Diff)).digest_id is None


def test_weekly_job_is_idempotent_within_a_week(db, make_customer):
    c = make_customer()
    _setup(db, c, [("seat_jump", 6600, "published")], invoice_age_days=1)
    assert digest_job.run(NOW)["sent"] == 1
    assert digest_job.run(NOW)["already"] == 1
    assert len(OUTBOX) == 1
    assert db.query(Digest).filter(Digest.status == "sent").count() == 1


def test_monthly_nudge_only_for_quiet_active_customers_once(db, make_customer):
    quiet = make_customer(email="quiet@example.com")
    make_customer(email="busy@example.com", last_invoice_received_at=NOW - timedelta(days=3))
    make_customer(email="unpaid@example.com", status="none")
    assert nudge_job.run(NOW) == 1
    assert OUTBOX[0].to == quiet.email
    assert "invoices+" in OUTBOX[0].text
    assert nudge_job.run(NOW) == 0  # email_events prevents a double send
    assert db.query(EmailEvent).filter(EmailEvent.kind == "nudge").count() == 1


def test_unsubscribe_link(client, db, make_customer):
    from app.digest.builder import unsubscribe_url

    c = make_customer()
    path = unsubscribe_url(c.id).split("8000", 1)[1]
    assert client.get(path).status_code == 200
    db.refresh(c)
    assert c.digest_enabled is False
    assert client.get(f"/api/unsubscribe?c={c.id}&t=bad").status_code == 400
