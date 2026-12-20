import json
import logging
import math
from collections.abc import Callable
from typing import TypeVar

from redis.exceptions import RedisError

from app.services.redis_client import get_redis_client

logger = logging.getLogger(__name__)

CACHE_KEY_VERSION = 1
CACHE_TTL_SECONDS = 6 * 60 * 60
_T = TypeVar("_T", int, str)


def get_cached_provider_value(
    provider: str,
    latitude: float,
    longitude: float,
    value_type: type[_T],
    fetch: Callable[[], _T | None],
) -> _T | None:
    lat_cell = math.floor((latitude + 90) * 100)
    lon_cell = math.floor((longitude + 180) * 100)
    key = f"earthguessr:v{CACHE_KEY_VERSION}:geo:{provider}:{lat_cell}:{lon_cell}"
    client = get_redis_client()

    try:
        cached_value = client.get(key)
    except RedisError:
        logger.warning("Redis geo-cache read failed for provider %s", provider, exc_info=True)
    else:
        if cached_value is not None:
            try:
                decoded_value = json.loads(cached_value)
            except json.JSONDecodeError:
                logger.warning("Ignoring invalid cached geo value for provider %s", provider)
            else:
                if isinstance(decoded_value, value_type):
                    return decoded_value
                logger.warning("Ignoring cached geo value with an unexpected type for provider %s", provider)

    fetched_value = fetch()
    if fetched_value is None:
        return None

    try:
        client.set(key, json.dumps(fetched_value), ex=CACHE_TTL_SECONDS)
    except RedisError:
        logger.warning("Redis geo-cache write failed for provider %s", provider, exc_info=True)

    return fetched_value
