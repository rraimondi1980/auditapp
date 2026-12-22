import uuid
from datetime import timedelta
from pathlib import Path

from sqlalchemy import select

from app.audit import cleanup_unconverted, convert_leads_for, finish_unanswered, spend_lines
from app.email.sender import OUTBOX
from app.models import AuditLead, Customer, Diff, Expectation, Invoice, Upload
from app.models.base import utcnow
from tests.helpers import drain_worker

HEADER = (
    "vendor,invoice_number,invoice_date,description,quantity,unit_price,total,"
    "billing_interval,currency\n"
)


def _audit(client, csv_rows: str, email="lead@example.com", industry="dental", use=None) -> dict:
    """Run a free audit. use: {item description: how many they use}, "skip", or None to stop at
    the question (items not in the dict are all in use)."""
    token = client.post("/api/audit/start", json={"email": email, "industry": industry}).json()[
        "audit_token"
    ]
    files = [("files", ("invoices.csv", (HEADER + csv_rows).encode(), "text/csv"))]
    assert client.post(f"/api/audit/{token}/upload", files=files).status_code == 202
    assert client.post(f"/api/audit/{token}/finish").status_code == 202
    drain_worker()
    result = client.get(f"/api/audit/{token}").json()
    if use is not None:
        assert result["status"] == "asking"
        answers = (
            []
            if use == "skip"
            else [
                {"id": s["id"], "used": use.get(s["description"], s["quantity"])}
                for s in result["seats"]
            ]
        )
        r = client.post(f"/api/audit/{token}/usage", json={"answers": answers})
        assert r.status_code == 200, r.text
        assert r.json() == {"status": "done"}
        result = client.get(f"/api/audit/{token}").json()
    result["token"] = token
    return result


# --- recurring monthly spend (spec change) ---------------------------------------------------


def test_three_monthly_invoices_of_100_give_100_a_month_not_300(client):
    rows = "".join(
        f"Zoom,Z-{m},2026-{m:02d}-05,Zoom Workplace Pro,1,100.00,100.00,monthly,USD\n"
        for m in (9, 10, 11)
    )
    r = _audit(client, rows)
    assert r["status"] == "done"
    assert r["recurring_monthly_cents"] == {"USD": 10000}
    assert r["vendor_count"] == 1


def test_yearly_1200_line_gives_100_a_month(client):
    rows = "QuickBooks,QB-1,2026-10-10,QuickBooks Online Advanced,1,1200.00,1200.00,annual,USD\n"
    assert _audit(client, rows)["recurring_monthly_cents"] == {"USD": 10000}


def test_one_time_charge_is_excluded(client):
    rows = (
        "Clio,C-1,2026-11-01,Clio Manage,1,100.00,100.00,monthly,USD\n"
        "Clio,C-1,2026-11-01,Data migration setup,1,500.00,500.00,one-time,USD\n"
    )
    r = _audit(client, rows)
    assert r["recurring_monthly_cents"] == {"USD": 10000}


def test_usd_and_cad_invoices_produce_separate_totals(client):
    rows = (
        "Adobe,A-1,2026-11-03,Adobe Acrobat Pro,2,20.00,40.00,monthly,USD\n"
        "AppFolio,AF-1,2026-11-04,AppFolio Property Manager,1,300.00,300.00,monthly,CAD\n"
    )
    r = _audit(client, rows, use={})
    assert r["recurring_monthly_cents"] == {"USD": 4000, "CAD": 30000}
    assert r["vendor_count"] == 2


def test_spend_lines_wording():
    assert spend_lines({"USD": 428000}, 7) == [
        "You're paying $4,280/month ($51,360/year) across 7 vendors."
    ]
    two = spend_lines({"USD": 428000, "CAD": 100000}, 7)
    assert two == [
        "You're paying $4,280/month ($51,360/year) in USD",
        "You're paying $1,000/month ($12,000/year) in CAD, across 7 vendors.",
    ]


# --- headline number and privacy -------------------------------------------------------------


