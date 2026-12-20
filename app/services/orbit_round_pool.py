import json
import logging
import secrets
import threading
import time
from dataclasses import asdict, dataclass
from urllib.parse import quote

from redis.exceptions import RedisError

from app.services.image_store import orbit_image_store
from app.services.nasa_service import NasaImageFetchError, nasa_service
from app.services.redis_client import get_redis_client

logger = logging.getLogger(__name__)

POOL_KEY_VERSION = 1
POOL_TTL_SECONDS = 6 * 60 * 60
POOL_LIMIT = 4
LOCK_TTL_SECONDS = 10 * 60
LOCK_HEARTBEAT_SECONDS = 60

_PUBLISH_ROUND_SCRIPT = """
local pool_key = KEYS[1]
local entries_key = KEYS[2]
local slots_key = KEYS[3]
local consumed_key = KEYS[4]
local finished_key = KEYS[5]
local lock_key = KEYS[6]
local round_number = ARGV[1]
local payload = ARGV[2]
local max_slots = tonumber(ARGV[3])
local ttl = tonumber(ARGV[4])
local lock_token = ARGV[5]

if redis.call("EXISTS", finished_key) == 1 then
    return -3
end
if lock_token ~= "" and redis.call("GET", lock_key) ~= lock_token then
    return -4
end
if redis.call("SISMEMBER", consumed_key, round_number) == 1 then
    return -2
end
if redis.call("SISMEMBER", slots_key, round_number) == 1
    or redis.call("HEXISTS", entries_key, round_number) == 1 then
    return 0
end

local queued = redis.call("LRANGE", pool_key, 0, -1)
for _, queued_payload in ipairs(queued) do
    local ok, queued_round = pcall(function()
        return tonumber(cjson.decode(queued_payload).round_number)
    end)
    if ok and queued_round == tonumber(round_number) then
        return 0
    end
end

local slot_count = redis.call("SCARD", slots_key)
if slot_count >= max_slots then
    return -1
end

redis.call("SADD", slots_key, round_number)
redis.call("HSET", entries_key, round_number, payload)
redis.call("RPUSH", pool_key, payload)
redis.call("LTRIM", pool_key, 0, max_slots - 1)
redis.call("EXPIRE", pool_key, ttl)
redis.call("EXPIRE", entries_key, ttl)
redis.call("EXPIRE", slots_key, ttl)
redis.call("EXPIRE", consumed_key, ttl)
return 1
"""

_TAKE_ROUND_SCRIPT = """
local pool_key = KEYS[1]
local entries_key = KEYS[2]
local consumed_key = KEYS[3]
local round_number = ARGV[1]
local ttl = tonumber(ARGV[2])

if redis.call("SISMEMBER", consumed_key, round_number) == 1 then
    return false
end

local payload = redis.call("HGET", entries_key, round_number)
if not payload then
    local queued = redis.call("LRANGE", pool_key, 0, -1)
    for _, queued_payload in ipairs(queued) do
        local ok, queued_round = pcall(function()
            return tonumber(cjson.decode(queued_payload).round_number)
        end)
        if ok and queued_round == tonumber(round_number) then
            payload = queued_payload
            break
        end
    end
end
if not payload then
    return false
end

redis.call("SADD", consumed_key, round_number)
redis.call("EXPIRE", consumed_key, ttl)
redis.call("HDEL", entries_key, round_number)
redis.call("LREM", pool_key, 0, payload)
return payload
"""

_INVALIDATE_ROUND_SCRIPT = """
local pool_key = KEYS[1]
local entries_key = KEYS[2]
local slots_key = KEYS[3]
local consumed_key = KEYS[4]
local round_number = ARGV[1]

local payload = redis.call("HGET", entries_key, round_number)
if payload then
    redis.call("LREM", pool_key, 0, payload)
else
    local queued = redis.call("LRANGE", pool_key, 0, -1)
    for _, queued_payload in ipairs(queued) do
        local ok, queued_round = pcall(function()
            return tonumber(cjson.decode(queued_payload).round_number)
        end)
        if ok and queued_round == tonumber(round_number) then
            redis.call("LREM", pool_key, 0, queued_payload)
        end
    end
end
redis.call("HDEL", entries_key, round_number)
redis.call("SREM", slots_key, round_number)
redis.call("SREM", consumed_key, round_number)
return 1
"""

