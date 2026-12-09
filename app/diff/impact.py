"""Money math. Integer cents only; Decimal for intermediate products, never floats."""

from decimal import ROUND_HALF_UP, Decimal


def round_cents(value: Decimal | int) -> int:
    return int(Decimal(value).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


# Stored billing_interval values. "unknown" is treated as monthly (locked decision).
STORED_INTERVALS = ("month", "quarter", "year", "custom", "one_time", "unknown")
FIXED_MONTHS = {"month": 1, "unknown": 1, "quarter": 3, "year": 12}
MAX_CUSTOM_MONTHS = 120

# Customer-facing override vocabulary -> stored value.
OVERRIDE_TO_STORED = {
    "one_time": "one_time",
    "monthly": "month",
    "quarterly": "quarter",
    "yearly": "year",
    "custom": "custom",
}
STORED_TO_OVERRIDE = {v: k for k, v in OVERRIDE_TO_STORED.items()}


def interval_length_months(billing_interval: str, interval_months: int | None = None) -> int | None:
    """Months per billing period; None for one_time."""
    if billing_interval == "one_time":
        return None
    if billing_interval == "custom":
        if not interval_months or interval_months < 1:
            return 1  # defensive: a custom interval without a length behaves like monthly
        return interval_months
    return FIXED_MONTHS.get(billing_interval, 1)


def to_monthly(
    amount_cents: int | Decimal, billing_interval: str, interval_months: int | None = None
) -> int:
    """Convert an amount billed per `billing_interval` to a monthly equivalent.

    month and unknown -> as is (unknown is treated as monthly); quarter -> /3; year -> /12;
    custom -> /interval_months; one_time -> 0.
    """
    months = interval_length_months(billing_interval, interval_months)
    if months is None:
        return 0
    return round_cents(Decimal(amount_cents) / months)


def monthly_equivalent(
    total_cents: int, billing_interval: str, interval_months: int | None = None
) -> int:
    return to_monthly(total_cents, billing_interval, interval_months)


def annual(monthly_cents: int) -> int:
    return monthly_cents * 12


def qty_times_price(quantity: Decimal | int, unit_price_cents: int) -> int:
    return round_cents(Decimal(quantity) * unit_price_cents)


def fmt_usd(cents: int, currency: str = "USD") -> str:
    sign = "-" if cents < 0 else ""
    cents = abs(cents)
    symbol = {"USD": "$", "CAD": "$", "AUD": "$", "NZD": "$", "EUR": "€", "GBP": "£"}.get(
        currency, ""
    )
    text = f"{sign}{symbol}{cents // 100:,}.{cents % 100:02d}"
    return text if symbol else f"{text} {currency}"
