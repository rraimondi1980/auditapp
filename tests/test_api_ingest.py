import base64

from sqlalchemy import select

from app.config import settings
from app.email.sender import OUTBOX
from app.models import Customer, ParseJob, ReviewItem, Upload


def test_magic_link_login_flow(client, db):
    r = client.post("/api/auth/magic-link", json={"email": "Owner@Example.com", "industry": "msp"})
    assert r.status_code == 202 and r.json() == {"ok": True}
    customer = db.scalar(select(Customer).where(Customer.email == "owner@example.com"))
    assert customer.industry == "msp" and customer.kind == "customer"

    link = OUTBOX[-1].text.split("auth.html?token=")[1].split()[0]
    r = client.post("/api/auth/verify", json={"token": link})
    assert r.status_code == 200
    body = r.json()
    assert body["token_type"] == "bearer"
    assert body["customer"]["forwarding_address"] is None  # unpaid

    # single use
    assert client.post("/api/auth/verify", json={"token": link}).status_code == 400

    me = client.get("/api/me", headers={"Authorization": f"Bearer {body['access_token']}"})
    assert me.status_code == 200 and me.json()["email"] == "owner@example.com"


def test_magic_link_rate_limited_per_email(client):
    for _ in range(5):
        assert (
            client.post("/api/auth/magic-link", json={"email": "x@example.com"}).status_code == 202
        )
    assert client.post("/api/auth/magic-link", json={"email": "x@example.com"}).status_code == 429


def test_admin_email_becomes_admin(client, db, monkeypatch):
    monkeypatch.setattr(settings, "ADMIN_EMAILS", "boss@example.com")
    client.post("/api/auth/magic-link", json={"email": "boss@example.com"})
    token = OUTBOX[-1].text.split("auth.html?token=")[1].split()[0]
    assert client.post("/api/auth/verify", json={"token": token}).json()["customer"]["is_admin"]


def test_paid_endpoints_need_subscription(client, make_customer, auth_headers):
    unpaid = make_customer(status="none")
    r = client.get("/api/invoices", headers=auth_headers(unpaid))
    assert r.status_code == 402
    assert r.json() == {"detail": "An active subscription is required"}


def test_upload_and_forwarding_address(client, db, make_customer, auth_headers):
    c = make_customer()
    h = auth_headers(c)
    files = [
        ("files", ("nov.csv", b"vendor,description,total\nZoom,Zoom Pro,13.33\n", "text/csv")),
        ("files", ("notes.docx", b"nope", "application/msword")),
    ]
    r = client.post("/api/invoices/upload", headers=h, files=files)
    assert r.status_code == 202
    statuses = [u["status"] for u in r.json()["uploads"]]
    assert statuses == ["queued", "rejected"]
    assert db.query(ParseJob).count() == 1

    fwd = client.get("/api/forwarding-address", headers=h).json()
    assert fwd["address"] == f"invoices+{fwd['token']}@{settings.INBOUND_DOMAIN}"
    assert len(fwd["token"]) == 12 and fwd["token"].islower()
    rotated = client.post("/api/forwarding-address/rotate", headers=h).json()
    assert rotated["token"] != fwd["token"]


def _basic():
    raw = f"{settings.POSTMARK_INBOUND_USER}:{settings.POSTMARK_INBOUND_PASSWORD}".encode()
    return {"Authorization": "Basic " + base64.b64encode(raw).decode()}


def test_inbound_requires_basic_auth(client):
    assert client.post("/api/inbound/postmark", json={}).status_code == 401


def test_inbound_unknown_token_is_dropped_with_200(client):
    r = client.post("/api/inbound/postmark", headers=_basic(), json={"MailboxHash": "nope"})
    assert r.status_code == 200 and r.json()["dropped"] == "unknown_token"


def test_inbound_attachment_creates_upload_and_job(client, db, make_customer, auth_headers):
    c = make_customer()
    token = client.get("/api/forwarding-address", headers=auth_headers(c)).json()["token"]
    pdf = base64.b64encode(b"%PDF-1.4 fake invoice").decode()
    payload = {
        "MailboxHash": token,
        "MessageID": "abc-123",
        "From": "billing@zoom.us",
        "Subject": "Your Zoom invoice",
        "Attachments": [
            {"Name": "invoice.pdf", "Content": pdf, "ContentType": "application/pdf"},
            {"Name": "logo.gif", "Content": pdf, "ContentType": "image/gif"},
        ],
    }
    r = client.post("/api/inbound/postmark", headers=_basic(), json=payload)
    assert r.json() == {"ok": True, "stored": 1}
    up = db.scalar(select(Upload))
    assert up.source == "email" and up.email_message_id == "abc-123"
    assert db.scalar(select(ParseJob)).parser == "textract"
    db.refresh(c)
    assert c.last_invoice_received_at is not None


def test_inbound_body_without_attachment_goes_to_review(client, db, make_customer, auth_headers):
    c = make_customer()
    token = client.get("/api/forwarding-address", headers=auth_headers(c)).json()["token"]
    payload = {
        "MailboxHash": token,
        "Subject": "Invoice #42",
        "TextBody": "Amount due: $49.00 for QuickBooks Online",
    }
    assert (
        client.post("/api/inbound/postmark", headers=_basic(), json=payload).json()["stored"] == 1
    )
    assert db.scalar(select(ReviewItem)).reason == "email_body"
    assert db.query(ParseJob).count() == 0
