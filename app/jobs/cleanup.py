"""Housekeeping: `python -m app.jobs.cleanup` (also run hourly by the worker).

Deletes unconverted free-audit data after 30 days and prunes old rate-limit rows.
"""

import logging

import app.db
from app.audit import cleanup_unconverted
from app.security import prune_rate_limits

log = logging.getLogger("jobs.cleanup")


def run(now=None) -> dict:
    with app.db.SessionLocal() as db:
        audits = cleanup_unconverted(db, now)
        hits = prune_rate_limits(db)
        db.commit()
    result = {"audits_deleted": audits, "rate_limit_rows_deleted": hits}
    if audits or hits:
        log.info("cleanup: %s", result)
    return result


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    run()