def test_overpayment_counts_duplicates_and_price_increases_only(client):
    rows = (
        # Price +10% from November: $10/month x 2 invoices (Nov, Dec) = $20
        "Adobe,A-9,2026-10-03,Adobe Acrobat Pro,1,100.00,100.00,monthly,USD\n"
        "Adobe,A-10,2026-11-03,Adobe Acrobat Pro,1,110.00,110.00,monthly,USD\n"
        "Adobe,A-11,2026-12-03,Adobe Acrobat Pro,1,110.00,110.00,monthly,USD\n"
        # Duplicate line on one invoice: $49 in full
        "Dentrix,D-1,2026-11-07,Dentrix eClaims,1,49.00,49.00,monthly,USD\n"
        "Dentrix,D-1,2026-11-07,Dentrix eClaims,1,49.00,49.00,monthly,USD\n"
        # Seat jump: listed "to review", not in the headline
        "Microsoft,M-1,2026-10-01,Microsoft 365 Business Premium,10,22.00,220.00,monthly,USD\n"
        "Microsoft,M-2,2026-11-01,Microsoft 365 Business Premium,15,22.00,330.00,monthly,USD\n"
    )
    r = _audit(client, rows, use={})
    assert r["overpayment_cents"] == 2000 + 4900
    assert r["counts"] == {"price_increase": 1, "duplicate_charge": 1, "seat_jump": 1}
    # Never line-level details before subscribing.
    assert set(r) == {
        "status",
        "overpayment_cents",
        "counts",
        "recurring_monthly_cents",
        "vendor_count",
        "cta_url",
        "usage",
        "seats",
        "token",
    }
    assert r["seats"] == []
    mail = OUTBOX[-1]
    assert mail.to == "lead@example.com"
    assert "across 3 vendors" in mail.text
    assert "Potential overpayment found: $69" in mail.text
    assert "creep up quietly" in mail.text


def test_zero_result_still_shows_spend_and_no_overpayment_copy(client):
    rows = "Zoom,Z-1,2026-11-05,Zoom Workplace Pro,1,100.00,100.00,monthly,USD\n"
    r = _audit(client, rows)
    assert r["overpayment_cents"] == 0
    text = OUTBOX[-1].text
    assert "You're paying $100/month ($1,200/year) across 1 vendor." in text
    assert "No overpayments found in these invoices" in text


def test_result_hidden_until_done_and_limits(client):
    token = client.post("/api/audit/start", json={"email": "x@example.com"}).json()["audit_token"]
    r = client.get(f"/api/audit/{token}").json()
    assert r["status"] == "collecting" and r["overpayment_cents"] is None
    assert client.post(f"/api/audit/{token}/finish").status_code == 400  # no files yet
    too_many = [("files", (f"{i}.csv", f"x{i}".encode(), "text/csv")) for i in range(13)]
    assert client.post(f"/api/audit/{token}/upload", files=too_many).status_code == 400


def test_audit_customer_cannot_log_in(client, db):
    _audit(client, "Zoom,Z-1,2026-11-05,Zoom Pro,1,10.00,10.00,monthly,USD\n")
    audit_customer = db.scalar(select(Customer).where(Customer.kind == "audit"))
    from app.security import create_jwt

    headers = {"Authorization": f"Bearer {create_jwt(audit_customer.id)}"}
    assert client.get("/api/me", headers=headers).status_code == 401


# --- "How many do you actually use?" ----------------------------------------------------------

SEATS = (
    "Microsoft,M-1,2026-10-01,Microsoft 365 Business Premium,12,22.00,264.00,monthly,USD\n"
    "Microsoft,M-2,2026-11-01,Microsoft 365 Business Premium,12,22.00,264.00,monthly,USD\n"
)
M365 = "Microsoft 365 Business Premium"


