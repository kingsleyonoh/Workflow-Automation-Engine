"""Unit tests for singleton Redis client module."""

import redis.asyncio as aioredis


async def test_get_redis_returns_singleton_client():
    """get_redis returns the same singleton Redis client across calls."""
    from src.db.redis import close_redis, get_redis

    await close_redis()
    client1 = get_redis()
    client2 = get_redis()
    assert isinstance(client1, aioredis.Redis)
    assert client1 is client2
    await close_redis()


async def test_redis_client_connects_to_configured_url():
    """Redis client connects to the URL from settings."""
    from src.db.redis import close_redis, get_redis

    client = get_redis()
    result = await client.ping()
    assert result is True
    await close_redis()


async def test_redis_client_read_write():
    """Redis client can write and read data."""
    from src.db.redis import close_redis, get_redis

    client = get_redis()
    await client.set("test_redis_module_key", "test_value")
    result = await client.get("test_redis_module_key")
    assert result == "test_value"
    await client.delete("test_redis_module_key")
    await close_redis()


async def test_close_redis_disposes_connection():
    """close_redis closes the Redis connection pool cleanly and resets singleton."""
    from src.db.redis import close_redis, get_redis

    client = get_redis()
    assert await client.ping() is True
    await close_redis()
    # After close, a new get_redis creates a fresh working singleton
    client2 = get_redis()
    assert client2 is not client
    assert await client2.ping() is True
    await close_redis()
