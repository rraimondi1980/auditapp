import logging
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from app.branding import BrandedStaticFiles
from app.config import settings
from app.routers import (
    admin,
    agreements,
    audit,
    auth,
    billing,
    diffs,
    digests,
    forwarding,
    inbound,
    invoices,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("app")

if settings.SENTRY_DSN:
    try:
        import sentry_sdk

        sentry_sdk.init(dsn=settings.SENTRY_DSN, environment=settings.ENV)
    except ImportError:
        log.warning("SENTRY_DSN is set but sentry-sdk is not installed; using logging only")

FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"

app = FastAPI(title=settings.APP_NAME, docs_url=None if settings.is_production else "/api/docs")


@app.exception_handler(RequestValidationError)
async def _validation_error(_: Request, exc: RequestValidationError):
    # Errors use {"detail": "..."}: flatten pydantic's list into one readable string.
    parts = []
    for err in exc.errors():
        loc = ".".join(str(x) for x in err.get("loc", ()) if x not in ("body", "query"))
        msg = str(err.get("msg", "Invalid value")).removeprefix("Value error, ")
        parts.append(f"{loc}: {msg}" if loc else msg)
    return JSONResponse(status_code=422, content={"detail": "; ".join(parts) or "Invalid input"})


@app.exception_handler(Exception)
async def _unhandled(_: Request, exc: Exception):
    if isinstance(exc, HTTPException):
        raise exc
    log.exception("unhandled error")
    return JSONResponse(status_code=500, content={"detail": "Something went wrong"})


@app.get("/healthz")
def healthz() -> dict:
    return {"ok": True}


for module in (
    auth,
    billing,
    forwarding,
    inbound,
    invoices,
    agreements,
    diffs,
    digests,
    audit,
    admin,
):
    app.include_router(module.router)

# Static frontend is mounted last so /api routes take precedence.
if FRONTEND_DIR.is_dir():
    app.mount("/", BrandedStaticFiles(directory=FRONTEND_DIR, html=True), name="frontend")
