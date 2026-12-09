"""Load a demo account with three months of invoices so every finding type shows up.

    python -m scripts.seed_demo            # seed (or re-use) the demo account, print a sign-in link
    python -m scripts.seed_demo --reset    # SQLite only: wipe the dev database first
    python -m scripts.seed_demo --login    # just print a fresh sign-in link

Works on the configured DATABASE_URL. With SQLite (local preview without Postgres) the tables are
created here; with Postgres run `alembic upgrade head` first. Invoice dates are relative to
today, so the demo always looks current. Uses the example vendors from the build prompt.
"""

import argparse
import sys
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import select

import app.db
from app.config import settings
from app.digest.builder import send_weekly_digest
from app.jobs.worker import run_once
from app.models import Base, Customer, Expectation, MagicLink, Vendor
from app.models.base import utcnow
from app.pipeline import store_upload
from app.security import MAGIC_LINK_TTL, new_magic_token

DEMO_EMAIL = "demo@example.com"
HEADER = (
    "vendor,invoice_number,invoice_date,description,quantity,unit_price,total,"
    "billing_interval,period_start,period_end\n"
)


def _month_start(d: date, back: int) -> date:
    y, m = divmod(d.year * 12 + (d.month - 1) - back, 12)
    return date(y, m + 1, 1)


def _on(month: date, day: int, today: date) -> date:
    return min(month.replace(day=day), today)


def month_csv(k: int, today: date) -> str:
    """Invoices for month k (0 = two months ago, 2 = this month)."""
    m = _month_start(today, 2 - k)
    end = _month_start(today, 1 - k) - timedelta(days=1)  # last day of month k
    seats = [20, 23, 23][k]
    exch = ["4.00", "4.40", "4.40"][k]
    acro = ["19.99", "20.99", "20.99"][k]
    rows = [
        (
            "Microsoft Corporation",
            f"E01-{k}",
            1,
            f"Microsoft 365 Business Premium ({seats} users)",
            seats,
            "22.00",
            "monthly",
        ),
        (
            "Microsoft Corporation",
            f"E01-{k}",
            1,
            "Exchange Online (Plan 1) 5 mailboxes",
            5,
            exch,
            "monthly",
        ),
        ("Adobe Inc.", f"ADB-{k}", 3, "Adobe Acrobat Pro - 10 licenses", 10, acro, "monthly"),
        (
            "Zoom Video Communications Inc.",
            f"ZM-{k}",
            5,
            "Zoom Workplace Pro 12 licenses",
            12,
            "13.33",
            "monthly",
        ),
        ("Dentrix", f"DTX-{k}", 7, "Dentrix Ascend Subscription", 1, "499.00", "monthly"),
        (
            "Acronis",
            f"ACR-{k}",
            9,
            "Acronis Cyber Protect Backup 30 devices",
            30,
            "3.50",
            "monthly",
        ),
    ]
    if k == 1:  # the same Dentrix charge twice on one invoice
        rows.append(
            ("Dentrix", f"DTX-{k}", 7, "Dentrix Ascend Subscription", 1, "499.00", "monthly")
        )
    if k == 2:  # a new add-on appears
        rows.append(
            (
                "Microsoft Corporation",
                f"E01-{k}",
                1,
                "Microsoft Teams Phone Standard",
                4,
                "8.00",
                "monthly",
            )
        )
    out = []
    for vendor, number, day, desc, qty, unit, interval in rows:
        total = (Decimal(unit) * qty).quantize(Decimal("0.01"))
        out.append(
            f'"{vendor}",{number},{_on(m, day, today)},"{desc}",{qty},{unit},{total},'
            f"{interval},{m},{end}"
        )
    if k == 0:  # an annual plan that renews in 20 days
        start, renew = today - timedelta(days=345), today + timedelta(days=20)
        out.append(
            f'"Intuit QuickBooks",QB-{k},{_on(m, 4, today)},"QuickBooks Online Advanced annual",'
            f"1,2200.00,2200.00,annual,{start},{renew}"
        )
    return HEADER + "\n".join(out) + "\n"


def _ingest(db, customer, text: str, name: str) -> None:
    store_upload(
        db, customer, data=text.encode(), filename=name, content_type="text/csv", source="portal"
    )
    db.commit()
    while run_once():
        pass


def login_link(db, customer) -> str:
    raw, hashed = new_magic_token()
    db.add(
        MagicLink(customer_id=customer.id, token_hash=hashed, expires_at=utcnow() + MAGIC_LINK_TTL)
    )
    db.commit()
    return f"{settings.APP_BASE_URL}/auth.html?token={raw}"


def seed(reset: bool) -> None:
    engine = app.db.engine
    sqlite = engine.dialect.name == "sqlite"
    if reset:
        if not sqlite:
            sys.exit("--reset only works on a SQLite dev database")
        Base.metadata.drop_all(engine)
    if sqlite:
        Base.metadata.create_all(engine)

    today = date.today()
    with app.db.SessionLocal() as db:
        customer = db.scalar(select(Customer).where(Customer.email == DEMO_EMAIL))
        if customer is not None:
            print(f"Demo account already exists. Sign in:\n  {login_link(db, customer)}")
            return
        customer = Customer(
            email=DEMO_EMAIL, name="Demo account", subscription_status="active", is_admin=True
        )
        db.add(customer)
        db.commit()

        _ingest(db, customer, month_csv(0, today), "demo-month-1.csv")
        _ingest(db, customer, month_csv(1, today), "demo-month-2.csv")

        # What the customer tells us: 25 backup devices in use; Zoom was cancelled.
        vendors = {v.normalized_name: v for v in db.scalars(select(Vendor))}
        third_month = _month_start(today, 0)
        db.add_all(
            [
                Expectation(
                    customer_id=customer.id,
                    vendor_id=vendors["acronis"].id,
                    fingerprint="desc:acronis cyber protect backup",
                    kind="expected_quantity",
                    expected_quantity=Decimal(25),
                    effective_on=third_month - timedelta(days=40),
                ),
                Expectation(
                    customer_id=customer.id,
                    vendor_id=vendors["zoom video communications"].id,
                    fingerprint="desc:zoom workplace pro",
                    kind="cancelled",
                    effective_on=third_month - timedelta(days=40),
                ),
            ]
        )
        db.commit()
        _ingest(db, customer, month_csv(2, today), "demo-month-3.csv")
        # A file with no vendor name lands in the admin review queue.
        _ingest(db, customer, "description,total\nAnnual maintenance fee,120.00\n", "unknown.csv")

        digest = send_weekly_digest(db, customer)
        print(
            f"Seeded {DEMO_EMAIL}: digest {digest.status}, "
            f"{digest.diff_count} findings, ${digest.total_monthly_impact_cents / 100:,.2f}/month."
        )
        print(f"Sign in (valid 15 minutes, single use):\n  {login_link(db, customer)}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--reset", action="store_true", help="wipe the SQLite dev database first")
    parser.add_argument("--login", action="store_true", help="only print a fresh sign-in link")
    args = parser.parse_args()
    if args.login:
        with app.db.SessionLocal() as db:
            customer = db.scalar(select(Customer).where(Customer.email == DEMO_EMAIL))
            if customer is None:
                sys.exit("No demo account yet; run without --login first")
            print(login_link(db, customer))
        return
    seed(args.reset)


if __name__ == "__main__":
    main()
