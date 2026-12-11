"""Swappable invoice parser interface.

To add a parser (Mindee, Veryfi, ...): create one file with a subclass of InvoiceParser and
register it in `get_parser()`. Everything downstream works on ParsedInvoice / ParsedLine.
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

PDF_TYPES = {"application/pdf"}
IMAGE_TYPES = {"image/png", "image/jpeg", "image/jpg"}
CSV_TYPES = {"text/csv", "application/csv"}
XLSX_TYPES = {"application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}

EXTENSION_TYPES = {
    ".pdf": "application/pdf",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".csv": "text/csv",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}


class ParseError(Exception):
    """The file could not be read as an invoice (permanent; do not retry)."""


@dataclass
class ParsedLine:
    description: str
    sku: str | None = None
    quantity: Decimal | None = None
    unit_price_cents: int | None = None
    total_cents: int | None = None
    period_start: date | None = None
    period_end: date | None = None
    billing_interval: str | None = None  # explicit, when the source states it
    renewal_date: date | None = None
    # Per-field parser confidence 0-100 (description, quantity, unit_price, total); None = missing.
    field_confidence: dict[str, float | None] = field(default_factory=dict)
    # Spreadsheets set a fixed line confidence (0.95 exact columns, 0.80 synonyms).
    confidence_override: float | None = None


@dataclass
class ParsedInvoice:
    vendor_name: str | None = None
    invoice_number: str | None = None
    po_number: str | None = None  # purchase order / quote number printed on the document
    invoice_date: date | None = None
    period_start: date | None = None
    period_end: date | None = None
    renewal_date: date | None = None
    currency: str = "USD"
    subtotal_cents: int | None = None
    tax_cents: int | None = None
    total_cents: int | None = None
    lines: list[ParsedLine] = field(default_factory=list)
    text: str = ""  # full document text (for the renewal regex)
    raw: dict = field(default_factory=dict)


@dataclass
class ParseResult:
    """Either finished invoices, or an external job id to poll later."""

    invoices: list[ParsedInvoice] | None = None
    pending_job_id: str | None = None


class InvoiceParser(ABC):
    name: str = "base"

    @abstractmethod
    def parse(
        self, data: bytes, *, filename: str, content_type: str, storage_key: str
    ) -> ParseResult: ...

    def poll(self, external_job_id: str) -> ParseResult:
        raise NotImplementedError(f"{self.name} has no async jobs")


def detect_content_type(filename: str, declared: str | None) -> str | None:
    """Return a supported content type, or None if the file type is not accepted."""
    ext = "." + filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if ext in EXTENSION_TYPES:
        return EXTENSION_TYPES[ext]
    declared = (declared or "").split(";")[0].strip().lower()
    if declared in PDF_TYPES | IMAGE_TYPES | CSV_TYPES | XLSX_TYPES:
        return "image/jpeg" if declared == "image/jpg" else declared
    return None


def is_spreadsheet(content_type: str) -> bool:
    return content_type in CSV_TYPES | XLSX_TYPES


def parser_name_for(content_type: str, backend: str) -> str:
    return "spreadsheet" if is_spreadsheet(content_type) else backend


def get_parser(name: str) -> InvoiceParser:
    if name == "spreadsheet":
        from app.parsing.spreadsheet import SpreadsheetParser

        return SpreadsheetParser()
    if name == "textract":
        from app.parsing.textract import TextractParser

        return TextractParser()
    if name == "mindee":
        from app.parsing.mindee import MindeeParser

        return MindeeParser()
    raise ValueError(f"Unknown parser backend: {name}")
