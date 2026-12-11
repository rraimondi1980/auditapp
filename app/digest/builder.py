"""Weekly digest: select published, undigested findings; group, total, render, store, send."""

import hashlib
import hmac
import logging
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import settings
from app.diff.impact import fmt_usd
from app.email.sender import EmailError, render, send_email
from app.models import Customer, Diff, Digest, EmailEvent, Invoice, ReviewItem, Vendor
from app.models.base import as_utc, utcnow

log = logging.getLogger(__name__)

SECTION_ORDER = [
    ("ghost_charge", "Ghost charges"),
    ("above_agreed_price", "Above agreed price"),
    ("more_than_ordered", "More than ordered"),
    ("not_on_agreement", "Not on the agreement"),
    ("over_agreed_total", "Over the agreed total"),
    ("price_increase", "Price increases"),
    ("seat_jump", "Seat-count changes"),
    ("duplicate_charge", "Duplicate charges"),
    ("new_item", "New items"),
    ("renewal_upcoming", "Upcoming renewals"),  # last; never added into the totals
]
NOT_IN_TOTALS = {"renewal_upcoming"}


# --- pure assembly --------------------------------------------------------------------------


@dataclass
class DigestItem:
    id: str
    flag: str
    vendor: str
    description: str
    old: str | None
    new: str | None
    monthly_impact_cents: int
    annual_impact_cents: int
    link: str
    one_time_impact_cents: int | None = None  # one-time overcharge (agreed prices)


@dataclass
class DigestContent:
    sections: list[tuple[str, list[DigestItem]]] = field(default_factory=list)
    total_monthly_cents: int = 0
    total_annual_cents: int = 0
    total_one_time_cents: int = 0

    @property
    def count(self) -> int:
        return sum(len(items) for _, items in self.sections)


def _change_text(d: Diff) -> tuple[str | None, str | None]:
    old, new = d.old_value or {}, d.new_value or {}
    if d.flag == "price_increase":
        return fmt_usd(old.get("unit_price_cents", 0)), fmt_usd(new.get("unit_price_cents", 0))
    if d.flag == "seat_jump":
        return str(old.get("quantity")), str(new.get("quantity"))
    if d.flag == "ghost_charge" and new.get("reason") == "expected_quantity":
        return f"{old.get('expected_quantity')} used", f"{new.get('quantity')} billed"
    if d.flag == "renewal_upcoming":
        return None, new.get("renewal_date")
    if d.flag == "above_agreed_price":
        return f"{fmt_usd(old.get('unit_price_cents', 0))} agreed", fmt_usd(
            new.get("unit_price_cents", 0)
        )
    return None, None


def _size(d: Diff) -> int:
    return (
        d.one_time_impact_cents if d.one_time_impact_cents is not None else d.monthly_impact_cents
    )


def assemble(diffs: list[Diff], vendor_names: dict, base_url: str) -> DigestContent:
    """Sort by impact (desc), group by flag in SECTION_ORDER, total excluding renewals. One-time
    overcharges have their own total (they are not per month)."""
    ordered = sorted(diffs, key=_size, reverse=True)
    content = DigestContent()
    for flag, heading in SECTION_ORDER:
        items = []
        for d in ordered:
            if d.flag != flag:
                continue
            old, new = _change_text(d)
            items.append(
                DigestItem(
                    id=str(d.id),
                    flag=d.flag,
                    vendor=vendor_names.get(d.vendor_id, "Unknown vendor"),
                    description=d.description,
                    old=old,
                    new=new,
                    monthly_impact_cents=d.monthly_impact_cents,
                    annual_impact_cents=d.annual_impact_cents,
                    link=f"{base_url}/dashboard.html?diff={d.id}",
                    one_time_impact_cents=d.one_time_impact_cents,
                )
            )
        if items:
            content.sections.append((heading, items))
    counted = [d for d in diffs if d.flag not in NOT_IN_TOTALS]
    content.total_monthly_cents = sum(d.monthly_impact_cents for d in counted)
    content.total_annual_cents = sum(d.annual_impact_cents for d in counted)
    content.total_one_time_cents = sum(d.one_time_impact_cents or 0 for d in counted)
    return content


def should_send(finding_count: int, invoices_this_week: int) -> bool:
    """Skip the email when there is nothing to report, unless an invoice arrived this week (then
    a short 'All clear')."""
    return finding_count > 0 or invoices_this_week > 0


def subject_for(content: DigestContent) -> str:
    if content.count == 0:
        return f"{settings.APP_NAME}: all clear this week"
    if content.total_monthly_cents > 0:
        return f"{settings.APP_NAME} found {fmt_usd(content.total_monthly_cents)}/month in changes"
    if content.total_one_time_cents > 0:
        return f"{settings.APP_NAME} found {fmt_usd(content.total_one_time_cents)} in overcharges"
    return (
        f"{settings.APP_NAME}: {content.count} change{'s' if content.count != 1 else ''} this week"
    )


