"""Mindee Invoice API parser — stub.

To switch: implement `parse()` with Mindee's Invoice API (map its line_items to ParsedLine, with
field confidences 0-100), then set PARSER_BACKEND=mindee and MINDEE_API_KEY.
"""

from app.parsing.base import InvoiceParser, ParseResult


class MindeeParser(InvoiceParser):
    name = "mindee"

    def parse(self, data, *, filename, content_type, storage_key) -> ParseResult:
        raise NotImplementedError("Mindee parser is a stub; set PARSER_BACKEND=textract")