_MARK_STARTED_SCRIPT = """
local pool_key = KEYS[1]
local entries_key = KEYS[2]
local consumed_key = KEYS[3]
local round_number = ARGV[1]
local ttl = tonumber(ARGV[2])

local payload = redis.call("HGET", entries_key, round_number)
if payload then
    redis.call("LREM", pool_key, 0, payload)
end
redis.call("HDEL", entries_key, round_number)
redis.call("SADD", consumed_key, round_number)
redis.call("EXPIRE", consumed_key, ttl)
return 1
"""

_FINISH_GAME_SCRIPT = """
local finished_key = KEYS[1]
local ttl = tonumber(ARGV[1])
redis.call("SET", finished_key, "1", "EX", ttl)
redis.call("DEL", KEYS[2], KEYS[3], KEYS[4], KEYS[5])
return 1
"""

_RENEW_LOCK_SCRIPT = """
if redis.call("GET", KEYS[1]) == ARGV[1] then
    return redis.call("EXPIRE", KEYS[1], ARGV[2])
end
return 0
"""

_RELEASE_LOCK_SCRIPT = """
if redis.call("GET", KEYS[1]) == ARGV[1] then
    return redis.call("DEL", KEYS[1])
end
return 0
"""


@dataclass(frozen=True)
class PreparedOrbitRound:
    round_number: int
    metadata: dict[str, object]
    image_ref: str


@dataclass(frozen=True)
class PoolImage:
    payload: PreparedOrbitRound
    image_bytes: bytes


def _game_key_part(game_id: str) -> str:
    return quote(game_id, safe="")


def _keys(game_id: str) -> tuple[str, str, str, str, str, str]:
    prefix = f"earthguessr:v{POOL_KEY_VERSION}:orbit:{_game_key_part(game_id)}"
    return (
        f"{prefix}:pool",
        f"{prefix}:entries",
        f"{prefix}:slots",
        f"{prefix}:consumed",
        f"{prefix}:finished",
        f"{prefix}:prefetch-lock",
    )


def try_take_round(game_id: str, round_number: int) -> PoolImage | None:
    pool_key, entries_key, _, consumed_key, _, _ = _keys(game_id)
    client = get_redis_client()
    serialized = client.eval(
        _TAKE_ROUND_SCRIPT,
        3,
        pool_key,
        entries_key,
        consumed_key,
        round_number,
        POOL_TTL_SECONDS,
    )
    if not serialized:
        return None

    try:
        raw_payload = json.loads(serialized)
        metadata = raw_payload["metadata"]
        image_ref = raw_payload["image_ref"]
        if not isinstance(metadata, dict) or not isinstance(image_ref, str):
            raise TypeError("Invalid prepared Orbit round fields")
        payload = PreparedOrbitRound(
            round_number=int(raw_payload["round_number"]),
            metadata=metadata,
            image_ref=image_ref,
        )
    except (json.JSONDecodeError, KeyError, TypeError, ValueError):
        logger.warning("Ignoring invalid prepared Orbit round for game %s", game_id, exc_info=True)
        invalidate_round(game_id, round_number)
        return None

    if payload.round_number != round_number:
        logger.warning("Prepared Orbit round number does not match game %s", game_id)
        invalidate_round(game_id, round_number)
        return None

    image_bytes = orbit_image_store.load(payload.image_ref)
    if image_bytes is None:
        logger.warning("Prepared Orbit image is missing for game %s", game_id)
        invalidate_round(game_id, round_number)
        return None

    return PoolImage(payload=payload, image_bytes=image_bytes)


