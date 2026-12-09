"""Vendor resolution: exact normalized name / alias, then rapidfuzz, then create."""

import uuid

from rapidfuzz import fuzz
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Vendor, VendorAlias

from .config import VENDOR_FUZZY_MIN
from .normalize import normalize_vendor

# Common shorthand seen on statements; resolved before lookup.
KNOWN_ALIASES = {
    "msft": "microsoft",
    "ms": "microsoft",
    "intuit quickbooks": "quickbooks",
    "intuit": "quickbooks",
}

_CATEGORY_WORDS = {
    "backup": ("backup", "datto", "acronis", "veeam", "backblaze", "carbonite", "druva", "axcient"),
    "security": (
        "antivirus",
        "sentinelone",
        "crowdstrike",
        "sophos",
        "bitdefender",
        "webroot",
        "eset",
        "huntress",
        "malwarebytes",
        "norton",
        "mcafee",
        "security",
    ),
}


def canonical_vendor_name(raw: str) -> str:
    norm = normalize_vendor(raw)
    return KNOWN_ALIASES.get(norm, norm)


def guess_category(norm: str) -> str | None:
    for category, words in _CATEGORY_WORDS.items():
        if any(w in norm for w in words):
            return category
    return None


def pick_vendor(norm: str, candidates: list[tuple[uuid.UUID, list[str]]]) -> uuid.UUID | None:
    """Pure: exact name/alias match first, then best token_set_ratio >= VENDOR_FUZZY_MIN."""
    for vid, names in candidates:
        if norm in names:
            return vid
    best_id, best = None, 0.0
    for vid, names in candidates:
        for name in names:
            score = fuzz.token_set_ratio(norm, name)
            if score > best:
                best_id, best = vid, score
    return best_id if best >= VENDOR_FUZZY_MIN else None


def resolve_vendor(db: Session, customer_id: uuid.UUID, raw_name: str | None) -> Vendor | None:
    """Return the customer's vendor for `raw_name`, creating it if new. None if no usable name."""
    if not raw_name or not raw_name.strip():
        return None
    norm = canonical_vendor_name(raw_name)
    if not norm:
        return None

    vendors = db.scalars(select(Vendor).where(Vendor.customer_id == customer_id)).all()
    aliases: dict[uuid.UUID, list[str]] = {v.id: [v.normalized_name] for v in vendors}
    if vendors:
        rows = db.execute(
            select(VendorAlias.vendor_id, VendorAlias.alias_normalized).where(
                VendorAlias.vendor_id.in_([v.id for v in vendors])
            )
        ).all()
        for vid, alias in rows:
            aliases[vid].append(alias)

    vid = pick_vendor(norm, list(aliases.items()))
    if vid is not None:
        if norm not in aliases[vid]:
            db.add(VendorAlias(vendor_id=vid, alias_normalized=norm))
            db.flush()
        return next(v for v in vendors if v.id == vid)

    vendor = Vendor(
        customer_id=customer_id,
        display_name=raw_name.strip(),
        normalized_name=norm,
        category=guess_category(norm),
    )
    db.add(vendor)
    db.flush()
    db.add(VendorAlias(vendor_id=vendor.id, alias_normalized=norm))
    db.flush()
    return vendor
