"""The FastAPI application factory.

Run with ``uvicorn --factory todo_app.entrypoints.api.app:create_app``.

A factory (rather than a module-level ``app``) means importing this module has
no side effects, and tests can build an app with their own settings.

``lifespan`` is an async context manager: code before ``yield`` runs at
startup, code after it at shutdown. Long-lived resources (the DB engine and its
pool, the Redis client) are created there once, not per request.
"""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import structlog
from fastapi import FastAPI
from redis.asyncio import Redis

from todo_app import telemetry
from todo_app.adapters.db.session import (
    SqlUnitOfWorkFactory,
    create_engine,
    create_session_factory,
)
from todo_app.adapters.queue import CeleryJobPublisher, create_celery
from todo_app.adapters.storage.factory import build_storage
from todo_app.config import Settings, get_settings
from todo_app.entrypoints.api.deps import Container
from todo_app.entrypoints.api.errors import install_error_handlers
from todo_app.entrypoints.api.middleware import (
    BodySizeLimitMiddleware,
    RequestContextMiddleware,
)
from todo_app.entrypoints.api.routes import health, imports, tasks
from todo_app.logs import configure_logging

log = structlog.stdlib.get_logger(__name__)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    telemetry.setup(settings, service_name=settings.service_name)
    # The API publishes jobs: instrumenting Celery here adds a "publish" span
    # and puts the trace context in the message headers, so the worker's spans
    # join the same trace.
    telemetry.instrument_celery()
    configure_logging(
        level=settings.log_level,
        json=settings.log_json,
        extra_handlers=telemetry.log_handlers(),
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
        engine = create_engine(settings)
        telemetry.instrument_engine(engine)
        redis = Redis.from_url(
            settings.redis_url, socket_timeout=2, socket_connect_timeout=2
        )
        celery = create_celery(settings)
        storage = build_storage(settings)
        app.state.container = Container(
            settings=settings,
            engine=engine,
            uow_factory=SqlUnitOfWorkFactory(create_session_factory(engine)),
            publisher=CeleryJobPublisher(
                celery, timeout_s=settings.broker_publish_timeout_s
            ),
            storage=storage,
            redis=redis,
        )
        log.info("api_started", env=settings.env)
        try:
            yield
        finally:
            await storage.aclose()
            await redis.aclose()
            await engine.dispose()
            celery.close()
            log.info("api_stopped")

    app = FastAPI(
        title="todo-app",
        version="0.1.0",
        summary="Tasks from an API, documents and GitHub.",
        lifespan=lifespan,
    )
    install_error_handlers(app)
    app.include_router(health.router)
    app.include_router(tasks.router)
    app.include_router(imports.router)
    telemetry.instrument_app(app)
    upload_limit = settings.max_upload_bytes + imports.MULTIPART_OVERHEAD
    app.add_middleware(
        BodySizeLimitMiddleware, limits={("POST", "/v1/documents"): upload_limit}
    )
    # Added last so it runs first (outermost): every log line, including the
    # error handlers', has the request ID.
    app.add_middleware(RequestContextMiddleware)
    return app
