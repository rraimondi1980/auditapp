"""JWT, magic-link hashing, rate limiting and auth dependencies."""

import hashlib
import secrets
import uuid
from datetime import timedelta

import jwt
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.config import settings
from app.db import get_db
from app.models import Customer, RateLimitHit
from app.models.base import utcnow

JWT_ALG = "HS256"
JWT_TTL = timedelta(days=30)
MAGIC_LINK_TTL = timedelta(minutes=15)

_bearer = HTTPBearer(auto_error=False)


# --- tokens -------------------------------------------------------------------------------


def sha256_hex(value: str | bytes) -> str:
    if isinstance(value, str):
        value = value.encode()
    return hashlib.sha256(value).hexdigest()


def new_magic_token() -> tuple[str, str]:
    """Return (raw token for the email link, SHA-256 hash for the DB)."""
    raw = secrets.token_urlsafe(32)
    return raw, sha256_hex(raw)


def new_alias_token() -> str:
    """12 chars of lowercase base32 from `secrets`."""
    alphabet = "abcdefghijklmnopqrstuvwxyz234567"
    return "".join(secrets.choice(alphabet) for _ in range(12))


def new_public_token() -> str:
    return secrets.token_urlsafe(24)


def create_jwt(customer_id: uuid.UUID) -> str:
    now = utcnow()
    payload = {"sub": str(customer_id), "iat": now, "exp": now + JWT_TTL}
    return jwt.encode(payload, settings.JWT_SECRET, algorithm=JWT_ALG)


def decode_jwt(token: str) -> uuid.UUID:
    try:
        payload = jwt.decode(token, settings.JWT_SECRET, algorithms=[JWT_ALG])
        return uuid.UUID(payload["sub"])
    except (jwt.PyJWTError, KeyError, ValueError) as exc:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid or expired token") from exc


# --- request helpers ----------------------------------------------------------------------


def client_ip(request: Request) -> str:
    # Render terminates TLS in front of us and sets X-Forwarded-For.
    fwd = request.headers.get("x-forwarded-for")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def ip_hash(ip: str) -> str:
    return sha256_hex(f"{settings.JWT_SECRET}:{ip}")


def rate_limit(db: Session, key: str, limit: int, window: timedelta) -> None:
    """Raise 429 if `key` was hit `limit` times within `window`; otherwise record a hit."""
    since = utcnow() - window
    count = db.scalar(
        select(func.count())
        .select_from(RateLimitHit)
        .where(RateLimitHit.key == key, RateLimitHit.created_at > since)
    )
    if count is not None and count >= limit:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Too many requests, try later")
    db.add(RateLimitHit(key=key))
    db.flush()


def prune_rate_limits(db: Session, older_than: timedelta = timedelta(days=2)) -> int:
    result = db.execute(delete(RateLimitHit).where(RateLimitHit.created_at < utcnow() - older_than))
    return result.rowcount or 0


# --- auth dependencies --------------------------------------------------------------------


def current_customer(
    creds: HTTPAuthorizationCredentials | None = Depends(_bearer),
    db: Session = Depends(get_db),
) -> Customer:
    if creds is None or creds.scheme.lower() != "bearer":
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Not authenticated")
    customer_id = decode_jwt(creds.credentials)
    customer = db.get(Customer, customer_id)
    if customer is None or customer.kind != "customer":
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Not authenticated")
    return customer


def paid_customer(customer: Customer = Depends(current_customer)) -> Customer:
    if not customer.is_paid:
        raise HTTPException(status.HTTP_402_PAYMENT_REQUIRED, "An active subscription is required")
    return customer


def admin_customer(customer: Customer = Depends(current_customer)) -> Customer:
    if not customer.is_admin:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Admins only")
    return customer
