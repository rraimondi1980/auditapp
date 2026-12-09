"""Postmark inbound webhook. Protected by HTTP Basic auth embedded in the webhook URL.

Always returns 200 quickly (Postmark retries on non-2xx). Parsing happens in the worker.
"""

import base64
import binascii
import logging
import re
import secrets

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.db import get_db
from app.models import Customer, ForwardingAlias, ReviewItem
from app.parsing.base import detect_content_type
from app.pipeline import MAX_FILE_BYTES, store_upload

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api", tags=["inbound"])
_basic = HTTPBasic(auto_error=False)

# Customers we still accept invoices for (past_due keeps working while the card is fixed).
INBOUND_STATUSES = ("active", "trialing", "past_due")
_INVOICE_WORDS = re.compile(r"invoice|amount due", re.IGNORECASE)


def _check_basic(creds: HTTPBasicCredentials | None) -> None:
    ok = (
        creds is not None
        and secrets.compare_digest(creds.username, settings.POSTMARK_INBOUND_USER)
        and secrets.compare_digest(creds.password, settings.POSTMARK_INBOUND_PASSWORD)
    )
    if not ok:
        raise HTTPException(401, "Unauthorized", headers={"WWW-Authenticate": "Basic"})


@router.post("/inbound/postmark")
async def postmark_inbound(
    request: Request,
    creds: HTTPBasicCredentials | None = Depends(_basic),
    db: Session = Depends(get_db),
):
    _check_basic(creds)
    try:
        payload = await request.json()
    except ValueError:
        return {"ok": True, "dropped": "bad_json"}

    token = (payload.get("MailboxHash") or "").strip().lower()
    alias = None
    if token:
        alias = db.scalar(
            select(ForwardingAlias).where(
                ForwardingAlias.token == token, ForwardingAlias.is_active.is_(True)
            )
        )
    if alias is None:
        log.info("inbound: unknown or inactive token %r dropped", token[:20])
        return {"ok": True, "dropped": "unknown_token"}

    customer = db.get(Customer, alias.customer_id)
    if customer is None or customer.subscription_status not in INBOUND_STATUSES:
        return {"ok": True, "dropped": "inactive_subscription"}

    message_id = payload.get("MessageID")
    sender = (payload.get("FromFull") or {}).get("Email") or payload.get("From")
    stored = 0
    for att in payload.get("Attachments") or []:
        name = att.get("Name") or "attachment"
        ctype = detect_content_type(name, att.get("ContentType"))
        if ctype is None:
            continue
        try:
            data = base64.b64decode(att.get("Content") or "", validate=False)
        except (binascii.Error, ValueError):
            continue
        if not data or len(data) > MAX_FILE_BYTES:
            continue
        _, created = store_upload(
            db,
            customer,
            data=data,
            filename=name,
            content_type=ctype,
            source="email",
            email_message_id=message_id,
            email_from=sender,
        )
        stored += int(created)

    if stored == 0 and not payload.get("Attachments"):
        # No attachments: phase 1 stores invoice-looking bodies for a human instead of parsing.
        html = payload.get("HtmlBody") or ""
        text = payload.get("TextBody") or ""
        body = html or text
        if body and _INVOICE_WORDS.search(f"{payload.get('Subject', '')} {text} {html}"):
            is_html = bool(html)
            upload, created = store_upload(
                db,
                customer,
                data=body.encode("utf-8"),
                filename="email-body.html" if is_html else "email-body.txt",
                content_type="text/html" if is_html else "text/plain",
                source="email",
                email_message_id=message_id,
                email_from=sender,
                queue_parse=False,
            )
            if created:
                db.add(
                    ReviewItem(
                        customer_id=customer.id,
                        upload_id=upload.id,
                        reason="email_body",
                        status="open",
                        resolution={"subject": (payload.get("Subject") or "")[:300]},
                    )
                )
                stored = 1

    db.commit()
    return {"ok": True, "stored": stored}
