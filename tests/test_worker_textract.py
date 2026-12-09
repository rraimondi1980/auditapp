"""Worker retries/failures and the Textract sync + async (multi-page) paths, with AWS mocked."""

import copy
import json
from datetime import timedelta

import pytest
from sqlalchemy import select

from app.jobs import worker
from app.models import Invoice, LineItem, ParseJob, ReviewItem
from app.parsing import textract
from app.parsing.base import InvoiceParser, ParseError
from app.pipeline import store_upload
from tests.conftest import FIXTURES

ONE_PAGE_PDF = b"%PDF-1.4 1 0 obj << /Type /Pages >> 2 0 obj << /Type /Page >> %%EOF"
TWO_PAGE_PDF = ONE_PAGE_PDF + b" 3 0 obj << /Type /Page >>"


def _docs():
    return json.loads((FIXTURES / "textract_m365.json").read_text())["ExpenseDocuments"]


def _store_pdf(db, customer, data=ONE_PAGE_PDF, name="m365.pdf"):
    upload, _ = store_upload(
        db, customer, data=data, filename=name, content_type="application/pdf", source="email"
    )
    db.commit()
    return upload


@pytest.fixture
def poll_now(monkeypatch):
    # Let the test re-poll async jobs immediately instead of waiting 5 seconds.
    monkeypatch.setattr(worker, "POLL_EVERY", timedelta(seconds=-1))


# --- retries ----------------------------------------------------------------------------------


def test_transient_errors_retry_three_times_then_fail_with_review(db, make_customer, monkeypatch):
    calls = {"n": 0}

    class Flaky(InvoiceParser):
        name = "textract"

        def parse(self, data, **kw):
            calls["n"] += 1
            raise RuntimeError("Textract throttled")

    monkeypatch.setattr(worker, "get_parser", lambda name: Flaky())
    _store_pdf(db, make_customer())
    for _ in range(5):
        worker.run_once()
    db.expire_all()
    job = db.scalar(select(ParseJob))
    assert calls["n"] == 3
    assert (job.status, job.attempts) == ("failed", 3)
    assert "throttled" in job.last_error
    assert db.scalar(select(ReviewItem)).reason == "parse_failed"


def test_unreadable_file_fails_without_retrying(db, make_customer, monkeypatch):
    class Broken(InvoiceParser):
        name = "textract"

        def parse(self, data, **kw):
            raise ParseError("not an invoice")

    monkeypatch.setattr(worker, "get_parser", lambda name: Broken())
    _store_pdf(db, make_customer())
    worker.run_once()
    db.expire_all()
    job = db.scalar(select(ParseJob))
    assert (job.status, job.attempts) == ("failed", 1)


def test_admin_retry_requeues_failed_parse(client, db, make_customer, auth_headers, monkeypatch):
    class Broken(InvoiceParser):
        name = "textract"

        def parse(self, data, **kw):
            raise ParseError("blurry scan")

    monkeypatch.setattr(worker, "get_parser", lambda name: Broken())
    _store_pdf(db, make_customer())
    worker.run_once()
    admin = make_customer(email="admin@example.com", is_admin=True)
    [item] = client.get("/api/admin/review", headers=auth_headers(admin)).json()
    r = client.post(
        f"/api/admin/review/{item['id']}/resolve",
        headers=auth_headers(admin),
        json={"action": "approve"},
    )
    assert r.json()["requeued"] is True
    db.expire_all()
    assert db.scalar(select(ParseJob)).status == "queued"


# --- Textract ---------------------------------------------------------------------------------


class FakeTextract:
    def __init__(self, pages):
        self.pages = pages  # list of get_expense_analysis responses, consumed in order
        self.sync_calls = []
        self.started = []

    def analyze_expense(self, Document):
        self.sync_calls.append(Document)
        return {"ExpenseDocuments": _docs()}

    def start_expense_analysis(self, DocumentLocation):
        self.started.append(DocumentLocation)
        return {"JobId": "job-123"}

    def get_expense_analysis(self, **kwargs):
        return self.pages.pop(0)


def test_single_page_pdf_uses_sync_analyze_expense(db, make_customer, monkeypatch):
    fake = FakeTextract([])
    monkeypatch.setattr(textract, "_client", lambda: fake)
    _store_pdf(db, make_customer())
    worker.run_once()
    db.expire_all()
    inv = db.scalar(select(Invoice))
    assert inv.invoice_number == "E0100004" and inv.total_cents == 56000
    assert db.query(LineItem).count() == 2
    assert "Bytes" in fake.sync_calls[0]  # local storage: bytes, not an S3 reference
    assert db.scalar(select(ParseJob)).status == "done"


def test_multi_page_pdf_runs_async_and_is_polled(db, make_customer, monkeypatch, poll_now):
    docs = _docs()
    page1, page2 = copy.deepcopy(docs[0]), copy.deepcopy(docs[0])
    page1["LineItemGroups"][0]["LineItems"] = page1["LineItemGroups"][0]["LineItems"][:1]
    page2["LineItemGroups"][0]["LineItems"] = page2["LineItemGroups"][0]["LineItems"][1:]
    fake = FakeTextract(
        [
            {"JobStatus": "IN_PROGRESS"},
            {"JobStatus": "SUCCEEDED", "ExpenseDocuments": [page1], "NextToken": "t2"},
            {"JobStatus": "SUCCEEDED", "ExpenseDocuments": [page2]},
        ]
    )
    monkeypatch.setattr(textract, "_client", lambda: fake)
    monkeypatch.setattr(textract, "use_s3", lambda: True)
    upload = _store_pdf(db, make_customer(), data=TWO_PAGE_PDF, name="long.pdf")

    worker.run_once()  # starts the async job
    db.expire_all()
    job = db.scalar(select(ParseJob))
    assert (job.status, job.external_job_id) == ("queued", "job-123")
    assert fake.started[0]["S3Object"]["Name"] == upload.storage_key

    worker.run_once()  # IN_PROGRESS: still queued
    db.expire_all()
    assert db.scalar(select(ParseJob)).status == "queued"

    worker.run_once()  # SUCCEEDED across two pages: merged into one invoice
    db.expire_all()
    assert db.scalar(select(ParseJob)).status == "done"
    [inv] = db.scalars(select(Invoice)).all()
    assert inv.invoice_number == "E0100004"
    assert db.query(LineItem).count() == 2


def test_multi_page_without_s3_is_a_clear_parse_error(db, make_customer):
    _store_pdf(db, make_customer(), data=TWO_PAGE_PDF)
    worker.run_once()
    db.expire_all()
    job = db.scalar(select(ParseJob))
    assert job.status == "failed" and "S3" in job.last_error


# --- admin: original file ---------------------------------------------------------------------


def test_admin_can_open_original_file_safely(client, db, make_customer, auth_headers):
    owner = make_customer()
    admin = make_customer(email="admin@example.com", is_admin=True)
    up, _ = store_upload(
        db,
        owner,
        data=b"<script>alert(1)</script>Invoice",
        filename="body.html",
        content_type="text/html",
        source="email",
        queue_parse=False,
    )
    db.commit()
    url = f"/api/admin/uploads/{up.id}/file"
    assert client.get(url, headers=auth_headers(owner)).status_code == 403
    r = client.get(url, headers=auth_headers(admin))
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/plain")  # never rendered as HTML
    assert r.headers["content-security-policy"] == "sandbox"
    assert r.headers["x-content-type-options"] == "nosniff"
