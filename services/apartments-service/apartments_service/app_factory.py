"""Builds the apartments-service FastAPI application.

Schema creation belongs to Alembic; the lifespan only prepares the data
directory and releases database connections on shutdown.
"""

import asyncio
import logging
import math
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from typing import Any

from fastapi import APIRouter, FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import text

from apartments_service.clients import close_shared_client
from apartments_service.config import get_settings
from apartments_service.database import engine
from apartments_service.tracing import setup_tracing

logger = logging.getLogger(__name__)

settings = get_settings()

TAG_APARTMENTS = {
    "name": "Apartments",
    "description": "Apartment listing catalog (US1) and date-range availability search (US3).",
}
TAG_BOOKINGS = {
    "name": "Bookings",
    "description": "Guest stay reservations (US2) and overlap conflict prevention engine (US4).",
}
TAG_SYSTEM = {
    "name": "System",
    "description": "System health and operational monitoring.",
}


BackgroundTask = Callable[[asyncio.Event], Awaitable[None]]


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, Any]:
    """Prepare storage, run event workers, release resources on shutdown."""
    settings.ensure_data_dir()
    stop = asyncio.Event()
    tasks = [asyncio.create_task(worker(stop)) for worker in app.state.background_tasks]
    try:
        yield
    finally:
        stop.set()
        if tasks:
            try:
                await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=10.0)
            except asyncio.TimeoutError:
                logger.warning("Shutdown timed out, forcing cancellation of background tasks.")
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
        engine.dispose()
        close_shared_client()


def _json_safe(value: Any) -> Any:
    """Replace NaN/Infinity (not valid JSON) with strings so error bodies can be serialized."""
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, dict):
        return {key: _json_safe(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_json_safe(item) for item in value]
    return value


async def request_validation_exception_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    """Return 422 for invalid input, including payloads containing NaN or Infinity.

    FastAPI's default handler echoes the rejected input back; with NaN/Infinity that
    echo is not serializable and the client would get a 500 instead of a 422.
    """
    return JSONResponse(
        status_code=422,
        content={"detail": _json_safe(jsonable_encoder(exc.errors()))},
    )


def create_app(
    *,
    service: str,
    routers: Sequence[APIRouter],
    tags: Sequence[dict[str, str]],
    title: str | None = None,
    background_tasks: Sequence[BackgroundTask] = (),
) -> FastAPI:
    """Create a FastAPI app with the given routers plus the shared /health endpoint.

    `service` is reported by /health so it is visible which container answered.
    """
    app = FastAPI(
        title=title or settings.app_title,
        description=settings.app_description,
        version=settings.app_version,
        openapi_tags=[*tags, TAG_SYSTEM],
        docs_url="/docs",
        redoc_url="/redoc",
        openapi_url="/openapi.json",
        lifespan=lifespan,
    )
    app.state.background_tasks = tuple(background_tasks)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.add_exception_handler(RequestValidationError, request_validation_exception_handler)  # type: ignore[arg-type]

    for router in routers:
        app.include_router(router)

    # No-op unless OTEL_EXPORTER_OTLP_ENDPOINT is set (Docker Compose points it at Jaeger).
    setup_tracing(app, service, engine)

    @app.get(
        "/health",
        tags=["System"],
        summary="Health check",
        description="Check whether the API service is alive and healthy.",
    )
    def health_check() -> dict[str, str]:
        """Return current API service status."""
        return {
            "status": "ok",
            "app": settings.app_title,
            "version": settings.app_version,
            "service": service,
        }

    @app.get(
        "/ready",
        tags=["System"],
        include_in_schema=False,
        summary="Readiness check",
        description="Verify that the service can reach its own database.",
        responses={503: {"description": "Database is not reachable"}},
    )
    def readiness_check() -> JSONResponse:
        """Return 200 only when the service database answers a trivial query."""
        try:
            with engine.connect() as connection:
                connection.execute(text("SELECT 1"))
        except Exception as exc:  # pragma: no cover - depends on the database
            logger.warning("readiness check failed for %s: %s", service, exc)
            return JSONResponse(
                status_code=503,
                content={"status": "unavailable", "service": service},
            )
        return JSONResponse(
            status_code=200,
            content={"status": "ready", "service": service},
        )

    return app
