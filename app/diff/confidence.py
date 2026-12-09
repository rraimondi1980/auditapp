from decimal import Decimal

from .config import CONFIDENCE_PUBLISH, INVOICE_CONFIDENCE_MIN, MATH_TOLERANCE_PCT


def line_confidence(fields: dict[str, float | None], math_ok: bool) -> float:
    vals = [(v if v is not None else 50.0) for v in fields.values()]
    conf = min(vals) / 100 if vals else 0.5
    return round(conf * (1.0 if math_ok else 0.7), 3)


def finding_confidence(invoice_conf: float, line_conf: float, match_conf: float) -> float:
    return round(min(invoice_conf, line_conf) * match_conf, 3)


def spreadsheet_line_confidence(base: float, math_ok: bool) -> float:
    """Spreadsheets: 0.95 (exact column names) or 0.80 (synonyms), same math penalty."""
    return round(base * (1.0 if math_ok else 0.7), 3)


def math_ok(quantity: Decimal, unit_price_cents: int, total_cents: int) -> bool:
    """|quantity x unit_price - total| / total <= MATH_TOLERANCE_PCT."""
    expected = Decimal(unit_price_cents) * quantity
    if total_cents == 0:
        return expected == 0
    return abs(expected - total_cents) / abs(Decimal(total_cents)) <= Decimal(
        str(MATH_TOLERANCE_PCT)
    )


def invoice_confidence(
    line_confs: list[float], *, missing_total: bool, missing_date: bool, missing_vendor: bool
) -> float:
    """Mean of line confidences, x0.8 if total, date or vendor is missing."""
    if not line_confs:
        return 0.0
    conf = sum(line_confs) / len(line_confs)
    if missing_total or missing_date or missing_vendor:
        conf *= 0.8
    return round(conf, 3)


def invoice_is_held(invoice_conf: float) -> bool:
    return invoice_conf < INVOICE_CONFIDENCE_MIN


def finding_publishes(confidence: float) -> bool:
    return confidence >= CONFIDENCE_PUBLISH