def test_audit_asks_how_many_and_shows_only_what_is_billed(client):
    rows = SEATS + (
        "Zoom,Z-1,2026-11-05,Zoom Workplace Pro,1,100.00,100.00,monthly,USD\n"  # just one
        "Clio,C-1,2026-11-01,Training session,3,50.00,150.00,one-time,USD\n"  # not recurring
        "Clio,C-1,2026-11-01,Clio Manage hours,2.5,50.00,125.00,monthly,USD\n"  # not whole
        "Twilio,T-1,2026-11-01,Text messages,4000,0.01,40.00,monthly,USD\n"  # metered
    )
    sent = len(OUTBOX)
    r = _audit(client, rows)
    assert r["status"] == "asking"
    assert [{k: v for k, v in s.items() if k != "id"} for s in r["seats"]] == [
        {"vendor": "Microsoft", "description": M365, "quantity": 12}
    ]
    # Nothing about the result yet, and no email.
    assert r["overpayment_cents"] is None and r["counts"] == {}
    assert r["recurring_monthly_cents"] == {}
    assert len(OUTBOX) == sent


def test_unused_seats_count_once_for_the_latest_bill(client, db):
    r = _audit(client, SEATS, use={M365: 8})
    assert r["overpayment_cents"] == 4 * 2200  # not once per invoice
    assert r["counts"] == {"ghost_charge": 1}
    assert r["usage"] == "answered" and r["seats"] == []
    assert "Potential overpayment found: $88" in OUTBOX[-1].text
    assert "aren't counted here" not in OUTBOX[-1].text
    exp = db.scalar(select(Expectation))
    assert exp.kind == "expected_quantity" and exp.expected_quantity == 8


def test_unused_seats_replace_the_seat_jump_on_the_same_bill(client):
    rows = (
        "Microsoft,M-1,2026-10-01,Microsoft 365 Business Premium,10,22.00,220.00,monthly,USD\n"
        "Microsoft,M-2,2026-11-01,Microsoft 365 Business Premium,15,22.00,330.00,monthly,USD\n"
    )
    r = _audit(client, rows, use={M365: 9})
    assert r["counts"] == {"ghost_charge": 1}
    assert r["overpayment_cents"] == 6 * 2200


def test_price_rise_on_unused_seats_is_not_counted_twice(client):
    rows = (
        "Microsoft,M-1,2026-10-01,Microsoft 365 Business Premium,10,20.00,200.00,monthly,USD\n"
        "Microsoft,M-2,2026-11-01,Microsoft 365 Business Premium,10,25.00,250.00,monthly,USD\n"
    )
    r = _audit(client, rows, use={M365: 6})
    # $5 more on all 10, plus 4 unused at the old $20.
    assert r["overpayment_cents"] == 5000 + 8000
    assert r["counts"] == {"price_increase": 1, "ghost_charge": 1}


def test_skipping_still_gives_a_result_and_can_be_answered_later(client):
    sent = len(OUTBOX)
    r = _audit(client, SEATS, use="skip")
    assert r["status"] == "done" and r["usage"] == "skipped"
    assert r["overpayment_cents"] == 0
    assert "you haven't told us how many you use" in OUTBOX[-1].text
    url = f"/api/audit/{r['token']}/usage"
    answers = [{"id": r["seats"][0]["id"], "used": 0}]
    assert client.post(url, json={"answers": answers}).json() == {"status": "done"}
    after = client.get(f"/api/audit/{r['token']}").json()
    assert after["overpayment_cents"] == 12 * 2200 and after["seats"] == []
    assert client.post(url, json={"answers": answers}).status_code == 409  # answered already
    assert len(OUTBOX) == sent + 1  # the result is emailed once


def test_unanswered_audit_finishes_after_30_minutes(client, db):
    r = _audit(client, SEATS)
    assert finish_unanswered(db, utcnow() + timedelta(minutes=29)) == 0
    assert finish_unanswered(db, utcnow() + timedelta(minutes=31)) == 1
    assert finish_unanswered(db, utcnow() + timedelta(minutes=31)) == 0
    after = client.get(f"/api/audit/{r['token']}").json()
    assert after["status"] == "done" and after["usage"] == "no_reply"
    assert after["recurring_monthly_cents"] == {"USD": 26400}
    assert "you haven't told us how many you use" in OUTBOX[-1].text


