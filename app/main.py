"""Monolith: both APIs and the web frontend on one port.

Used for local development without Docker (`uvicorn app.main:app --reload`) and by the
test suite. In Docker Compose the same code runs split into apartments-service and
bookings-service behind the nginx gateway, and the frontend has its own container.
"""

import asyncio
import contextlib
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

from fastapi import Request
from fastapi.responses import FileResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from app.app_factory import TAG_APARTMENTS, TAG_BOOKINGS, create_app
from app.routers import apartments, bookings

app = create_app(
    service="monolith",
    routers=[apartments.router, bookings.router],
    tags=[TAG_APARTMENTS, TAG_BOOKINGS],
)

APP_DIR = Path(__file__).resolve().parent
FRONTEND_DIR = APP_DIR.parent / "frontend" / "public"
STATIC_DIR = FRONTEND_DIR / "static"
NO_CACHE_HEADERS = {
    "Cache-Control": "no-cache, no-store, must-revalidate",
    "Pragma": "no-cache",
    "Expires": "0",
}


class NoCacheStaticFiles(StaticFiles):
    """StaticFiles subclass that attaches no-cache headers to prevent browser caching during development."""

    async def get_response(self, path: str, scope: Any) -> Response:
        response = await super().get_response(path, scope)
        response.headers.update(NO_CACHE_HEADERS)
        return response


if STATIC_DIR.is_dir():
    app.mount("/static", NoCacheStaticFiles(directory=str(STATIC_DIR)), name="static")


def _get_app_mtime() -> float:
    """Return the most recent modification time of backend and frontend source files."""
    latest = 0.0
    for directory in (APP_DIR, FRONTEND_DIR):
        with contextlib.suppress(OSError):
            for p in directory.rglob("*"):
                if p.is_file() and not p.name.startswith((".", "__")):
                    with contextlib.suppress(OSError):
                        latest = max(latest, p.stat().st_mtime)
    return latest


@app.get("/dev/live-reload/ping", include_in_schema=False)
def dev_live_reload_ping() -> dict[str, bool]:
    """Tell the browser that live reload is available (only on this development server)."""
    return {"live_reload": True}


@app.get("/dev/live-reload", include_in_schema=False)
async def dev_live_reload(request: Request) -> StreamingResponse:
    """Server-Sent Events endpoint signaling file changes for instant live reloading."""

    async def event_generator() -> AsyncGenerator[str, None]:
        initial_mtime = _get_app_mtime()
        while True:
            if await request.is_disconnected():
                break
            await asyncio.sleep(0.4)
            current_mtime = _get_app_mtime()
            if current_mtime > initial_mtime:
                yield "data: reload\n\n"
                break
            yield ": ping\n\n"

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={**NO_CACHE_HEADERS, "Connection": "keep-alive", "X-Accel-Buffering": "no"},
    )


@app.api_route("/", methods=["GET", "HEAD"], include_in_schema=False, response_model=None)
def root() -> Response:
    """Serve the single-page web application frontend, or fallback to API docs."""
    index_file = FRONTEND_DIR / "index.html"
    if index_file.is_file():
        return FileResponse(str(index_file), media_type="text/html", headers=NO_CACHE_HEADERS)
    return RedirectResponse(url="/docs")
