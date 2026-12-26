"""Redis client setup."""

from collections.abc import Generator

from redis import Redis

from app.core.config import get_settings


def get_redis_client() -> Redis:
    """Create a Redis client using the configured URL."""

    return Redis.from_url(get_settings().redis_url, decode_responses=True)


def get_redis() -> Generator[Redis, None, None]:
    """Yield a request-scoped Redis client and close its connection pool."""

    client = get_redis_client()
    try:
        yield client
    finally:
        client.close()
