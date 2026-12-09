import re

_MONTHS = r"(jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*"
_NOISE = re.compile(
    # Additions to the spec's pattern (see DECISIONS.md): ISO dates, and a month name followed
    # by a day number ("Dec 1 - Dec 31"), so the day numbers do not leak into the fingerprint.
    r"\b\d{4}-\d{1,2}-\d{1,2}\b"
    rf"|\b{_MONTHS}\.?\s+\d{{1,2}}(st|nd|rd|th)?\b"
    # The spec's pattern: month names, years, d/m(/y) dates, seat counts.
    rf"|\b{_MONTHS}\b|\b20\d{{2}}\b|\b\d{{1,2}}/\d{{1,2}}(/\d{{2,4}})?\b"
    r"|\b\d+\s*(seats?|users?|devices?|licenses?|licences?|endpoints?|mailboxes|workstations?)\b"
)


def normalize_text(s: str) -> str:
    s = s.lower()
    s = _NOISE.sub(" ", s)
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def fingerprint(sku: str | None, description: str) -> str:
    if sku and sku.strip():
        return "sku:" + re.sub(r"[^a-z0-9]", "", sku.lower())
    return "desc:" + normalize_text(description)


# --- vendor names -------------------------------------------------------------------------

_VENDOR_SUFFIXES = {"inc", "llc", "ltd", "corp", "corporation", "co"}


def normalize_vendor(name: str) -> str:
    """Lowercase, strip punctuation and legal suffixes (inc, llc, ltd, corp, corporation, co)."""
    s = re.sub(r"[^a-z0-9 ]+", " ", name.lower())
    words = [w for w in s.split() if w not in _VENDOR_SUFFIXES]
    return " ".join(words)
