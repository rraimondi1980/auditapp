"""CSV / XLSX invoices: pandas + openpyxl, column-name mapping with a small synonyms list.

No AI. A column maps by exact name (confidence 0.95) or by synonym (0.80).
Rows are grouped into invoices by (vendor, invoice_number, invoice_date) when those columns exist,
so a multi-month export becomes several invoices.
"""

import io
import re

import pandas as pd

from app.parsing.base import InvoiceParser, ParsedInvoice, ParsedLine, ParseError, ParseResult
from app.parsing.normalize_output import (
    detect_currency,
    normalize_interval,
    parse_date,
    parse_money_cents,
    parse_quantity,
)

EXACT_CONFIDENCE = 0.95
SYNONYM_CONFIDENCE = 0.80

# canonical name -> synonyms (compared after lowercasing and turning _ and - into spaces)
SYNONYMS: dict[str, list[str]] = {
    "description": [
        "item",
        "product",
        "service",
        "name",
        "line item",
        "item description",
        "product name",
        "details",
        "plan",
    ],
    "quantity": ["qty", "seats", "users", "licenses", "licences", "units", "count", "devices"],
    "unit_price": ["unit price", "price", "rate", "unit cost", "price each", "cost per unit"],
    "total": [
        "amount",
        "line total",
        "extended price",
        "ext price",
        "total price",
        "cost",
        "charge",
        "line amount",
    ],
    "sku": ["product code", "part number", "item code", "code", "sku id"],
    "billing_interval": ["interval", "frequency", "billing frequency", "term", "billing cycle"],
    "vendor": ["supplier", "provider", "company", "vendor name", "merchant", "billed by"],
    "invoice_number": ["invoice #", "invoice no", "invoice", "invoice id", "bill number"],
    "po_number": [
        "po",
        "po #",
        "po no",
        "purchase order",
        "purchase order number",
        "quote number",
        "quote #",
        "quote no",
    ],
    "invoice_date": ["date", "bill date", "billing date"],
    "period_start": ["service start", "start date", "from", "start"],
    "period_end": ["service end", "end date", "to", "end"],
    "renewal_date": ["renewal", "renews on", "expiry", "expiration date"],
    "currency": ["curr", "currency code"],
}

CORE = ("description", "quantity", "unit_price", "total")


def _norm_header(h) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[_\-]+", " ", str(h).strip().lower()))


def map_columns(headers: list) -> tuple[dict[str, str], bool]:
    """Return ({canonical: original header}, all_core_columns_exact)."""
    normed = {_norm_header(h): h for h in headers}
    mapping: dict[str, str] = {}
    exact_core = True
    for canonical, syns in SYNONYMS.items():
        exact = canonical.replace("_", " ")
        if exact in normed:
            mapping[canonical] = normed[exact]
            continue
        for syn in syns:
            if syn in normed and normed[syn] not in mapping.values():
                mapping[canonical] = normed[syn]
                if canonical in CORE:
                    exact_core = False
                break
    return mapping, exact_core


def _read_frame(data: bytes, content_type: str) -> pd.DataFrame:
    try:
        if content_type == "text/csv" or content_type == "application/csv":
            text = data.decode("utf-8-sig", errors="replace")
            return pd.read_csv(io.StringIO(text), dtype=str, keep_default_na=False)
        return pd.read_excel(io.BytesIO(data), dtype=str, engine="openpyxl").fillna("")
    except Exception as exc:  # pandas raises many types for malformed files
        raise ParseError(f"Could not read spreadsheet: {exc}") from exc


def _cell(row, mapping, key):
    col = mapping.get(key)
    if col is None:
        return None
    v = row[col]
    if v is None:
        return None
    v = str(v).strip()
    return v or None


class SpreadsheetParser(InvoiceParser):
    name = "spreadsheet"

    def parse(self, data, *, filename, content_type, storage_key) -> ParseResult:
        df = _read_frame(data, content_type)
        if df.empty:
            raise ParseError("Spreadsheet has no rows")
        mapping, exact_core = map_columns(list(df.columns))
        if "description" not in mapping or not ({"total", "unit_price"} & mapping.keys()):
            raise ParseError(
                "Spreadsheet needs a description column and a total or unit price column. "
                f"Found columns: {', '.join(map(str, df.columns))}"
            )
        conf = EXACT_CONFIDENCE if exact_core else SYNONYM_CONFIDENCE

        groups: dict[tuple, ParsedInvoice] = {}
        for _, row in df.iterrows():
            desc = _cell(row, mapping, "description")
            if not desc:
                continue
            key = (
                _cell(row, mapping, "vendor"),
                _cell(row, mapping, "invoice_number"),
                _cell(row, mapping, "invoice_date"),
            )
            inv = groups.get(key)
            if inv is None:
                inv = ParsedInvoice(
                    vendor_name=key[0],
                    invoice_number=key[1],
                    po_number=_cell(row, mapping, "po_number"),
                    invoice_date=parse_date(key[2]),
                    currency=(_cell(row, mapping, "currency") or "").upper()
                    or detect_currency(_cell(row, mapping, "total"))
                    or "USD",
                    raw={"columns": {k: str(v) for k, v in mapping.items()}, "rows": []},
                )
                groups[key] = inv
            p_start = parse_date(_cell(row, mapping, "period_start"))
            p_end = parse_date(_cell(row, mapping, "period_end"))
            renewal = parse_date(_cell(row, mapping, "renewal_date"))
            inv.lines.append(
                ParsedLine(
                    description=desc,
                    sku=_cell(row, mapping, "sku"),
                    quantity=parse_quantity(_cell(row, mapping, "quantity")),
                    unit_price_cents=parse_money_cents(_cell(row, mapping, "unit_price")),
                    total_cents=parse_money_cents(_cell(row, mapping, "total")),
                    period_start=p_start,
                    period_end=p_end,
                    billing_interval=normalize_interval(_cell(row, mapping, "billing_interval")),
                    renewal_date=renewal,
                    confidence_override=conf,
                )
            )
            inv.raw["rows"].append({str(k): str(v) for k, v in row.items()})
            inv.period_start = inv.period_start or p_start
            inv.period_end = inv.period_end or p_end
            inv.renewal_date = inv.renewal_date or renewal

        if not groups:
            raise ParseError("Spreadsheet has no line items")
        for inv in groups.values():
            inv.total_cents = sum(
                (ln.total_cents if ln.total_cents is not None else 0) for ln in inv.lines
            )
        return ParseResult(invoices=list(groups.values()))
