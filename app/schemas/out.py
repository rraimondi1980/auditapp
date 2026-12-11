"""Serializers for API responses (plain dicts; money always in integer cents)."""

from decimal import Decimal

from app.models import Baseline, Customer, Diff, Digest, Invoice, LineItem


def _num(v: Decimal | None) -> float | None:
    # Quantities and confidences only; money is never passed through here.
    return float(v) if v is not None else None


def _qty(v: Decimal | None) -> str | None:
    if v is None:
        return None
    return format(v.normalize(), "f") if v == v.to_integral() else str(v)


def customer_out(c: Customer, forwarding_address: str | None = None) -> dict:
    return {
        "id": str(c.id),
        "email": c.email,
        "name": c.name,
        "industry": c.industry,
        "is_admin": c.is_admin,
        "subscription_status": c.subscription_status,
        "current_period_end": c.current_period_end.isoformat() if c.current_period_end else None,
        "digest_enabled": c.digest_enabled,
        "timezone": c.timezone,
        "last_invoice_received_at": (
            c.last_invoice_received_at.isoformat() if c.last_invoice_received_at else None
        ),
        "forwarding_address": forwarding_address,
    }


def line_out(li: LineItem) -> dict:
    return {
        "id": str(li.id),
        "position": li.position,
        "sku": li.sku,
        "description": li.description,
        "fingerprint": li.fingerprint,
        "quantity": _qty(li.quantity),
        "unit_price_cents": li.unit_price_cents,
        "total_cents": li.total_cents,
        "billing_interval": li.billing_interval,
        "interval_months": li.interval_months,
        "interval_overridden": li.interval_overridden,
        "monthly_equivalent_cents": li.monthly_equivalent_cents,
        "confidence": _num(li.parser_confidence),
        "math_ok": li.math_ok,
        "period_start": li.period_start.isoformat() if li.period_start else None,
        "period_end": li.period_end.isoformat() if li.period_end else None,
    }


def invoice_out(inv: Invoice, vendor_name: str | None, with_lines: bool = False) -> dict:
    out = {
        "id": str(inv.id),
        "vendor_id": str(inv.vendor_id) if inv.vendor_id else None,
        "vendor": vendor_name or inv.vendor_name_raw,
        "invoice_number": inv.invoice_number,
        "invoice_date": inv.invoice_date.isoformat() if inv.invoice_date else None,
        "period_start": inv.period_start.isoformat() if inv.period_start else None,
        "period_end": inv.period_end.isoformat() if inv.period_end else None,
        "renewal_date": inv.renewal_date.isoformat() if inv.renewal_date else None,
        "currency": inv.currency,
        "subtotal_cents": inv.subtotal_cents,
        "tax_cents": inv.tax_cents,
        "total_cents": inv.total_cents,
        "status": inv.status,
        "confidence": _num(inv.parser_confidence),
        "created_at": inv.created_at.isoformat() if inv.created_at else None,
        "po_number": inv.po_number,
        "agreement_id": str(inv.agreement_id) if inv.agreement_id else None,
    }
    if with_lines:
        out["lines"] = [line_out(li) for li in inv.lines]
    return out


def baseline_out(b: Baseline, vendor_name: str, expectations: list[dict]) -> dict:
    return {
        "id": str(b.id),
        "vendor_id": str(b.vendor_id),
        "vendor": vendor_name,
        "fingerprint": b.fingerprint,
        "description": b.display_description,
        "quantity": _qty(b.quantity),
        "unit_price_cents": b.unit_price_cents,
        "monthly_cost_cents": b.monthly_equivalent_cents,
        "billing_interval": b.billing_interval,
        "interval_months": b.interval_months,
        "renewal_date": b.renewal_date.isoformat() if b.renewal_date else None,
        "first_seen_on": b.first_seen_on.isoformat(),
        "last_seen_on": b.last_seen_on.isoformat(),
        "status": b.status,
        "expectations": expectations,
    }


def diff_out(d: Diff, vendor_name: str | None) -> dict:
    return {
        "id": str(d.id),
        "vendor_id": str(d.vendor_id),
        "vendor": vendor_name,
        "invoice_id": str(d.invoice_id),
        "baseline_id": str(d.baseline_id) if d.baseline_id else None,
        "fingerprint": d.fingerprint,
        "flag": d.flag,
        "severity": d.severity,
        "description": d.description,
        "old_value": d.old_value,
        "new_value": d.new_value,
        "monthly_impact_cents": d.monthly_impact_cents,
        "annual_impact_cents": d.annual_impact_cents,
        "one_time_impact_cents": d.one_time_impact_cents,
        "agreement_id": str(d.agreement_id) if d.agreement_id else None,
        "confidence": _num(d.confidence),
        "status": d.status,
        "dismissed_reason": d.dismissed_reason,
        "digest_id": str(d.digest_id) if d.digest_id else None,
        "created_at": d.created_at.isoformat() if d.created_at else None,
    }


def digest_summary_out(dg: Digest) -> dict:
    return {
        "id": str(dg.id),
        "period_start": dg.period_start.isoformat(),
        "period_end": dg.period_end.isoformat(),
        "subject": dg.subject,
        "diff_count": dg.diff_count,
        "total_monthly_impact_cents": dg.total_monthly_impact_cents,
        "total_annual_impact_cents": dg.total_annual_impact_cents,
        "total_one_time_cents": dg.total_one_time_cents,
        "status": dg.status,
        "sent_at": dg.sent_at.isoformat() if dg.sent_at else None,
    }
