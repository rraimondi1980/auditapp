"""AWS Textract AnalyzeExpense parser.

Single-page PDFs and images: synchronous AnalyzeExpense.
Multi-page PDFs: StartExpenseAnalysis on the S3 object, polled by the worker.
"""

import re
from functools import lru_cache

from app.config import settings
from app.parsing.base import InvoiceParser, ParsedInvoice, ParsedLine, ParseError, ParseResult
from app.parsing.normalize_output import (
    detect_currency,
    find_renewal_date,
    parse_date,
    parse_money_cents,
    parse_period,
    parse_quantity,
)
from app.storage import use_s3

_PAGE_RE = re.compile(rb"/Type\s*/Page(?!s)")


def pdf_page_count(data: bytes) -> int:
    """Cheap page count without a PDF library (counts /Type /Page objects)."""
    return max(1, len(_PAGE_RE.findall(data)))


@lru_cache
def _client():
    import boto3

    return boto3.client("textract", **settings.aws_kwargs())


class TextractParser(InvoiceParser):
    name = "textract"

    def parse(self, data, *, filename, content_type, storage_key) -> ParseResult:
        multi_page = content_type == "application/pdf" and pdf_page_count(data) > 1
        if multi_page:
            if not use_s3():
                raise ParseError("Multi-page PDFs need S3 (StartExpenseAnalysis reads from S3)")
            resp = _client().start_expense_analysis(
                DocumentLocation={"S3Object": {"Bucket": settings.S3_BUCKET, "Name": storage_key}}
            )
            return ParseResult(pending_job_id=resp["JobId"])

        if use_s3():
            document = {"S3Object": {"Bucket": settings.S3_BUCKET, "Name": storage_key}}
        else:
            document = {"Bytes": data}
        resp = _client().analyze_expense(Document=document)
        return ParseResult(invoices=expense_documents_to_invoices(resp.get("ExpenseDocuments", [])))

    def poll(self, external_job_id: str) -> ParseResult:
        docs: list[dict] = []
        token = None
        while True:
            kwargs = {"JobId": external_job_id}
            if token:
                kwargs["NextToken"] = token
            resp = _client().get_expense_analysis(**kwargs)
            status = resp["JobStatus"]
            if status == "IN_PROGRESS":
                return ParseResult(pending_job_id=external_job_id)
            if status != "SUCCEEDED":
                raise ParseError(f"Textract job {status}: {resp.get('StatusMessage', '')}")
            docs.extend(resp.get("ExpenseDocuments", []))
            token = resp.get("NextToken")
            if not token:
                break
        return ParseResult(invoices=expense_documents_to_invoices(docs, merge=True))


# --- Textract JSON -> ParsedInvoice ---------------------------------------------------------


def _field(f: dict) -> tuple[str, str, float | None, str]:
    """(type, value text, value confidence 0-100, label text) for one ExpenseField."""
    ftype = (f.get("Type") or {}).get("Text", "")
    vd = f.get("ValueDetection") or {}
    label = (f.get("LabelDetection") or {}).get("Text", "")
    return ftype, vd.get("Text", ""), vd.get("Confidence"), label


def _summary(doc: dict) -> dict[str, tuple[str, float | None, str]]:
    out: dict[str, tuple[str, float | None, str]] = {}
    for f in doc.get("SummaryFields", []):
        ftype, value, conf, label = _field(f)
        key = "OTHER:" + label.lower() if ftype == "OTHER" and label else ftype
        # Keep the most confident value per type.
        if key not in out or (conf or 0) > (out[key][1] or 0):
            out[key] = (value, conf, label)
    return out


def _doc_text(doc: dict) -> str:
    return "\n".join(
        b.get("Text", "") for b in doc.get("Blocks", []) if b.get("BlockType") == "LINE"
    )


