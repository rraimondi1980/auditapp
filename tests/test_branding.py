"""The product name and domain live in settings (APP_NAME, APP_DOMAIN) and nowhere else."""

from pathlib import Path

import pytest

from app.config import Settings, settings
from app.email.sender import OUTBOX

ROOT = Path(__file__).resolve().parent.parent
PAGES = sorted((ROOT / "frontend").glob("*.html"))


@pytest.fixture
def renamed(monkeypatch):
    for key, value in {
        "APP_NAME": "Acme Audit",
        "APP_DOMAIN": "acme.test",
        "INBOUND_DOMAIN": "inbound.acme.test",
        "SUPPORT_EMAIL": "support@acme.test",
    }.items():
        monkeypatch.setattr(settings, key, value)


def test_addresses_follow_app_domain_unless_set():
    s = Settings(APP_NAME="Acme Audit", APP_DOMAIN="Acme.test", _env_file=None)
    assert s.INBOUND_DOMAIN == "inbound.acme.test"
    assert s.SUPPORT_EMAIL == "support@acme.test"
    assert s.POSTMARK_FROM_EMAIL == "Acme Audit <digest@acme.test>"
    custom = Settings(INBOUND_DOMAIN="mail.other.test", SUPPORT_EMAIL="hi@x.test", _env_file=None)
    assert custom.INBOUND_DOMAIN == "mail.other.test" and custom.SUPPORT_EMAIL == "hi@x.test"


@pytest.mark.parametrize("page", [p.name for p in PAGES])
def test_every_page_is_served_with_the_configured_name(client, renamed, page):
    r = client.get(f"/{page}")
    assert r.status_code == 200
    assert "{{" not in r.text, "unfilled token"
    assert "Acme Audit" in r.text and "InvoiceDrift" not in r.text
    assert r.headers["cache-control"] == "no-cache" and "etag" not in r.headers


def test_landing_page_shows_the_configured_forwarding_domain(client, renamed):
    assert "@inbound.acme.test" in client.get("/").text


def test_emails_use_the_configured_name(client, renamed):
    r = client.post("/api/auth/magic-link", json={"email": "owner@example.com"})
    assert r.status_code == 202
    email = OUTBOX[-1]
    assert email.subject == "Your Acme Audit sign-in link"
    assert "Acme Audit" in email.html and "InvoiceDrift" not in email.html


def test_name_is_not_hard_coded_outside_settings():
    files = [
        *PAGES,
        ROOT / "frontend" / "app.js",
        *(ROOT / "app" / "templates").glob("*.j2"),
        *(p for p in (ROOT / "app").rglob("*.py") if p.name != "config.py"),
    ]
    # Internal ids such as the "invoicedrift.token" storage key are fine: nobody sees them, and
    # renaming them would sign everyone out. The visible name and the domain are not.
    for path in files:
        text = path.read_text(encoding="utf-8")
        assert "InvoiceDrift" not in text and "invoicedrift.com" not in text.lower(), path
