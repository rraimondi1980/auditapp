"""Money math. Integer cents only; Decimal for intermediate products, never floats."""

from decimal import ROUND_HALF_UP, Decimal


def round_cents(value: Decimal | int) -> int:
    return int(Decimal(value).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def to_monthly(amount_cents: int | Decimal, billing_interval: str) -> int:
    """Convert an amount billed per `billing_interval` to a monthly equivalent.

    year -> /12; one_time -> 0; month and unknown -> as is (unknown is treated as monthly).
    """
    if billing_interval == "year":
        return round_cents(Decimal(amount_cents) / 12)
    if billing_interval == "one_time":
        return 0
    return round_cents(amount_cents)


def monthly_equivalent(total_cents: int, billing_interval: str) -> int:
    return to_monthly(total_cents, billing_interval)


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
