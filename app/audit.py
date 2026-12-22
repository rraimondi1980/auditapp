"""Free audit funnel: run the normal pipeline on a visitor's invoices, return one number.

Potential overpayment = all duplicate charges (full amount) + price increases (monthly delta x
number of invoices at or after the increase within the uploaded window) + unused seats (billed
quantity above what the visitor says they use, counted once, for the latest bill only). Seat jumps
and renewals are counted as "to review" but are not in the headline. The visitor also sees their
recurring monthly spend, computed from the audit customer's active baselines (never by summing
uploaded invoices, which would double or triple count months).

Unused seats can't be seen on a bill, so between processing and the result the audit asks "How many
do you actually use?" about the items billed in quantity (status "asking"). Skipping is fine, and an
audit nobody answers finishes by itself after USAGE_WAIT.
"""

import logging
from collections import defaultdict
from datetime import datetime, timedelta
from decimal import Decimal
from urllib.parse import quote

from sqlalchemy import delete, exists, select, update
from sqlalchemy.orm import Session

from app.config import settings
from app.diff import rules
from app.diff.engine import (
    baseline_view,
    invoice_date_of,
    invoice_view,
    load_baselines,
    load_expectations,
    process_invoice,
    save_findings,
)
from app.diff.impact import round_cents
from app.diff.match import match_line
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
from app.models.base import as_utc, utcnow
from app.storage import delete_key

log = logging.getLogger(__name__)

MAX_AUDIT_FILES = 12
AUDIT_RETENTION = timedelta(days=30)

# "How many do you actually use?"
MAX_USAGE_ITEMS = 12
USAGE_MIN_QUANTITY = 2
USAGE_MAX_QUANTITY = 1000  # above this it's a metered quantity (minutes, emails), not a headcount
USAGE_WAIT = timedelta(minutes=30)  # then the audit finishes without an answer


USAGE_NOTE = (
    "Unused seats aren't counted here, because you haven't told us how many you use. "
    "A bill can't show that by itself."
)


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

    # What each price rise costs per unit a month, so an unused seat is counted at the old price:
    # the rise on it is already in the price_increase amount.
    rise_per_unit: dict = defaultdict(Decimal)
    for d in diffs:
        quantity = Decimal(str((d.new_value or {}).get("quantity") or 0))
        if d.flag == "price_increase" and d.invoice_id in by_id and quantity > 0:
            rise_per_unit[(d.vendor_id, d.fingerprint)] += d.monthly_impact_cents / quantity

    total = 0
    for d in diffs:
        new = d.new_value or {}
        if d.flag == "duplicate_charge":
            total += int(new.get("duplicate_total_cents") or d.monthly_impact_cents)
        elif d.flag == "price_increase":
            inv = by_id.get(d.invoice_id)
            if inv is None:
                continue
            since = invoice_date_of(inv)
            n = sum(1 for dt in dates_by_vendor[d.vendor_id] if dt >= since)
            total += d.monthly_impact_cents * max(n, 1)
        elif d.flag == "ghost_charge":
            already = rise_per_unit[(d.vendor_id, d.fingerprint)] * Decimal(
                str(new.get("extra_quantity") or 0)
            )
            total += max(d.monthly_impact_cents - round_cents(already), 0)
    return total, dict(counts)


# --- "How many do you actually use?" ----------------------------------------------------------


def usage_items(db: Session, customer_id) -> list[Baseline]:
    """Recurring items on the latest bills with a whole quantity of 2 or more, costliest first."""
    rows = db.scalars(
        select(Baseline)
        .where(
            Baseline.customer_id == customer_id,
            Baseline.status == "active",
            Baseline.billing_interval != "one_time",
            Baseline.monthly_equivalent_cents > 0,
            Baseline.quantity >= USAGE_MIN_QUANTITY,
            Baseline.quantity <= USAGE_MAX_QUANTITY,
            Baseline.last_invoice_id.is_not(None),
        )
        .order_by(Baseline.monthly_equivalent_cents.desc(), Baseline.display_description)
    ).all()
    return [b for b in rows if b.quantity == int(b.quantity)][:MAX_USAGE_ITEMS]


def usage_open(lead: AuditLead) -> bool:
    """Can the visitor still say how many they use? Yes while we're asking, and afterwards if they
    skipped it or didn't get to it in time."""
    if lead.converted_customer_id is not None:
        return False
    if lead.status == "asking":
        return True
    usage = (lead.findings_summary or {}).get("usage")
    return lead.status == "done" and usage in ("skipped", "no_reply")


def usage_questions(db: Session, lead: AuditLead) -> list[dict]:
    """What the visitor is asked about: only what their own bills say (vendor, item, quantity)."""
    if not usage_open(lead):
        return []
    items = usage_items(db, lead.customer_id)
    names = dict(
        db.execute(
            select(Vendor.id, Vendor.display_name).where(Vendor.customer_id == lead.customer_id)
        ).all()
    )
    return [
        {
            "id": str(b.id),
            "vendor": names.get(b.vendor_id, ""),
            "description": b.display_description,
            "quantity": int(b.quantity),
        }
        for b in items
    ]


