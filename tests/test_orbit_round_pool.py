import json
import threading

from app.services import orbit_round_pool


class FakeRedis:
    def __init__(self, take_result):
        self.take_result = take_result
        self.calls = []

    def eval(self, script, number_of_keys, *args):
        self.calls.append((script, number_of_keys, args))
        if script == orbit_round_pool._TAKE_ROUND_SCRIPT:
            return self.take_result
        return 1


def test_missing_image_reference_is_invalidated(monkeypatch):
    serialized = json.dumps(
        {
            "round_number": 2,
            "metadata": {
                "latitude": 51.5,
                "longitude": -0.1,
                "layer": "layer",
                "date": "2026-01-01",
                "bbox": "0,0,1,1",
            },
            "image_ref": "a" * 32,
        }
    )
    redis = FakeRedis(serialized)
    monkeypatch.setattr(orbit_round_pool, "get_redis_client", lambda: redis)
    monkeypatch.setattr(orbit_round_pool.orbit_image_store, "load", lambda _: None)

    result = orbit_round_pool.try_take_round("game", 2)

    assert result is None
    assert len(redis.calls) == 2
    assert redis.calls[1][0] == orbit_round_pool._INVALIDATE_ROUND_SCRIPT


def test_pool_publish_atomically_caps_and_trims_slots(monkeypatch):
    redis = FakeRedis(None)
    monkeypatch.setattr(orbit_round_pool, "get_redis_client", lambda: redis)
    payload = orbit_round_pool.PreparedOrbitRound(
        round_number=2,
        metadata={"latitude": 51.5},
        image_ref="a" * 32,
    )

    result = orbit_round_pool.publish_round("game", payload)

    script, _, args = redis.calls[0]
    assert result == 1
    assert "SCARD" in script
    assert "LTRIM" in script
    assert args[-3:-1] == (orbit_round_pool.POOL_LIMIT, orbit_round_pool.POOL_TTL_SECONDS)
    assert args[-1] == ""


def test_prefetch_generates_four_rounds_in_order(monkeypatch):
    class PrefetchRedis(FakeRedis):
        def __init__(self):
            super().__init__(None)
            self.lock_options = None

        def set(self, key, value, ex, nx):
            self.lock_options = (ex, nx)
            return True

    class FakeHeartbeat:
        def __init__(self, _game_id, _token):
            self.lost = threading.Event()

        def start(self):
            return None

        def stop(self):
            return None

    redis = PrefetchRedis()
    generated = []
    monkeypatch.setattr(orbit_round_pool, "get_redis_client", lambda: redis)
    monkeypatch.setattr(orbit_round_pool, "_LockHeartbeat", FakeHeartbeat)
    monkeypatch.setattr(
        orbit_round_pool.nasa_service,
        "get_random_satellite_image",
        lambda: (
            generated.append(len(generated) + 1) or b"jpeg",
            {
                "latitude": 51.5,
                "longitude": -0.1,
                "layer": "layer",
                "date": "2026-01-01",
                "bbox": "0,0,1,1",
            },
        ),
    )
    monkeypatch.setattr(orbit_round_pool.orbit_image_store, "save", lambda _: "a" * 32)

    orbit_round_pool.prefetch_game_rounds("game")

    publish_calls = [
        call for call in redis.calls
        if call[0] == orbit_round_pool._PUBLISH_ROUND_SCRIPT
    ]
    assert generated == [1, 2, 3, 4]
    assert [call[2][6] for call in publish_calls] == [2, 3, 4, 5]
    assert redis.lock_options == (orbit_round_pool.LOCK_TTL_SECONDS, True)
