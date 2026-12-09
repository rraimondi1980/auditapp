"""Free audit funnel: run the normal pipeline on a visitor's invoices, return one number.

Potential overpayment = all duplicate charges (full amount) + price increases (monthly delta x
number of invoices at or after the increase within the uploaded window). Seat jumps and renewals
are counted as "to review" but are not in the headline. The visitor also sees their recurring
monthly spend, computed from the audit customer's active baselines (never by summing uploaded
invoices, which would double or triple count months).
"""

import logging
from collections import defaultdict
from datetime import timedelta
from urllib.parse import quote

from sqlalchemy import exists, select, update
from sqlalchemy.orm import Session

from app.config import settings
from app.diff.engine import invoice_date_of, process_invoice
from app.email.sender import EmailError, render, send_email
from app.models import (
    AuditLead,
    Baseline,
    Customer,
    Diff,
    EmailEvent,
    Expectation,
    Invoice,
    LineItem,
    ParseJob,
    ReviewItem,
    Upload,
    Vendor,
)
from app.models.base import utcnow
from app.storage import delete_key

log = logging.getLogger(__name__)

MAX_AUDIT_FILES = 12
AUDIT_RETENTION = timedelta(days=30)
HEADLINE_FLAGS = ("duplicate_charge", "price_increase")


def copy_creep() -> str:
    return (
        "Vendor bills tend to creep up quietly. "
        f"{settings.APP_NAME} checks every invoice so this number doesn't."
    )


# Every table that hangs off customer_id and must move with a converted audit.
_OWNED = (Vendor, Upload, Invoice, LineItem, Baseline, Expectation, Diff, ReviewItem)


# --- money formatting for the result -----------------------------------------------------------

_SYMBOLS = {"USD": "$", "CAD": "$", "AUD": "$", "NZD": "$", "EUR": "€", "GBP": "£"}


def whole_money(cents: int, currency: str = "USD") -> str:
    """$4,280 style (rounded to whole units)."""
    units = (abs(cents) + 50) // 100
    sym = _SYMBOLS.get(currency, "")
    text = f"{'-' if cents < 0 else ''}{sym}{units:,}"
    return text if sym else f"{text} {currency}"


def spend_lines(recurring: dict[str, int], vendor_count: int) -> list[str]:
    """'You're paying $4,280/month ($51,360/year) across 7 vendors.' One line per currency."""
    vendors = f"{vendor_count} vendor{'s' if vendor_count != 1 else ''}"
    items = sorted(recurring.items(), key=lambda kv: (-kv[1], kv[0]))
    if not items:
        return []
    if len(items) == 1:
        cur, m = items[0]
        return [
            f"You're paying {whole_money(m, cur)}/month ({whole_money(m * 12, cur)}/year) "
            f"across {vendors}."
        ]
    lines = [
        f"You're paying {whole_money(m, cur)}/month ({whole_money(m * 12, cur)}/year) in {cur}"
        for cur, m in items
    ]
    lines[-1] += f", across {vendors}."
    return lines


def overpayment_line(overpayment_cents: int, currency: str = "USD") -> str:
    if overpayment_cents <= 0:
        return "No overpayments found in these invoices"
    return f"Potential overpayment found: {whole_money(overpayment_cents, currency)}"


# --- calculations (DB reads, no writes) ------------------------------------------------------


def recurring_spend(db: Session, customer_id) -> tuple[dict[str, int], int]:
    """Sum monthly equivalents of active, recurring baselines, per currency of the baseline's
    latest invoice. Returns ({currency: cents}, vendor_count)."""
    rows = db.execute(
        select(Baseline.vendor_id, Baseline.monthly_equivalent_cents, Invoice.currency)
        .join(Invoice, Invoice.id == Baseline.last_invoice_id, isouter=True)
        .where(
            Baseline.customer_id == customer_id,
            Baseline.status == "active",
            Baseline.billing_interval != "one_time",
        )
    ).all()
    totals: dict[str, int] = defaultdict(int)
    vendors = set()
    for vendor_id, monthly, currency in rows:
        totals[currency or "USD"] += monthly
        vendors.add(vendor_id)
    return dict(totals), len(vendors)


def overpayment(db: Session, customer_id) -> tuple[int, dict[str, int]]:
    """(headline overpayment cents, counts of published findings by flag)."""
    diffs = db.scalars(
        select(Diff).where(Diff.customer_id == customer_id, Diff.status == "published")
    ).all()
    counts: dict[str, int] = defaultdict(int)
    for d in diffs:
        counts[d.flag] += 1
    invoices = db.scalars(
        select(Invoice).where(Invoice.customer_id == customer_id, Invoice.status == "published")
    ).all()
    dates_by_vendor: dict = defaultdict(list)
    for inv in invoices:
        dates_by_vendor[inv.vendor_id].append(invoice_date_of(inv))
    by_id = {inv.id: inv for inv in invoices}

    total = 0
    for d in diffs:
        if d.flag == "duplicate_charge":
            total += int((d.new_value or {}).get("duplicate_total_cents") or d.monthly_impact_cents)
        elif d.flag == "price_increase":
            inv = by_id.get(d.invoice_id)
            if inv is None:
                continue
            since = invoice_date_of(inv)
            n = sum(1 for dt in dates_by_vendor[d.vendor_id] if dt >= since)
            total += d.monthly_impact_cents * max(n, 1)
    return total, dict(counts)


# --- processing ----------------------------------------------------------------------------


