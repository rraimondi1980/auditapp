"""Test setup.

Uses Postgres when DATABASE_URL (or TEST_DATABASE_URL) points at a reachable Postgres (CI),
otherwise an in-memory SQLite database so the suite runs anywhere. Every test starts with empty
tables. Emails go to the in-memory OUTBOX; files go to a temp directory.
"""

import os

os.environ.setdefault("JWT_SECRET", "test")
os.environ.setdefault("STRIPE_SECRET_KEY", "")
os.environ.setdefault("STRIPE_PRICE_ID", "")
os.environ.setdefault("STRIPE_WEBHOOK_SECRET", "whsec_test")
os.environ.setdefault("POSTMARK_SERVER_TOKEN", "")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "")

from pathlib import Path  # noqa: E402

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine, event  # noqa: E402
from sqlalchemy.exc import OperationalError  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

import app.db  # noqa: E402
from app.models import Base  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures"


def _engine():
    url = os.environ.get("TEST_DATABASE_URL") or os.environ.get("DATABASE_URL")
    if url and url.startswith("postgres"):
        from app.config import Settings

        url = Settings(DATABASE_URL=url).DATABASE_URL
        eng = create_engine(url, connect_args={"connect_timeout": 3})
        try:
            with eng.connect():
                pass
            return eng
        except OperationalError:
            eng.dispose()
    eng = create_engine(
        "sqlite+pysqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )

    @event.listens_for(eng, "connect")
    def _fk_on(dbapi_conn, _):
        dbapi_conn.execute("PRAGMA foreign_keys=ON")

    return eng


ENGINE = _engine()
TestSession = sessionmaker(bind=ENGINE, autoflush=False, expire_on_commit=False)
Base.metadata.create_all(ENGINE)

# Everything that opens sessions (routers via get_db, the worker, jobs) uses the test engine.
app.db.engine = ENGINE
app.db.SessionLocal = TestSession


def _wipe():
    with ENGINE.begin() as conn:
        for table in reversed(Base.metadata.sorted_tables):
            conn.execute(table.delete())


@pytest.fixture(autouse=True)
def _clean_state(tmp_path, monkeypatch):
    import app.storage
    from app.email.sender import OUTBOX

    monkeypatch.setattr(app.storage, "LOCAL_ROOT", tmp_path / "storage")
    OUTBOX.clear()
    _wipe()
    yield
    _wipe()


@pytest.fixture
def db():
    session = TestSession()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def client():
    from app.main import app as fastapi_app

    with TestClient(fastapi_app) as c:
        yield c


@pytest.fixture
def make_customer(db):
    from app.models import Customer

    def _make(email="owner@example.com", status="active", **kw):
        c = Customer(email=email, subscription_status=status, kind=kw.pop("kind", "customer"), **kw)
        db.add(c)
        db.commit()
        return c

    return _make


@pytest.fixture
def auth_headers():
    from app.security import create_jwt

    def _headers(customer):
        return {"Authorization": f"Bearer {create_jwt(customer.id)}"}

    return _headers
