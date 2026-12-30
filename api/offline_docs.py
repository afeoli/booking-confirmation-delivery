"""Swagger UI served from vendored local assets, so /docs works without a CDN.

FastAPI's default /docs pulls swagger-ui css/js from cdn.jsdelivr.net and a favicon from
fastapi.tiangolo.com. The files under ui/vendor/swagger-ui/ are a pinned copy of
swagger-ui-dist (see VERSION there) served by the app's own /ui static mount. If those
assets are missing, callers keep FastAPI's default CDN-backed /docs instead of breaking.
"""
from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.responses import HTMLResponse

SWAGGER_ASSET_FILES = ("swagger-ui-bundle.js", "swagger-ui.css")
SWAGGER_MOUNT_PREFIX = "/ui/vendor/swagger-ui"


def swagger_asset_dir(ui_dir: str | Path) -> Path:
    return Path(ui_dir) / "vendor" / "swagger-ui"


def offline_swagger_ui_available(ui_dir: str | Path) -> bool:
    directory = swagger_asset_dir(ui_dir)
    return all((directory / name).is_file() for name in SWAGGER_ASSET_FILES)


def swagger_ui_response(app: FastAPI) -> HTMLResponse:
    """Swagger UI HTML that loads the bundle and CSS from the local /ui mount."""
    return get_swagger_ui_html(
        openapi_url=app.openapi_url or "/openapi.json",
        title=f"{app.title} · Swagger UI",
        swagger_js_url=f"{SWAGGER_MOUNT_PREFIX}/swagger-ui-bundle.js",
        swagger_css_url=f"{SWAGGER_MOUNT_PREFIX}/swagger-ui.css",
        swagger_favicon_url="data:,",
    )


def register_offline_swagger_ui(app: FastAPI) -> None:
    """Register GET /docs on ``app``. Must run before any single-segment catch-all route."""

    @app.get("/docs", include_in_schema=False)
    async def swagger_ui() -> HTMLResponse:
        return swagger_ui_response(app)