def _jobs_pending(db: Session, customer_id) -> bool:
    return bool(
        db.scalar(
            select(
                exists().where(
                    ParseJob.upload_id == Upload.id,
                    Upload.customer_id == customer_id,
                    ParseJob.status.in_(("queued", "running")),
                )
            )
        )
    )


def run_audit(db: Session, lead: AuditLead) -> None:
    """Diff the audit customer's parsed invoices oldest to newest, then score. Commits."""
    invoices = db.scalars(
        select(Invoice).where(Invoice.customer_id == lead.customer_id, Invoice.status == "parsed")
    ).all()
    for inv in sorted(invoices, key=lambda i: (invoice_date_of(i), i.created_at)):
        process_invoice(db, inv)
        db.flush()

    over, counts = overpayment(db, lead.customer_id)
    recurring, vendor_count = recurring_spend(db, lead.customer_id)
    lead.overpayment_cents = over
    lead.findings_summary = {
        "recurring_monthly_cents": recurring,
        "vendor_count": vendor_count,
        "counts": counts,
    }
    lead.status = "done"
    lead.finished_at = utcnow()
    db.commit()
    email_result(db, lead)


def result_payload(lead: AuditLead) -> dict:
    summary = lead.findings_summary or {}
    return {
        "status": lead.status,
        "overpayment_cents": lead.overpayment_cents,
        "counts": summary.get("counts", {}),
        "recurring_monthly_cents": summary.get("recurring_monthly_cents", {}),
        "vendor_count": summary.get("vendor_count", 0),
        "cta_url": "/signup.html",
    }


def email_result(db: Session, lead: AuditLead) -> None:
    key = f"audit_result:{lead.id}"
    if db.scalar(select(EmailEvent).where(EmailEvent.dedupe_key == key)):
        return
    p = result_payload(lead)
    currency = next(iter(p["recurring_monthly_cents"]), "USD")
    ctx = dict(
        spend=spend_lines(p["recurring_monthly_cents"], p["vendor_count"]),
        overpayment=overpayment_line(p["overpayment_cents"] or 0, currency),
        has_overpayment=(p["overpayment_cents"] or 0) > 0,
        creep=copy_creep(),
        counts=p["counts"],
        signup_url=f"{settings.APP_BASE_URL}/signup.html?email={quote(lead.email)}",
    )
    text = "\n".join(
        [*ctx["spend"], "", ctx["overpayment"], "", ctx["creep"], "", ctx["signup_url"]]
    )
    try:
        msg_id = send_email(
            lead.email,
            f"Your {settings.APP_NAME} audit result",
            render("audit_result.html.j2", **ctx),
            text,
            tag="audit_result",
        )
    except EmailError:
        log.exception("audit result email failed for lead %s", lead.id)
        return
    db.add(
        EmailEvent(
            customer_id=None,
            kind="audit_result",
            dedupe_key=key,
            postmark_message_id=msg_id,
            sent_at=utcnow(),
        )
    )
    db.commit()


def tick_audits(db: Session) -> int:
    """Called from the worker loop: finish audits whose files are all parsed."""
    done = 0
    leads = db.scalars(select(AuditLead).where(AuditLead.status == "processing")).all()
    for lead in leads:
        if _jobs_pending(db, lead.customer_id):
            continue
        try:
            run_audit(db, lead)
            done += 1
        except Exception:
            log.exception("audit %s failed", lead.id)
            db.rollback()
            lead = db.get(AuditLead, lead.id)
            lead.status = "failed"
            db.commit()
    return done


# --- conversion and cleanup ------------------------------------------------------------------


def convert_leads_for(db: Session, customer: Customer) -> int:
    """Link audit leads with this customer's email to the paying account and move the audit data
    over so nothing needs to be re-uploaded. Returns the number of leads converted.

    Data is moved only when the account has no uploads of its own yet (the normal case: someone
    runs the audit, then subscribes). Otherwise the lead is linked but its data stays on the audit
    customer, to avoid merging two sets of vendors and baselines.
    """
    leads = db.scalars(
        select(AuditLead).where(
            AuditLead.email == customer.email, AuditLead.converted_customer_id.is_(None)
        )
    ).all()
    converted = 0
    for lead in leads:
        has_own = db.scalar(select(exists().where(Upload.customer_id == customer.id)))
        if not has_own:
            for model in _OWNED:
                db.execute(
                    update(model)
                    .where(model.customer_id == lead.customer_id)
                    .values(customer_id=customer.id)
                )
            if not customer.industry and lead.industry:
                customer.industry = lead.industry
        lead.converted_customer_id = customer.id
        converted += 1
    db.flush()
    return converted


def cleanup_unconverted(db: Session, now=None) -> int:
    """Delete audit data (files + the audit customer, which cascades) after 30 days unless the
    lead converted. Commits."""
    now = now or utcnow()
    leads = db.scalars(
        select(AuditLead).where(
            AuditLead.converted_customer_id.is_(None),
            AuditLead.created_at < now - AUDIT_RETENTION,
        )
    ).all()
    removed = 0
    for lead in leads:
        for key in db.scalars(
            select(Upload.storage_key).where(Upload.customer_id == lead.customer_id)
        ):
            try:
                delete_key(key)
            except Exception:
                log.exception("could not delete %s", key)
        customer = db.get(Customer, lead.customer_id)
        if customer is not None and customer.kind == "audit":
            db.delete(customer)  # cascades to the lead and everything it owns
        else:
            db.delete(lead)
        removed += 1
    db.commit()
    return removed
