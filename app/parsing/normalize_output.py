"""Helpers that turn messy parser strings into cents, dates and billing intervals."""

import re
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from dateutil import parser as dateparser

_MONEY_CLEAN = re.compile(r"[^0-9.\-]")
_CURRENCY_SYMBOLS = {"$": "USD", "€": "EUR", "£": "GBP"}
_CURRENCY_CODES = {"USD", "CAD", "EUR", "GBP", "AUD", "NZD"}


def to_cents(value: Decimal) -> int:
    return int((value * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def parse_money_cents(s) -> int | None:
    """'$1,234.56' -> 123456; '(12.00)' -> -1200; numbers pass through. Never uses floats."""
    if s is None:
        return None
    if isinstance(s, int):
        return s * 100
    if isinstance(s, Decimal):
        return to_cents(s)
    if isinstance(s, float):
        if s != s:  # NaN from pandas
            return None
        return to_cents(Decimal(str(s)))
    text = str(s).strip()
    if not text:
        return None
    negative = text.startswith("(") and text.endswith(")") or text.startswith("-")
    cleaned = _MONEY_CLEAN.sub("", text.replace(",", "")).lstrip("-")
    if not cleaned or cleaned == ".":
        return None
    try:
        cents = to_cents(Decimal(cleaned))
    except InvalidOperation:
        return None
    return -cents if negative else cents


def parse_quantity(s) -> Decimal | None:
    if s is None:
        return None
    if isinstance(s, float):
        if s != s:
            return None
        return Decimal(str(s))
    if isinstance(s, int | Decimal):
        return Decimal(s)
    m = re.search(r"-?\d[\d,]*(\.\d+)?", str(s))
    if not m:
        return None
    try:
        return Decimal(m.group(0).replace(",", ""))
    except InvalidOperation:
        return None


def detect_currency(*texts: str | None) -> str | None:
    for t in texts:
        if not t:
            continue
        for code in _CURRENCY_CODES:
            if re.search(rf"\b{code}\b", t):
                return code
        for sym, code in _CURRENCY_SYMBOLS.items():
            if sym in t:
                return code
    return None


def parse_date(s) -> date | None:
    if s is None:
        return None
    if isinstance(s, date):
        return s if type(s) is date else s.date()  # datetime / pandas Timestamp -> date
    text = str(s).strip()
    if not text or text.lower() in {"nan", "nat", "none"}:
        return None
    try:
        return dateparser.parse(text, fuzzy=True).date()
    except (ValueError, OverflowError):
        return None


_RANGE = re.compile(
    r"(?P<a>[A-Za-z]{3,9}\.? \d{1,2},? \d{4}|\d{1,2}/\d{1,2}/\d{2,4}|\d{4}-\d{2}-\d{2})"
    r"\s*(?:-|–|to|through|thru)\s*"
    r"(?P<b>[A-Za-z]{3,9}\.? \d{1,2},? \d{4}|\d{1,2}/\d{1,2}/\d{2,4}|\d{4}-\d{2}-\d{2})",
    re.IGNORECASE,
)


def parse_period(text: str | None) -> tuple[date | None, date | None]:
    """Find a 'Dec 1, 2026 - Dec 31, 2026' style range in free text."""
    if not text:
        return None, None
    m = _RANGE.search(text)
    if not m:
        return None, None
    return parse_date(m.group("a")), parse_date(m.group("b"))


_RENEWAL = re.compile(
    r"renew(?:s|al)\s*(?:on|date)?\s*:?\s*"
    r"(?P<d>[A-Za-z]{3,9}\.? \d{1,2},? \d{4}|\d{1,2}/\d{1,2}/\d{2,4}|\d{4}-\d{2}-\d{2})",
    re.IGNORECASE,
)


def find_renewal_date(text: str | None) -> date | None:
    if not text:
        return None
    m = _RENEWAL.search(text)
    return parse_date(m.group("d")) if m else None


_YEAR_WORDS = re.compile(
    r"\b(annual|annually|yearly|per year|/\s?yr|/\s?year|12[- ]months?|1[- ]year)\b"
)
_MONTH_WORDS = re.compile(r"\b(monthly|per month|/\s?mo|/\s?month|1[- ]month)\b")
_QUARTER_WORDS = re.compile(r"\b(quarterly|per quarter|/\s?qtr|/\s?quarter|3[- ]months?)\b")
_ONE_TIME_WORDS = re.compile(
    r"\b(one[- ]time|setup|set-up|onboarding|installation|activation fee|hardware)\b"
)


def normalize_interval(value) -> str | None:
    if value is None:
        return None
    v = str(value).strip().lower()
    if not v or v == "nan":
        return None
    if v in {"month", "monthly", "mo", "m", "1 month", "per month"}:
        return "month"
    if v in {"year", "yearly", "annual", "annually", "yr", "y", "12 months", "per year"}:
        return "year"
    if v in {"quarter", "quarterly", "qtr", "q", "3 months", "per quarter"}:
        return "quarter"
    if v in {"one_time", "one-time", "one time", "once", "setup", "onetime"}:
        return "one_time"
    return None


def infer_interval(
    description: str,
    period_start: date | None,
    period_end: date | None,
    explicit: str | None = None,
) -> str:
    """month / quarter / year / one_time / unknown, from an explicit value, wording, then the
    period length. "custom" is never inferred; customers set it as an override."""
    norm = normalize_interval(explicit)
    if norm:
        return norm
    d = description.lower()
    if _ONE_TIME_WORDS.search(d):
        return "one_time"
    if _YEAR_WORDS.search(d):
        return "year"
    if _QUARTER_WORDS.search(d):
        return "quarter"
    if _MONTH_WORDS.search(d):
        return "month"
    if period_start and period_end:
        days = (period_end - period_start).days
        if 300 <= days <= 400:
            return "year"
        if 85 <= days <= 95:
            return "quarter"
        if 25 <= days <= 35:
            return "month"
    return "unknown"
