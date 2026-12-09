"""Weekly digest cron: `python -m app.jobs.digest` (Render cron, Mondays 14:00 UTC)."""

import logging

from sqlalchemy import select

import app.db
from app.digest.builder import send_weekly_digest, week_key
from app.models import Customer, EmailEvent
from app.models.base import utcnow

log = logging.getLogger("jobs.digest")


def run(now=None) -> dict:
    now = now or utcnow()
    counts = {"sent": 0, "skipped": 0, "failed": 0, "already": 0}
    with app.db.SessionLocal() as db:
        customers = db.scalars(
            select(Customer).where(
                Customer.kind == "customer",
                Customer.digest_enabled.is_(True),
                Customer.subscription_status.in_(("active", "trialing", "past_due")),
            )
        ).all()
        for c in customers:
            key = week_key(c.id, now)
            if db.scalar(select(EmailEvent).where(EmailEvent.dedupe_key == key)):
                counts["already"] += 1
                continue
            try:
                digest = send_weekly_digest(db, c, now)
                counts[digest.status] += 1
            except Exception:
                log.exception("digest failed for customer %s", c.id)
                db.rollback()
                counts["failed"] += 1
    log.info("weekly digest: %s", counts)
    return counts


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    run()
