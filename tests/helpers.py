"""DB-level helpers shared by tests."""

from app.jobs.worker import run_once
from app.pipeline import store_upload


def drain_worker(max_jobs: int = 50) -> int:
    n = 0
    while n < max_jobs and run_once():
        n += 1
    return n


def ingest(db, customer, csv_text: str, filename: str = "invoice.csv", source: str = "portal"):
    """Store a CSV upload and run the worker until the queue is empty."""
    upload, created = store_upload(
        db,
        customer,
        data=csv_text.encode(),
        filename=filename,
        content_type="text/csv",
        source=source,
    )
    db.commit()
    drain_worker()
    db.expire_all()
    return upload, created
