"""Serve the static frontend with the product name and domains filled in.

Pages under frontend/ say {{APP_NAME}}, {{APP_DOMAIN}}, {{INBOUND_DOMAIN}} and {{SUPPORT_EMAIL}}
instead of hard-coding them, so renaming the product is a settings change (APP_NAME,
APP_DOMAIN) plus a redeploy. Only .html responses are rewritten; CSS, JS and images are served
as files.
"""

from html import escape
from pathlib import Path

from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from starlette.responses import FileResponse

from app.config import settings


def brand_tokens() -> dict[str, str]:
    return {
        "{{APP_NAME}}": settings.APP_NAME,
        "{{APP_DOMAIN}}": settings.APP_DOMAIN,
        "{{INBOUND_DOMAIN}}": settings.INBOUND_DOMAIN,
        "{{SUPPORT_EMAIL}}": settings.SUPPORT_EMAIL,
    }


def fill_brand(text: str) -> str:
    for token, value in brand_tokens().items():
        text = text.replace(token, escape(value))
    return text


class BrandedStaticFiles(StaticFiles):
    async def get_response(self, path: str, scope):
        response = await super().get_response(path, scope)
        if isinstance(response, FileResponse) and (response.media_type or "").startswith(
            "text/html"
        ):
            body = Path(response.path).read_text(encoding="utf-8")
            # No ETag / Last-Modified: the bytes depend on settings, not only on the file.
            return HTMLResponse(
                fill_brand(body),
                status_code=response.status_code,
                headers={"Cache-Control": "no-cache"},
            )
        return response
