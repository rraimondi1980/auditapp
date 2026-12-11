"""Tolerance constants for the diff engine. Money is always integer cents."""

PRICE_PCT_THRESHOLD = 0.02  # flag unit price increases of 2% or more...
PRICE_MIN_MONTHLY_IMPACT_CENTS = 100  # ...and at least $1.00/month total impact
SEAT_JUMP_MIN_UNITS = 3  # quantity up by 3+ units...
SEAT_JUMP_PCT = 0.15  # ...or by 15%+, whichever is smaller trigger
GHOST_GRACE_DAYS = 35  # vendors bill in arrears; allow a billing cycle
RENEWAL_WINDOW_DAYS = 45
MATCH_THRESHOLD = 0.88  # fuzzy line match (0-1)
CONFIDENCE_PUBLISH = 0.80  # below this, a finding goes to the review queue
INVOICE_CONFIDENCE_MIN = 0.75  # below this, the whole invoice is held
MATH_TOLERANCE_PCT = 0.02  # quantity * unit price vs total

# Agreed prices (owner decision 2026-12-11): "Above agreed price" only when the overcharge is
# more than 1% of the agreed amount AND more than $1 (whichever is larger). The $1 floor also
# applies to "Over the agreed total".
AGREED_PRICE_MIN_PCT = 0.01
AGREED_MIN_CENTS = 100

# Not in the spec's table; see docs/DECISIONS.md.
PRICE_HIGH_PCT = 0.10  # price_increase severity high at >= 10%...
HIGH_MONTHLY_IMPACT_CENTS = 5000  # ...or >= $50/month (also used for seat_jump severity)
NEW_ITEM_MEDIUM_CENTS = 2500  # new_item severity medium at >= $25/month
VENDOR_FUZZY_MIN = 92  # rapidfuzz token_set_ratio for vendor resolution
