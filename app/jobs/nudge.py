"""Monthly nudge cron: `python -m app.jobs.nudge` (Render cron, 3rd of the month 16:00 UTC).

Active subscribers with no invoice received in 30 days get "Did you forward your invoices this
month?" with their forwarding address and an upload link. email_events prevents double sends.
"""

import logging
from datetime import timedelta

from sqlalchemy import or_, select

import app.db
from app.accounts import alias_address, get_or_create_alias
from app.config import settings
from app.email.sender import EmailError, render, send_email
from app.models import Customer, EmailEvent
from app.models.base import utcnow

log = logging.getLogger("jobs.nudge")
SUBJECT = "Did you forward your invoices this month?"


def run(now=None) -> int:
    now = now or utcnow()
    cutoff = now - timedelta(days=30)
    month_key = f"{now.year}-{now.month:02d}"
    sent = 0
    with app.db.SessionLocal() as db:
        customers = db.scalars(
            select(Customer).where(
                Customer.kind == "customer",
                Customer.subscription_status.in_(("active", "trialing")),
                or_(
                    Customer.last_invoice_received_at.is_(None),
                    Customer.last_invoice_received_at < cutoff,
                ),
            )
        ).all()
        for c in customers:
            key = f"nudge:{c.id}:{month_key}"
            if db.scalar(select(EmailEvent).where(EmailEvent.dedupe_key == key)):
                continue
            address = alias_address(get_or_create_alias(db, c).token)
            upload_url = f"{settings.APP_BASE_URL}/invoices.html"
            text = (
                f"{SUBJECT}\n\nWe haven't received an invoice from you in the last 30 days.\n"
                f"Forward vendor invoice emails to: {address}\n"
                f"Or upload PDFs and spreadsheets: {upload_url}\n"
            )
            try:
                msg_id = send_email(
                    c.email,
                    SUBJECT,
                    render("nudge.html.j2", address=address, upload_url=upload_url),
                    text,
                    tag="nudge",
                )
            except EmailError:
                log.exception("nudge failed for customer %s", c.id)
                db.rollback()
                continue
            db.add(
                EmailEvent(
                    customer_id=c.id,
                    kind="nudge",
                    dedupe_key=key,
                    postmark_message_id=msg_id,
                    sent_at=utcnow(),
                )
            )
            db.commit()
            sent += 1
    log.info("monthly nudge: sent %d", sent)
    return sent


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    run()
