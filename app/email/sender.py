"""Outbound email. Postmark HTTP API by default; swap the class to move to Resend.

Without POSTMARK_SERVER_TOKEN (and outside production) emails are logged and kept in OUTBOX
instead of being sent, which is what local development and the tests use.
"""

import logging
import uuid
from dataclasses import dataclass
from pathlib import Path

import httpx
from jinja2 import Environment, FileSystemLoader, select_autoescape

from app.config import settings

log = logging.getLogger(__name__)

TEMPLATES = Environment(
    loader=FileSystemLoader(Path(__file__).resolve().parent.parent / "templates"),
    autoescape=select_autoescape(["html", "j2"]),
)


class EmailError(Exception):
    pass


@dataclass
class OutgoingEmail:
    to: str
    subject: str
    html: str
    text: str
    tag: str | None = None


OUTBOX: list[OutgoingEmail] = []


class EmailSender:
    def send(self, email: OutgoingEmail) -> str:
        """Send and return the provider message id. Raise EmailError on failure."""
        raise NotImplementedError


class PostmarkSender(EmailSender):
    URL = "https://api.postmarkapp.com/email"

    def send(self, email: OutgoingEmail) -> str:
        payload = {
            "From": settings.POSTMARK_FROM_EMAIL,
            "To": email.to,
            "Subject": email.subject,
            "HtmlBody": email.html,
            "TextBody": email.text,
            "MessageStream": "outbound",
        }
        if email.tag:
            payload["Tag"] = email.tag
        try:
            resp = httpx.post(
                self.URL,
                json=payload,
                headers={
                    "Accept": "application/json",
                    "X-Postmark-Server-Token": settings.POSTMARK_SERVER_TOKEN,
                },
                timeout=15,
            )
        except httpx.HTTPError as exc:
            raise EmailError(str(exc)) from exc
        if resp.status_code != 200:
            raise EmailError(f"Postmark {resp.status_code}: {resp.text[:300]}")
        return resp.json().get("MessageID", "")


class ConsoleSender(EmailSender):
    def send(self, email: OutgoingEmail) -> str:
        OUTBOX.append(email)
        log.info("EMAIL (not sent) to=%s subject=%s\n%s", email.to, email.subject, email.text)
        return f"console-{uuid.uuid4()}"


def get_sender() -> EmailSender:
    if settings.POSTMARK_SERVER_TOKEN:
        return PostmarkSender()
    if settings.is_production:
        raise EmailError("POSTMARK_SERVER_TOKEN is not set")
    return ConsoleSender()


def render(template: str, **ctx) -> str:
    return TEMPLATES.get_template(template).render(
        app_base_url=settings.APP_BASE_URL,
        app_name=settings.APP_NAME,
        support_email=settings.SUPPORT_EMAIL,
        **ctx,
    )


def send_email(to: str, subject: str, html: str, text: str, tag: str | None = None) -> str:
    return get_sender().send(OutgoingEmail(to=to, subject=subject, html=html, text=text, tag=tag))