def test_usage_answers_are_checked(client):
    r = _audit(client, SEATS)
    url = f"/api/audit/{r['token']}/usage"
    good = r["seats"][0]["id"]
    assert client.post(url, json={"answers": [{"id": good, "used": -1}]}).status_code == 422
    other = [{"id": good, "used": 3}, {"id": str(uuid.uuid4()), "used": 1}]
    assert client.post(url, json={"answers": other}).status_code == 400
    # The bad request saved nothing.
    assert client.get(f"/api/audit/{r['token']}").json()["status"] == "asking"
    assert client.post("/api/audit/nope/usage", json={"answers": []}).status_code == 404
    single = _audit(client, "Zoom,Z-1,2026-11-05,Zoom Pro,1,10.00,10.00,monthly,USD\n")
    assert single["status"] == "done" and single["usage"] == "nothing_to_ask"
    url = f"/api/audit/{single['token']}/usage"
    assert client.post(url, json={"answers": []}).status_code == 409


def test_usage_answers_move_to_the_account(client, db, make_customer):
    _audit(client, SEATS, email="pay@ex.com", use={M365: 8})
    real = make_customer(email="pay@ex.com", status="none")
    assert convert_leads_for(db, real) == 1
    db.commit()
    assert db.scalar(select(Expectation)).customer_id == real.id
    ghost = db.scalar(select(Diff).where(Diff.flag == "ghost_charge"))
    assert ghost.customer_id == real.id and ghost.status == "published"


# --- conversion and cleanup ------------------------------------------------------------------


def test_subscribing_moves_audit_data_to_the_account(client, db, make_customer):
    _audit(client, "Zoom,Z-1,2026-11-05,Zoom Pro,1,10.00,10.00,monthly,USD\n", email="pay@ex.com")
    real = make_customer(email="pay@ex.com", status="none")
    assert convert_leads_for(db, real) == 1
    db.commit()
    assert db.scalar(select(Invoice)).customer_id == real.id
    assert db.scalar(select(AuditLead)).converted_customer_id == real.id
    assert real.industry == "dental"


def test_unconverted_audit_data_deleted_after_30_days(client, db):
    _audit(client, "Zoom,Z-1,2026-11-05,Zoom Pro,1,10.00,10.00,monthly,USD\n")
    assert cleanup_unconverted(db, utcnow() + timedelta(days=29)) == 0
    assert cleanup_unconverted(db, utcnow() + timedelta(days=31)) == 1
    assert db.query(AuditLead).count() == 0
    assert db.query(Upload).count() == 0
    assert db.query(Customer).count() == 0


# --- admin review ----------------------------------------------------------------------------


def test_admin_approves_held_invoice_and_it_gets_diffed(client, db, make_customer, auth_headers):
    from tests.helpers import ingest

    owner = make_customer()
    admin = make_customer(email="admin@example.com", is_admin=True)
    ingest(db, owner, "description,total\nMystery charge,50.00\n", "m.csv")  # no vendor -> held
    items = client.get("/api/admin/review", headers=auth_headers(admin)).json()
    assert [i["reason"] for i in items] == ["vendor_unresolved"]
    assert client.get("/api/admin/review", headers=auth_headers(owner)).status_code == 403

    r = client.post(
        f"/api/admin/review/{items[0]['id']}/resolve",
        headers=auth_headers(admin),
        json={
            "action": "edit",
            "corrected": {"vendor_name": "Kaseya", "invoice_date": "2026-11-30"},
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["invoice_status"] == "published"
    assert client.get("/api/admin/review", headers=auth_headers(admin)).json() == []


# --- vertical neutrality ---------------------------------------------------------------------


def test_no_vertical_specific_words_in_product_code_or_copy():
    root = Path(__file__).resolve().parent.parent
    banned = ("saas",)
    # No segment landing pages: the product and its site are not marketed to one vertical.
    assert not (root / "frontend" / "for").exists()
    for folder in ("app", "frontend"):
        for path in (root / folder).rglob("*"):
            if path.suffix not in {".py", ".html", ".js", ".css", ".j2"}:
                continue
            text = path.read_text(encoding="utf-8").lower()
            for word in banned:
                assert word not in text, f"'{word}' found in {path}"
            if path.suffix != ".py":
                # The segment value itself may appear (the signup industry option).
                stripped = text.replace("?seg=msp", "").replace('value="msp"', "")
                assert "msp" not in stripped, f"MSP copy in {path}"
