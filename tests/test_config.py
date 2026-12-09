import pytest
from pydantic import ValidationError

from app.config import Settings


def test_render_database_url_gets_psycopg_driver():
    assert Settings(DATABASE_URL="postgres://u:p@h/db").DATABASE_URL == (
        "postgresql+psycopg://u:p@h/db"
    )
    assert Settings(DATABASE_URL="postgresql://u:p@h/db").DATABASE_URL == (
        "postgresql+psycopg://u:p@h/db"
    )


def test_production_refuses_placeholder_secrets():
    with pytest.raises(ValidationError):
        Settings(ENV="production", JWT_SECRET="change-me", POSTMARK_INBOUND_PASSWORD="x" * 20)
    ok = Settings(ENV="production", JWT_SECRET="s" * 40, POSTMARK_INBOUND_PASSWORD="p" * 20)
    assert ok.is_production


def test_healthz(client):
    assert client.get("/healthz").json() == {"ok": True}