# --- unsubscribe tokens ---------------------------------------------------------------------


def unsubscribe_token(customer_id: uuid.UUID) -> str:
    msg = f"unsubscribe:{customer_id}".encode()
    return hmac.new(settings.JWT_SECRET.encode(), msg, hashlib.sha256).hexdigest()[:32]


def unsubscribe_url(customer_id: uuid.UUID) -> str:
    token = unsubscribe_token(customer_id)
    return f"{settings.APP_BASE_URL}/api/unsubscribe?c={customer_id}&t={token}"


# --- DB side --------------------------------------------------------------------------------


@dataclass
class BuiltDigest:
    customer: Customer
    period_start: date
    period_end: date
    diffs: list[Diff]
    content: DigestContent
    invoices_this_week: int
    waiting_review: int
    subject: str
    html: str
    text: str

    @property
    def should_send(self) -> bool:
        return should_send(self.content.count, self.invoices_this_week)


def build_digest(db: Session, customer: Customer, now: datetime | None = None) -> BuiltDigest:
    """Build this week's digest without sending or marking anything."""
    now = as_utc(now) or utcnow()
    week_ago = now - timedelta(days=7)
    diffs = list(
        db.scalars(
            select(Diff).where(
                Diff.customer_id == customer.id,
                Diff.status == "published",
                Diff.digest_id.is_(None),
            )
        )
    )
    names = dict(
        db.execute(
            select(Vendor.id, Vendor.display_name).where(Vendor.customer_id == customer.id)
        ).all()
    )
    content = assemble(diffs, names, settings.APP_BASE_URL)
    invoices_this_week = (
        db.scalar(
            select(func.count())
            .select_from(Invoice)
            .where(Invoice.customer_id == customer.id, Invoice.created_at >= week_ago)
        )
        or 0
    )
    waiting = (
        db.scalar(
            select(func.count())
            .select_from(ReviewItem)
            .where(ReviewItem.customer_id == customer.id, ReviewItem.status == "open")
        )
        or 0
    )
    ctx = dict(
        content=content,
        fmt=fmt_usd,
        invoices_this_week=invoices_this_week,
        waiting_review=waiting,
        unsubscribe_url=unsubscribe_url(customer.id),
        dashboard_url=f"{settings.APP_BASE_URL}/dashboard.html",
    )
    return BuiltDigest(
        customer=customer,
        period_start=week_ago.date(),
        period_end=now.date(),
        diffs=diffs,
        content=content,
        invoices_this_week=invoices_this_week,
        waiting_review=waiting,
        subject=subject_for(content),
        html=render("digest.html.j2", **ctx),
        text=render("digest.txt.j2", **ctx),
    )


def week_key(customer_id: uuid.UUID, now: datetime) -> str:
    y, w, _ = now.isocalendar()
    return f"digest:{customer_id}:{y}-W{w:02d}"


def send_weekly_digest(db: Session, customer: Customer, now: datetime | None = None) -> Digest:
    """Build, store, mark and send. Commits. On send failure the digest is stored as 'failed' and
    the findings are left unmarked so they go out next run."""
    now = as_utc(now) or utcnow()
    built = build_digest(db, customer, now)
    digest = Digest(
        customer_id=customer.id,
        period_start=built.period_start,
        period_end=built.period_end,
        subject=built.subject,
        html=built.html,
        text=built.text,
        diff_count=built.content.count,
        total_monthly_impact_cents=built.content.total_monthly_cents,
        total_annual_impact_cents=built.content.total_annual_cents,
        total_one_time_cents=built.content.total_one_time_cents,
        status="skipped",
    )
    db.add(digest)
    if not built.should_send:
        db.commit()
        return digest

    db.flush()
    for d in built.diffs:
        d.digest_id = digest.id
    db.flush()
    try:
        msg_id = send_email(customer.email, built.subject, built.html, built.text, tag="digest")
    except EmailError:
        log.exception("digest send failed for customer %s", customer.id)
        digest.status = "failed"
        for d in built.diffs:
            d.digest_id = None
        db.commit()
        return digest
    digest.status = "sent"
    digest.sent_at = utcnow()
    digest.postmark_message_id = msg_id
    db.add(
        EmailEvent(
            customer_id=customer.id,
            kind="digest",
            dedupe_key=week_key(customer.id, now),
            postmark_message_id=msg_id,
            sent_at=digest.sent_at,
        )
    )
    db.commit()
    return digest
