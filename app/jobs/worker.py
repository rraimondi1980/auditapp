"""Background worker: `python -m app.jobs.worker`.

Loops every 5 seconds. Claims one queued parse job at a time with FOR UPDATE SKIP LOCKED, runs the
parser, builds invoices and line items, resolves the vendor, runs the diff, writes review items and
marks the job done. Failed jobs are retried 3 times, then marked failed with a review item.
"""

import logging
import signal
import time
from datetime import timedelta

from sqlalchemy import or_, select, update
from sqlalchemy.orm import Session

import app.db
from app.agreements import build_agreement
from app.audit import tick_audits
from app.diff.engine import process_invoice
from app.jobs import cleanup
from app.models import Agreement, Customer, ParseJob, ReviewItem, Upload
from app.models.base import utcnow
from app.parsing.base import ParseError, get_parser
from app.pipeline import build_invoice
from app.storage import get_bytes

log = logging.getLogger("worker")

LOOP_SECONDS = 5
MAX_ATTEMPTS = 3
POLL_EVERY = timedelta(seconds=5)  # async Textract jobs: min gap between polls
STALE_AFTER = timedelta(minutes=15)  # a 'running' job older than this was orphaned by a crash
CLEANUP_EVERY_SECONDS = 3600  # delete expired audit data / old rate-limit rows hourly

_stop = False


def _handle_stop(*_):
    global _stop
    _stop = True


def requeue_stale(db: Session) -> None:
    db.execute(
        update(ParseJob)
        .where(ParseJob.status == "running", ParseJob.locked_at < utcnow() - STALE_AFTER)
        .values(status="queued", locked_at=None)
    )
    db.commit()


def claim_job(db: Session) -> ParseJob | None:
    q = (
        select(ParseJob)
        .where(
            ParseJob.status == "queued",
            or_(
                ParseJob.external_job_id.is_(None),
                ParseJob.updated_at < utcnow() - POLL_EVERY,
            ),
        )
        .order_by(ParseJob.created_at)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    job = db.scalar(q)
    if job is None:
        db.rollback()
        return None
    job.status = "running"
    job.locked_at = utcnow()
    db.commit()
    return job


def _fail(db: Session, job: ParseJob, upload: Upload, error: str) -> None:
    job.status = "failed"
    job.last_error = error[:2000]
    job.finished_at = utcnow()
    if upload.source == "agreement":
        agreement = db.scalar(select(Agreement).where(Agreement.upload_id == upload.id))
        if agreement is not None:
            agreement.status = "failed"
    db.add(
        ReviewItem(
            customer_id=upload.customer_id,
            upload_id=upload.id,
            reason="parse_failed",
            status="open",
            resolution={"error": error[:500]},
        )
    )


def run_job(db: Session, job: ParseJob) -> None:
    upload = db.get(Upload, job.upload_id)
    customer = db.get(Customer, upload.customer_id)
    try:
        parser = get_parser(job.parser)
        if job.external_job_id:
            result = parser.poll(job.external_job_id)
        else:
            data = get_bytes(upload.storage_key)
            result = parser.parse(
                data,
                filename=upload.filename,
                content_type=upload.content_type,
                storage_key=upload.storage_key,
            )
        if result.pending_job_id:
            job.external_job_id = result.pending_job_id
            job.status = "queued"
            job.locked_at = None
            db.commit()
            return

        if upload.source == "agreement":
            # A quote / PO / contract for Agreed prices: becomes a draft the customer confirms.
            if result.invoices:
                build_agreement(db, upload, result.invoices)
        else:
            for parsed in result.invoices or []:
                invoice = build_invoice(db, upload, parsed)
                if customer.kind == "customer":
                    process_invoice(db, invoice)
                # Audit invoices wait until the visitor clicks "finish" so they can be
                # processed oldest to newest (app.audit.run_audit).
        if not result.invoices:
            _fail(db, job, upload, "No invoice found in the document")
        else:
            job.status = "done"
            job.finished_at = utcnow()
            job.last_error = None
        db.commit()
    except ParseError as exc:
        db.rollback()
        job = db.get(ParseJob, job.id)
        job.attempts += 1
        _fail(db, job, db.get(Upload, job.upload_id), str(exc))
        db.commit()
    except Exception as exc:  # retry transient errors (network, throttling, ...)
        log.exception("parse job %s failed", job.id)
        db.rollback()
        job = db.get(ParseJob, job.id)
        job.attempts += 1
        job.last_error = f"{type(exc).__name__}: {exc}"[:2000]
        if job.attempts >= MAX_ATTEMPTS:
            _fail(db, job, db.get(Upload, job.upload_id), job.last_error)
        else:
            job.status = "queued"
            job.locked_at = None
        db.commit()


def run_once() -> bool:
    """Process one job. Returns True if there was work."""
    with app.db.SessionLocal() as db:
        requeue_stale(db)
        job = claim_job(db)
        if job is not None:
            run_job(db, job)
        finished = tick_audits(db)
        return job is not None or finished > 0


def main() -> None:
    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)
    log.info("worker started")
    last_cleanup = 0.0
    while not _stop:
        try:
            worked = run_once()
            if time.monotonic() - last_cleanup > CLEANUP_EVERY_SECONDS:
                cleanup.run()
                last_cleanup = time.monotonic()
        except Exception:
            log.exception("worker loop error")
            worked = False
        if not worked:
            time.sleep(LOOP_SECONDS)
    log.info("worker stopped")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    main()
