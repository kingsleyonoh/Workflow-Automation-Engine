"""FastAPI application entry point for the Workflow Automation Engine.

Creates the FastAPI app with CORS, rate limiting, auth middleware,
error handlers, and registers all API routers. Uses lifespan for
startup/shutdown hooks.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from starlette.exceptions import HTTPException as StarletteHTTPException

from src.api.executions import router as executions_router
from src.api.health import router as health_router
from src.api.metrics import router as metrics_router
from src.api.middleware.auth import AuthMiddleware
from src.api.middleware.body_limit import BodySizeLimitMiddleware
from src.api.middleware.errors import (
    app_error_handler,
    http_exception_handler,
    unhandled_exception_handler,
)
from src.api.middleware.rate_limit import RateLimitMiddleware
from src.api.tenants import router as tenants_router
from src.api.webhooks import router as webhooks_router
from src.api.workflows import router as workflows_router
from src.config import settings
from src.db.postgres import dispose_engine
from src.db.redis import close_redis
from src.lib.logger import configure_logging, get_logger
from src.lib.utils import AppError
from src.queue.tasks import close_arq_pool
from src.triggers.cron import start_scheduler, stop_scheduler

logger = get_logger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Application lifespan handler for startup and shutdown events.

    Startup: configure logging, initialize connections.
    Shutdown: close connections and clean up resources.
    """
    configure_logging()
    logger.info(
        "app_startup",
        env=settings.env,
        host=settings.host,
        port=settings.port,
    )

    # Start cron scheduler (skip in testing to avoid DB access)
    if not settings.is_testing:
        try:
            await start_scheduler()
        except Exception:
            if settings.tenant_rls_enabled:
                raise
            logger.warning("cron_scheduler_startup_failed", exc_info=True)

    yield

    logger.info("app_shutdown")
    await stop_scheduler()
    await close_arq_pool()
    await dispose_engine()
    await close_redis()


app = FastAPI(
    title="Workflow Automation Engine",
    description="Backend engine for executing multi-step DAG workflows.",
    version="0.1.0",
    lifespan=lifespan,
    docs_url=None if settings.is_production else "/docs",
    redoc_url=None if settings.is_production else "/redoc",
    openapi_url=None if settings.is_production else "/openapi.json",
)

# Starlette middleware runs LIFO (last registered wraps outermost).
# Request flow:
#   CORSMiddleware -> RateLimitMiddleware -> BodySizeLimitMiddleware
#   -> AuthMiddleware -> Router.
# This ensures unauthenticated floods are rate-limited and oversized
# payloads are rejected BEFORE hitting Postgres/bcrypt, and CORS headers
# are attached even on 401/413/429 responses.

# 1. Innermost: Auth middleware — validates X-API-Key or Bearer token
app.add_middleware(AuthMiddleware)

# 2. Body size limit — enforces MAX_PAYLOAD_SIZE across all endpoints
app.add_middleware(BodySizeLimitMiddleware)

# 3. Middle: Rate limiting — Redis sliding window counter, bounded per-route keys
app.add_middleware(RateLimitMiddleware)

# 3. Outermost: CORS — permissive in development, restrict in production
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"] if settings.is_development else [],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Wire error handlers into the app
app.add_exception_handler(AppError, app_error_handler)  # type: ignore[arg-type]
app.add_exception_handler(StarletteHTTPException, http_exception_handler)  # type: ignore[arg-type]
app.add_exception_handler(Exception, unhandled_exception_handler)  # type: ignore[arg-type]

# Register API routers
app.include_router(health_router)
app.include_router(tenants_router)
app.include_router(workflows_router)
app.include_router(executions_router)
app.include_router(metrics_router)
app.include_router(webhooks_router)
