"""Health check endpoint with PostgreSQL, Redis, and arq worker status.

Checks database connectivity via SELECT 1, Redis via PING, and arq
worker presence via arq's O(1) health-check key (never KEYS *).
Returns HTTP 200 when healthy and HTTP 503 when PostgreSQL or Redis
is unavailable.
"""

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from sqlalchemy import text

from src.db.postgres import async_session_factory
from src.db.redis import get_redis
from src.lib.logger import get_logger

logger = get_logger(__name__)

router = APIRouter(tags=["health"])

ARQ_HEALTH_CHECK_KEY = "arq:queue:health-check"


async def _check_postgres() -> bool:
    """Check PostgreSQL connectivity with SELECT 1."""
    try:
        async with async_session_factory() as session:
            await session.execute(text("SELECT 1"))
        return True
    except Exception:
        logger.warning("health_pg_check_failed", exc_info=True)
        return False


async def _check_redis() -> bool:
    """Check Redis connectivity with PING."""
    try:
        redis = get_redis()
        await redis.ping()
        return True
    except Exception:
        logger.warning("health_redis_check_failed", exc_info=True)
        return False


async def _count_workers() -> int:
    """Check active arq worker presence in O(1) via arq's health-check key."""
    try:
        redis = get_redis()
        health_marker = await redis.get(ARQ_HEALTH_CHECK_KEY)
        return 1 if health_marker else 0
    except Exception:
        logger.warning("health_worker_check_failed", exc_info=True)
        return 0


def _compute_status(pg: bool, redis: bool) -> str:
    """Compute overall system status from component checks."""
    if pg and redis:
        return "ok"
    if pg or redis:
        return "degraded"
    return "error"


@router.get("/api/health")
async def health_check() -> JSONResponse:
    """Full health check with PostgreSQL, Redis, and worker status.

    Returns HTTP 200 when both PostgreSQL and Redis are healthy, or
    HTTP 503 when degraded or unavailable so orchestrators and proxies
    detect outages accurately.
    """
    pg = await _check_postgres()
    redis_ok = await _check_redis()
    workers = await _count_workers()
    status = _compute_status(pg, redis_ok)

    if status != "ok":
        logger.warning(
            "health_check_degraded",
            status=status,
            pg=pg,
            redis=redis_ok,
            workers=workers,
        )

    return JSONResponse(
        status_code=200 if status == "ok" else 503,
        content={
            "status": status,
            "pg": pg,
            "redis": redis_ok,
            "workers": workers,
        },
    )
