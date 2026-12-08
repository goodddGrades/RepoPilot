"""隐藏验收用例：过期项不该占位，更新应该刷新新近度。"""

from __future__ import annotations

from ttlcache import TTLCache


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _cache(maxsize: int = 3, ttl: float = 10) -> tuple[TTLCache, FakeClock]:
    clock = FakeClock()
    return TTLCache(maxsize=maxsize, ttl=ttl, clock=clock), clock


def test_len_does_not_count_expired_entries() -> None:
    cache, clock = _cache(maxsize=5, ttl=10)
    cache.set("a", 1)
    cache.set("b", 2)
    clock.advance(11)
    assert len(cache) == 0


def test_len_drops_only_the_expired_entries() -> None:
    cache, clock = _cache(maxsize=5, ttl=10)
    cache.set("old", 1)
    clock.advance(6)
    cache.set("fresh", 2)
    clock.advance(6)
    assert len(cache) == 1


def test_keys_do_not_leak_expired_entries() -> None:
    cache, clock = _cache(maxsize=5, ttl=10)
    cache.set("a", 1)
    clock.advance(11)
    assert cache.keys() == []


def test_items_do_not_leak_expired_values() -> None:
    cache, clock = _cache(maxsize=5, ttl=10)
    cache.set("a", 1)
    cache.set("b", 2)
    clock.advance(6)
    cache.set("c", 3)
    clock.advance(6)
    assert dict(cache.items()) == {"c": 3}
    assert cache.values() == [3]


def test_updating_a_key_refreshes_its_recency() -> None:
    cache, _ = _cache(maxsize=2, ttl=60)
    cache.set("a", 1)
    cache.set("b", 2)
    cache.set("a", 99)
    cache.set("c", 3)
    assert cache.get("a", "evicted") == 99
    assert cache.get("b", "evicted") == "evicted"


def test_reading_a_key_refreshes_its_recency() -> None:
    cache, _ = _cache(maxsize=2, ttl=60)
    cache.set("a", 1)
    cache.set("b", 2)
    assert cache.get("a") == 1
    cache.set("c", 3)
    assert cache.get("b", "evicted") == "evicted"
    assert cache.get("a") == 1


def test_expired_entry_does_not_consume_capacity() -> None:
    cache, clock = _cache(maxsize=2, ttl=10)
    cache.set("stale", 1)
    clock.advance(11)
    cache.set("fresh1", 1)
    cache.set("fresh2", 2)
    assert cache.get("fresh1", "evicted") == 1
    assert cache.get("fresh2", "evicted") == 2