def publish_round(
    game_id: str,
    payload: PreparedOrbitRound,
    lock_token: str | None = None,
) -> int:
    pool_key, entries_key, slots_key, consumed_key, finished_key, lock_key = _keys(game_id)
    client = get_redis_client()
    return int(
        client.eval(
            _PUBLISH_ROUND_SCRIPT,
            6,
            pool_key,
            entries_key,
            slots_key,
            consumed_key,
            finished_key,
            lock_key,
            payload.round_number,
            json.dumps(asdict(payload)),
            POOL_LIMIT,
            POOL_TTL_SECONDS,
            lock_token or "",
        )
    )


def invalidate_round(game_id: str, round_number: int) -> None:
    pool_key, entries_key, slots_key, consumed_key, _, _ = _keys(game_id)
    get_redis_client().eval(
        _INVALIDATE_ROUND_SCRIPT,
        4,
        pool_key,
        entries_key,
        slots_key,
        consumed_key,
        round_number,
    )


def mark_round_started(game_id: str, round_number: int) -> None:
    pool_key, entries_key, _, consumed_key, _, _ = _keys(game_id)
    get_redis_client().eval(
        _MARK_STARTED_SCRIPT,
        3,
        pool_key,
        entries_key,
        consumed_key,
        round_number,
        POOL_TTL_SECONDS,
    )


def finish_game(game_id: str) -> None:
    pool_key, entries_key, slots_key, consumed_key, finished_key, _ = _keys(game_id)
    get_redis_client().eval(
        _FINISH_GAME_SCRIPT,
        5,
        finished_key,
        pool_key,
        entries_key,
        slots_key,
        consumed_key,
        POOL_TTL_SECONDS,
    )


class _LockHeartbeat:
    def __init__(self, game_id: str, token: str) -> None:
        self._lock_key = _keys(game_id)[5]
        self._token = token
        self._stop = threading.Event()
        self.lost = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join()

    def _run(self) -> None:
        client = get_redis_client()
        while not self._stop.wait(LOCK_HEARTBEAT_SECONDS):
            try:
                renewed = client.eval(
                    _RENEW_LOCK_SCRIPT,
                    1,
                    self._lock_key,
                    self._token,
                    LOCK_TTL_SECONDS,
                )
            except RedisError:
                logger.warning("Orbit prefetch lock renewal failed", exc_info=True)
                self.lost.set()
                return
            if not renewed:
                logger.warning("Orbit prefetch lock lease was lost")
                self.lost.set()
                return


def prefetch_game_rounds(game_id: str) -> None:
    _, _, _, _, _, lock_key = _keys(game_id)
    token = secrets.token_urlsafe(24)
    client = get_redis_client()
    try:
        acquired = client.set(lock_key, token, ex=LOCK_TTL_SECONDS, nx=True)
    except RedisError:
        logger.warning("Could not start Orbit prefetch for game %s", game_id, exc_info=True)
        return
    if not acquired:
        return

    heartbeat = _LockHeartbeat(game_id, token)
    heartbeat.start()
    try:
        for round_number in range(2, POOL_LIMIT + 2):
            if heartbeat.lost.is_set():
                return
            try:
                image_bytes, metadata = nasa_service.get_random_satellite_image()
            except NasaImageFetchError:
                logger.warning(
                    "Could not prefetch Orbit round %s for game %s",
                    round_number,
                    game_id,
                    exc_info=True,
                )
                return

            image_ref = orbit_image_store.save(image_bytes)
            payload = PreparedOrbitRound(
                round_number=round_number,
                metadata=metadata,
                image_ref=image_ref,
            )
            if heartbeat.lost.is_set():
                orbit_image_store.delete(image_ref)
                return
            try:
                result = publish_round(game_id, payload, token)
            except RedisError:
                logger.warning("Could not publish Orbit round for game %s", game_id, exc_info=True)
                return
            if result != 1:
                orbit_image_store.delete(image_ref)
                if result in {-1, -3, -4}:
                    return
    except OSError:
        logger.exception("Could not store a prefetched Orbit image for game %s", game_id)
    finally:
        heartbeat.stop()
        try:
            client.eval(_RELEASE_LOCK_SCRIPT, 1, lock_key, token)
        except RedisError:
            logger.warning("Could not release Orbit prefetch lock for game %s", game_id, exc_info=True)