def _lines(doc: dict) -> list[ParsedLine]:
    lines: list[ParsedLine] = []
    for group in doc.get("LineItemGroups", []):
        for item in group.get("LineItems", []):
            fields: dict[str, tuple[str, float | None]] = {}
            row_text = ""
            for f in item.get("LineItemExpenseFields", []):
                ftype, value, conf, _ = _field(f)
                if ftype == "EXPENSE_ROW":
                    row_text = value
                    continue
                fields[ftype] = (value, conf)
            desc, desc_conf = fields.get("ITEM", (row_text, None))
            if not desc.strip():
                continue
            qty_s, qty_conf = fields.get("QUANTITY", (None, None))
            unit_s, unit_conf = fields.get("UNIT_PRICE", (None, None))
            total_s, total_conf = fields.get("PRICE", (None, None))
            sku, _ = fields.get("PRODUCT_CODE", (None, None))
            p_start, p_end = parse_period(desc) if desc else (None, None)
            if p_start is None and row_text:
                p_start, p_end = parse_period(row_text)
            lines.append(
                ParsedLine(
                    description=desc.strip(),
                    sku=(sku or None),
                    quantity=parse_quantity(qty_s),
                    unit_price_cents=parse_money_cents(unit_s),
                    total_cents=parse_money_cents(total_s),
                    period_start=p_start,
                    period_end=p_end,
                    field_confidence={
                        "description": desc_conf,
                        "quantity": qty_conf if qty_s else None,
                        "unit_price": unit_conf if unit_s else None,
                        "total": total_conf if total_s else None,
                    },
                )
            )
    return lines


def _to_invoice(doc: dict) -> ParsedInvoice:
    s = _summary(doc)
    text = _doc_text(doc)

    def val(key: str) -> str | None:
        return s[key][0] if key in s else None

    vendor = val("VENDOR_NAME") or val("NAME")
    total_s = val("TOTAL") or val("AMOUNT_DUE")
    period_start = period_end = None
    for key, (value, _, _) in s.items():
        if key.startswith("OTHER:") and ("period" in key or "service" in key):
            period_start, period_end = parse_period(value)
            if period_start:
                break
    if period_start is None:
        period_start, period_end = parse_period(text)

    return ParsedInvoice(
        vendor_name=vendor.strip() if vendor else None,
        invoice_number=(val("INVOICE_RECEIPT_ID") or "").strip() or None,
        po_number=(val("PO_NUMBER") or "").strip() or None,
        invoice_date=parse_date(val("INVOICE_RECEIPT_DATE")),
        period_start=period_start,
        period_end=period_end,
        renewal_date=find_renewal_date(text),
        currency=detect_currency(total_s, text) or "USD",
        subtotal_cents=parse_money_cents(val("SUBTOTAL")),
        tax_cents=parse_money_cents(val("TAX")),
        total_cents=parse_money_cents(total_s),
        lines=_lines(doc),
        text=text,
        raw=doc,
    )


def expense_documents_to_invoices(docs: list[dict], merge: bool = False) -> list[ParsedInvoice]:
    """One ParsedInvoice per ExpenseDocument. Multi-page async results are merged into one
    invoice when the pages share an invoice number (or have none), since Textract reports
    one ExpenseDocument per detected invoice/receipt."""
    invoices = [_to_invoice(d) for d in docs]
    if not merge or len(invoices) <= 1:
        return [i for i in invoices if i.lines or i.total_cents is not None]
    numbers = {i.invoice_number for i in invoices if i.invoice_number}
    if len(numbers) > 1:
        return invoices
    head = invoices[0]
    for other in invoices[1:]:
        head.lines.extend(other.lines)
        for attr in (
            "vendor_name",
            "invoice_number",
            "po_number",
            "invoice_date",
            "period_start",
            "period_end",
            "renewal_date",
            "subtotal_cents",
            "tax_cents",
            "total_cents",
        ):
            if getattr(head, attr) is None:
                setattr(head, attr, getattr(other, attr))
        head.text += "\n" + other.text
    head.raw = {"ExpenseDocuments": docs}
    return [head]