def record_usage(db: Session, lead: AuditLead, used: dict) -> None:
    """Save the answers ({baseline id: number used}) and flag the unused seats on the latest bill.
    An item left out is taken as fully used. Raises KeyError for an item we didn't ask about."""
    items = {b.id: b for b in usage_items(db, lead.customer_id)}
    for item_id, number in used.items():
        b = items[item_id]
        if number >= b.quantity:
            continue
        invoice = db.get(Invoice, b.last_invoice_id)
        db.add(
            Expectation(
                customer_id=lead.customer_id,
                vendor_id=b.vendor_id,
                fingerprint=b.fingerprint,
                kind="expected_quantity",
                expected_quantity=number,
                effective_on=invoice_date_of(invoice),
                note="Answered in the free audit",
            )
        )
        db.flush()
        _flag_unused(db, invoice, b)


def _flag_unused(db: Session, invoice: Invoice, baseline: Baseline) -> None:
    view = invoice_view(invoice)
    baselines = [
        baseline_view(b) for b in load_baselines(db, invoice.customer_id, invoice.vendor_id)
    ]
    expectations = load_expectations(db, invoice.customer_id, invoice.vendor_id)
    for line in view.lines:
        base, match_conf = match_line(baselines, line.fingerprint, line.description_norm)
        if base is None or base.id != baseline.id:
            continue
        found = rules.ghost_charge(line, view, expectations, base, match_conf)
        if found:
            save_findings(db, invoice, found)
            # The unused seats already include any that were just added (no double counting).
            db.execute(
                delete(Diff).where(
                    Diff.invoice_id == invoice.id,
                    Diff.flag == "seat_jump",
                    Diff.fingerprint == baseline.fingerprint,
                )
            )
        return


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
    """Diff the audit customer's parsed invoices oldest to newest. Then ask how many they use of
    whatever is billed in quantity, or finish straight away if there's nothing to ask. Commits."""
    invoices = db.scalars(
        select(Invoice).where(Invoice.customer_id == lead.customer_id, Invoice.status == "parsed")
    ).all()
    for inv in sorted(invoices, key=lambda i: (invoice_date_of(i), i.created_at)):
        process_invoice(db, inv)
        db.flush()

    if usage_items(db, lead.customer_id):
        lead.status = "asking"
        lead.updated_at = utcnow()
        db.commit()
        return
    finish_audit(db, lead)


def finish_audit(db: Session, lead: AuditLead, usage: str = "nothing_to_ask") -> None:
    """Score the audit, mark it done and email the result (once). Commits.

    usage: answered, skipped, no_reply, or nothing_to_ask.
    """
    over, counts = overpayment(db, lead.customer_id)
    recurring, vendor_count = recurring_spend(db, lead.customer_id)
    lead.overpayment_cents = over
    lead.findings_summary = {
        "recurring_monthly_cents": recurring,
        "vendor_count": vendor_count,
        "counts": counts,
        "usage": usage,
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
        "usage": summary.get("usage"),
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
        usage_note=USAGE_NOTE if p["usage"] in ("skipped", "no_reply") else "",
        counts=p["counts"],
        signup_url=f"{settings.APP_BASE_URL}/signup.html?email={quote(lead.email)}",
    )
    note = [ctx["usage_note"], ""] if ctx["usage_note"] else []
    text = "\n".join(
        [*ctx["spend"], "", ctx["overpayment"], "", *note, ctx["creep"], "", ctx["signup_url"]]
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


def lock_lead(db: Session, lead_id) -> AuditLead | None:
    """Fresh copy, locked, so an answer and the 30-minute timeout can't both finish an audit."""
    return db.scalar(
        select(AuditLead)
        .where(AuditLead.id == lead_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


def finish_unanswered(db: Session, now: datetime | None = None) -> int:
    """Finish audits whose "How many do you use?" got no answer within USAGE_WAIT, so everyone
    still gets the result we said we'd email."""
    cutoff = (now or utcnow()) - USAGE_WAIT
    ids = db.scalars(
        select(AuditLead.id).where(AuditLead.status == "asking", AuditLead.updated_at < cutoff)
    ).all()
    done = 0
    for lead_id in ids:
        lead = lock_lead(db, lead_id)
        if lead is None or lead.status != "asking" or as_utc(lead.updated_at) >= cutoff:
            db.rollback()  # answered in the meantime
            continue
        finish_audit(db, lead, usage="no_reply")
        done += 1
    return done


def tick_audits(db: Session) -> int:
    """Called from the worker loop: process audits whose files are all parsed, and finish the ones
    nobody answered."""
    done = finish_unanswered(db)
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
