"""Redis-based rate limiting middleware for FastAPI.

Uses a sliding window counter with Redis INCR + EXPIRE to enforce
per-route request limits keyed on bounded route buckets (never raw paths)
so random URLs or UUID path segments cannot bypass limits or exhaust Redis
memory. Injects X-RateLimit-* headers on all responses and returns 429 Too
Many Requests when the limit is exceeded.
"""

import time

from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from src.db.redis import get_redis
from src.lib.logger import get_logger
from src.lib.utils import create_error_response

logger = get_logger(__name__)

# Per-route rate limit configuration: (method, path_prefix, limit)
# More specific prefixes MUST appear before shorter prefixes.
ROUTE_LIMITS: list[tuple[str, str, int]] = [
    ("POST", "/api/tenants/register", 5),
    ("POST", "/api/tenants/me/rotate-key", 5),
    ("POST", "/api/workflows/", 30),
    ("POST", "/api/workflows", 20),
    ("PUT", "/api/workflows/", 20),
    ("DELETE", "/api/workflows/", 20),
    ("POST", "/api/executions/", 20),
    ("GET", "/api/executions/", 100),
    ("GET", "/api/metrics/", 30),
    ("GET", "/api/", 100),
    ("POST", "/api/", 100),
    ("POST", "/webhooks/", 100),
]

DEFAULT_LIMIT = 100
WINDOW_SECONDS = 60

# Single-RTT atomic sliding-window increment + expiry guard.
_RATE_LIMIT_LUA = """
local current = redis.call('INCR', KEYS[1])
local ttl = redis.call('TTL', KEYS[1])
if current == 1 or ttl == -1 then
    redis.call('EXPIRE', KEYS[1], ARGV[1])
    ttl = tonumber(ARGV[1])
elseif ttl < 0 then
    ttl = tonumber(ARGV[1])
end
return {current, ttl}
"""


def _match_route_limit(method: str, path: str) -> tuple[str, int]:
    """Match a request method and path to a bounded route bucket and RPM limit.

    Args:
        method: HTTP method (GET, POST, etc.).
        path: Request URL path.

    Returns:
        Tuple of ``(bucket_name, max_requests_per_minute)``.
    """
    for route_method, route_prefix, limit in ROUTE_LIMITS:
        if method == route_method and path.startswith(route_prefix):
            return f"{route_method}:{route_prefix}", limit
    return f"{method}:default", DEFAULT_LIMIT


def _get_rate_limit(method: str, path: str) -> int:
    """Determine the rate limit for a given request method and path."""
    _, limit = _match_route_limit(method, path)
    return limit


def _get_client_key(request: Request) -> str:
    """Extract a client identifier from the request for rate limiting.

    Uses the client IP address (honoring uvicorn --proxy-headers).
    Falls back to 'unknown' if unavailable.
    """
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


class RateLimitMiddleware(BaseHTTPMiddleware):
    """Middleware that enforces per-route rate limits using Redis.

    Tracks request counts in Redis using bounded route-bucket keys.
    Adds X-RateLimit-Limit, X-RateLimit-Remaining, and X-RateLimit-Reset
    headers to all responses. Returns 429 when limit is exceeded.
    """

    async def dispatch(
        self,
        request: Request,
        call_next: RequestResponseEndpoint,
    ) -> Response:
        """Check rate limit and add headers to response."""
        path = request.url.path
        method = request.method

        bucket, limit = _match_route_limit(method, path)
        client_key = _get_client_key(request)
        redis_key = f"ratelimit:{client_key}:{bucket}"

        now = int(time.time())
        window_reset = now + WINDOW_SECONDS

        try:
            redis = get_redis()
            current_raw, ttl_raw = await redis.eval(
                _RATE_LIMIT_LUA, 1, redis_key, WINDOW_SECONDS
            )
            current = int(current_raw)
            ttl = int(ttl_raw)

            reset_at = now + ttl
            remaining = max(0, limit - current)

        except Exception:
            logger.warning(
                "rate_limit_redis_error",
                bucket=bucket,
                client=client_key,
                exc_info=True,
            )
            # Fail open: allow request if Redis is down
            response = await call_next(request)
            response.headers["X-RateLimit-Limit"] = str(limit)
            response.headers["X-RateLimit-Remaining"] = str(limit)
            response.headers["X-RateLimit-Reset"] = str(window_reset)
            return response

        if current > limit:
            return JSONResponse(
                status_code=429,
                content=create_error_response(
                    code="RATE_LIMIT_EXCEEDED",
                    message="Too many requests. Please try again later.",
                ),
                headers={
                    "X-RateLimit-Limit": str(limit),
                    "X-RateLimit-Remaining": "0",
                    "X-RateLimit-Reset": str(reset_at),
                    "Retry-After": str(ttl),
                },
            )

        response = await call_next(request)
        response.headers["X-RateLimit-Limit"] = str(limit)
        response.headers["X-RateLimit-Remaining"] = str(remaining)
        response.headers["X-RateLimit-Reset"] = str(reset_at)
        return response
