from app.services import geo_cache_service


class FakeRedis:
    def __init__(self):
        self.values = {}
        self.expirations = {}

    def get(self, key):
        return self.values.get(key)

    def set(self, key, value, ex):
        self.values[key] = value
        self.expirations[key] = ex


def test_provider_cache_reuses_values_within_a_grid_cell(monkeypatch):
    redis = FakeRedis()
    monkeypatch.setattr(geo_cache_service, "get_redis_client", lambda: redis)
    calls = []

    first = geo_cache_service.get_cached_provider_value(
        "elevation",
        48.8561,
        2.3521,
        int,
        lambda: calls.append("fetch") or 42,
    )
    second = geo_cache_service.get_cached_provider_value(
        "elevation",
        48.8562,
        2.3522,
        int,
        lambda: calls.append("fetch") or 84,
    )

    assert first == 42
    assert second == 42
    assert calls == ["fetch"]
    assert next(iter(redis.expirations.values())) == geo_cache_service.CACHE_TTL_SECONDS


def test_provider_cache_keys_are_versioned_and_provider_specific(monkeypatch):
    redis = FakeRedis()
    monkeypatch.setattr(geo_cache_service, "get_redis_client", lambda: redis)

    elevation = geo_cache_service.get_cached_provider_value(
        "elevation", 10, 20, int, lambda: 12
    )
    surface = geo_cache_service.get_cached_provider_value(
        "surface", 10, 20, str, lambda: "Grassland"
    )

    assert elevation == 12
    assert surface == "Grassland"
    assert all(f":v{geo_cache_service.CACHE_KEY_VERSION}:geo:" in key for key in redis.values)
    assert len(redis.values) == 2
