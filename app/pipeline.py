"""Ingest pipeline: raw file -> upload + parse job -> invoice + line items -> diff engine."""

import hashlib
import logging
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.diff.confidence import (
    invoice_confidence,
    line_confidence,
    math_ok,
    spreadsheet_line_confidence,
)
from app.diff.impact import monthly_equivalent, qty_times_price
from app.diff.normalize import fingerprint, normalize_text
from app.diff.vendors import resolve_vendor
from app.intervals import apply_overrides
from app.models import Customer, Invoice, LineItem, ParseJob, Upload
from app.models.base import utcnow
from app.parsing.base import ParsedInvoice, ParsedLine, parser_name_for
from app.parsing.normalize_output import infer_interval
from app.storage import put_bytes, raw_key

log = logging.getLogger(__name__)

MAX_FILE_BYTES = 10 * 1024 * 1024


def store_upload(
    db: Session,
    customer: Customer,
    *,
    data: bytes,
    filename: str,
    content_type: str,
    source: str,
    vendor_hint: str | None = None,
    email_message_id: str | None = None,
    email_from: str | None = None,
    queue_parse: bool = True,
) -> tuple[Upload, bool]:
    """Store a raw file and queue a parse job. Returns (upload, created).

    Identical files (same SHA-256 for the same customer) are ignored: the existing upload is
    returned with created=False.
    """
    sha = hashlib.sha256(data).hexdigest()
    existing = db.scalar(
        select(Upload).where(Upload.customer_id == customer.id, Upload.sha256 == sha)
    )
    if existing is not None:
        return existing, False

    key = raw_key(customer.id, sha, filename)
    put_bytes(key, data, content_type)
    upload = Upload(
        customer_id=customer.id,
        source=source,
        filename=filename,
        content_type=content_type,
        size_bytes=len(data),
        storage_key=key,
        sha256=sha,
        vendor_hint=(vendor_hint or None),
        email_message_id=email_message_id,
        email_from=email_from,
    )
    db.add(upload)
    db.flush()
    if queue_parse:
        db.add(
            ParseJob(
                upload_id=upload.id,
                status="queued",
                parser=parser_name_for(content_type, settings.PARSER_BACKEND),
            )
        )
    if source != "agreement":  # a quote or PO is not an invoice
        customer.last_invoice_received_at = utcnow()
    db.flush()
    return upload, True


def _complete_line(pl: ParsedLine) -> tuple[Decimal, int, int, bool]:
    """Fill in whichever of quantity / unit price / total is missing. Returns
    (quantity, unit_price_cents, total_cents, math_ok)."""
    qty = pl.quantity if pl.quantity is not None and pl.quantity != 0 else Decimal(1)
    unit, total = pl.unit_price_cents, pl.total_cents
    if total is None and unit is not None:
        total = qty_times_price(qty, unit)
    elif unit is None and total is not None:
        unit = int((Decimal(total) / qty).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    elif unit is None and total is None:
        unit = total = 0
    ok = True
    if pl.quantity is not None and pl.unit_price_cents is not None and pl.total_cents is not None:
        ok = math_ok(qty, unit, total)
    return qty, unit, total, ok


def build_line(pl: ParsedLine, inv: ParsedInvoice) -> dict:
    """Pure: ParsedLine -> LineItem column values (plus confidence)."""
    qty, unit, total, ok = _complete_line(pl)
    p_start = pl.period_start or inv.period_start
    p_end = pl.period_end or inv.period_end
    interval = infer_interval(pl.description, p_start, p_end, pl.billing_interval)
    if pl.confidence_override is not None:
        conf = spreadsheet_line_confidence(pl.confidence_override, ok)
    else:
        fields = {
            k: pl.field_confidence.get(k)
            for k in ("description", "quantity", "unit_price", "total")
        }
        conf = line_confidence(fields, ok)
    return {
        "sku": pl.sku,
        "description": pl.description,
        "description_norm": normalize_text(pl.description),
        "fingerprint": fingerprint(pl.sku, pl.description),
        "quantity": qty,
        "unit_price_cents": unit,
        "total_cents": total,
        "billing_interval": interval,
        "monthly_equivalent_cents": monthly_equivalent(total, interval),
        "parser_confidence": conf,
        "period_start": p_start,
        "period_end": p_end,
        "math_ok": ok,
        "renewal_date": pl.renewal_date,
    }


def _json_safe(obj):
    if isinstance(obj, dict):
        return {str(k): _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, list | tuple):
        return [_json_safe(v) for v in obj]
    if isinstance(obj, Decimal | date):
        return str(obj)
    if isinstance(obj, bytes):
        return None
    return obj


def build_invoice(db: Session, upload: Upload, parsed: ParsedInvoice) -> Invoice:
    """Create the invoice and its line items, resolve the vendor, score confidence.

    Leaves status='parsed'; the caller runs the publish gate / diff (app.diff.engine).
    """
    vendor = resolve_vendor(db, upload.customer_id, parsed.vendor_name or upload.vendor_hint)
    line_values = [build_line(pl, parsed) for pl in parsed.lines]
    renewal = parsed.renewal_date or next(
        (lv["renewal_date"] for lv in line_values if lv["renewal_date"]), None
    )
    conf = invoice_confidence(
        [lv["parser_confidence"] for lv in line_values],
        missing_total=parsed.total_cents is None,
        missing_date=parsed.invoice_date is None,
        missing_vendor=vendor is None,
    )
    invoice = Invoice(
        customer_id=upload.customer_id,
        vendor_id=vendor.id if vendor else None,
        upload_id=upload.id,
        invoice_number=parsed.invoice_number,
        invoice_date=parsed.invoice_date,
        period_start=parsed.period_start,
        period_end=parsed.period_end,
        renewal_date=renewal,
        currency=parsed.currency or "USD",
        subtotal_cents=parsed.subtotal_cents,
        tax_cents=parsed.tax_cents,
        total_cents=parsed.total_cents,
        parser_confidence=Decimal(str(conf)),
        status="parsed",
        raw_json=_json_safe({"parsed": parsed.raw, "text": parsed.text[:20000]}),
        vendor_name_raw=parsed.vendor_name or upload.vendor_hint,
        po_number=parsed.po_number,
    )
    db.add(invoice)
    db.flush()
    for pos, lv in enumerate(line_values):
        lv = dict(lv)
        lv.pop("renewal_date")
        db.add(
            LineItem(
                invoice_id=invoice.id,
                customer_id=upload.customer_id,
                vendor_id=invoice.vendor_id,
                position=pos,
                **{**lv, "parser_confidence": Decimal(str(lv["parser_confidence"]))},
            )
        )
    db.flush()
    db.refresh(invoice, ["lines"])
    # Lines the customer has re-classified before (e.g. "this is billed yearly") keep that.
    apply_overrides(db, invoice)
    return invoice
