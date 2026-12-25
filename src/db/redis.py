"""Singleton async Redis client for arq task queue, rate limiting, and pub/sub.

Reuses a single bounded connection pool per event loop so callers do not
leak sockets/file descriptors on every request. Call close_redis() during
application or worker shutdown to dispose of the pool cleanly.
"""

import asyncio

import redis.asyncio as aioredis

from src.config import settings
from src.lib.logger import get_logger

logger = get_logger(__name__)

MAX_REDIS_CONNECTIONS = 20

_client: aioredis.Redis | None = None
_client_url: str | None = None
_client_loop: asyncio.AbstractEventLoop | None = None


def _current_running_loop() -> asyncio.AbstractEventLoop | None:
    """Return the active event loop if inside one, otherwise None."""
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


def get_redis() -> aioredis.Redis:
    """Return the shared async Redis client singleton.

    Lazily creates a single Redis client with a bounded connection pool
    for the configured ``settings.redis_url`` and current event loop.
    Callers must NOT call ``aclose()`` on the returned client; use
    ``close_redis()`` on shutdown.

    Returns:
        Shared async Redis client connected to the configured URL.
    """
    global _client, _client_url, _client_loop
    running_loop = _current_running_loop()

    loop_changed = (
        _client_loop is not None
        and (_client_loop.is_closed() or (running_loop is not None and _client_loop is not running_loop))
    )

    if _client is None or _client_url != settings.redis_url or loop_changed:
        _client = aioredis.from_url(
            settings.redis_url,
            decode_responses=True,
            max_connections=MAX_REDIS_CONNECTIONS,
        )
        _client_url = settings.redis_url
        _client_loop = running_loop
    return _client


async def close_redis() -> None:
    """Close the shared module-level Redis client and reset the singleton."""
    global _client, _client_url, _client_loop
    if _client is not None:
        client = _client
        loop = _client_loop
        _client = None
        _client_url = None
        _client_loop = None
        if loop is not None and loop.is_closed():
            return
        logger.info("closing_redis")
        try:
            await client.aclose()
        except RuntimeError:
            # Event loop bound to an earlier connection pool already closed
            pass
