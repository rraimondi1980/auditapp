"""Pydantic request bodies."""

import re
import uuid
from datetime import date
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field, field_validator

_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def clean_industry(v: str | None) -> str | None:
    """Free-text marketing segment (msp, dental, legal, property, home, other, ...)."""
    if v is None:
        return None
    v = re.sub(r"[^a-z0-9_-]", "", v.strip().lower())[:40]
    return v or None


class EmailIn(BaseModel):
    email: str = Field(max_length=254)
    industry: str | None = None

    @field_validator("email")
    @classmethod
    def _email(cls, v: str) -> str:
        v = v.strip().lower()
        if not _EMAIL.match(v):
            raise ValueError("Enter a valid email address")
        return v

    @field_validator("industry")
    @classmethod
    def _industry(cls, v: str | None) -> str | None:
        return clean_industry(v)


class MagicLinkIn(EmailIn):
    pass


class VerifyIn(BaseModel):
    token: str = Field(min_length=10, max_length=200)


IntervalChoice = Literal["one_time", "monthly", "quarterly", "yearly", "custom"]


class ExpectationIn(BaseModel):
    vendor_id: uuid.UUID
    fingerprint: str | None = None
    kind: Literal["cancelled", "expected_quantity", "billing_interval"]
    expected_quantity: Decimal | None = Field(default=None, ge=0)
    effective_on: date | None = None
    note: str | None = Field(default=None, max_length=500)
    # Optional on any kind, required for kind=billing_interval: overrides the item's interval.
    billing_interval: IntervalChoice | None = None
    interval_months: int | None = None  # required when billing_interval == "custom"


class LineIntervalIn(BaseModel):
    billing_interval: IntervalChoice
    interval_months: int | None = None  # required when billing_interval == "custom"


BillingChoice = Literal["one_time", "monthly", "quarterly", "yearly"]


class AgreementLineIn(BaseModel):
    description: str = Field(min_length=1, max_length=500)
    sku: str | None = Field(default=None, max_length=100)
    quantity: Decimal | None = Field(default=None, gt=0)  # empty = no quantity limit (a rate)
    unit_price_cents: int = Field(ge=0)


class AgreementIn(BaseModel):
    """Create or edit an agreement. Fields left out are unchanged. confirm=true starts using it
    (requires vendor_name, billing and at least one line)."""

    vendor_name: str | None = Field(default=None, max_length=200)
    reference: str | None = Field(default=None, max_length=100)
    billing: BillingChoice | None = None
    valid_from: date | None = None
    valid_until: date | None = None
    total_cents: int | None = Field(default=None, ge=0)
    currency: str | None = Field(default=None, pattern=r"^[A-Za-z]{3}$")
    lines: list[AgreementLineIn] | None = Field(default=None, max_length=500)
    confirm: bool = False


class DismissIn(BaseModel):
    reason: str | None = Field(default=None, max_length=500)


class ReviewResolveIn(BaseModel):
    action: Literal["approve", "edit", "reject"]
    corrected: dict | None = None


class AuditStartIn(EmailIn):
    pass


class UsageAnswerIn(BaseModel):
    id: uuid.UUID
    used: int = Field(ge=0, le=1_000_000)


class AuditUsageIn(BaseModel):
    """How many the visitor uses of each item. Leave an item out if all of them are in use."""

    answers: list[UsageAnswerIn] = Field(default_factory=list, max_length=50)


class CustomerUpdateIn(BaseModel):
    name: str | None = Field(default=None, max_length=200)
    industry: str | None = None
    digest_enabled: bool | None = None
    timezone: str | None = Field(default=None, max_length=64)

    @field_validator("industry")
    @classmethod
    def _industry(cls, v: str | None) -> str | None:
        return clean_industry(v)
