"""可见单测：基线状态下全部通过。"""

from __future__ import annotations

import pytest

from ttlcache import TTLCache


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture()
def clock() -> FakeClock:
    return FakeClock()


def test_set_and_get(clock: FakeClock) -> None:
    cache = TTLCache(maxsize=2, ttl=30, clock=clock)
    cache.set("a", 1)
    assert cache.get("a") == 1
    assert cache.stats.hits == 1


def test_missing_key_returns_default_and_counts_a_miss(clock: FakeClock) -> None:
    cache = TTLCache(maxsize=2, ttl=30, clock=clock)
    assert cache.get("nope", "fallback") == "fallback"
    assert cache.stats.misses == 1


def test_len_counts_inserted_entries(clock: FakeClock) -> None:
    cache = TTLCache(maxsize=3, ttl=30, clock=clock)
    cache.set("a", 1)
    cache.set("b", 2)
    assert len(cache) == 2


def test_eviction_drops_the_least_recently_used_entry(clock: FakeClock) -> None:
    cache = TTLCache(maxsize=2, ttl=30, clock=clock)
    cache.set("a", 1)
    cache.set("b", 2)
    cache.set("c", 3)
    assert cache.get("a", "gone") == "gone"
    assert cache.get("b") == 2
    assert cache.get("c") == 3


def test_expired_key_is_a_miss_and_disappears(clock: FakeClock) -> None:
    cache = TTLCache(maxsize=2, ttl=10, clock=clock)
    cache.set("a", 1)
    clock.advance(11)
    assert cache.get("a", "gone") == "gone"
    assert cache.stats.misses >= 1


def test_delete_removes_the_entry(clock: FakeClock) -> None:
    cache = TTLCache(maxsize=2, ttl=30, clock=clock)
    cache.set("a", 1)
    assert cache.delete("a") is True
    assert cache.delete("a") is False
    assert cache.get("a", "gone") == "gone"


def test_invalid_arguments_are_rejected() -> None:
    with pytest.raises(ValueError):
        TTLCache(maxsize=0, ttl=10)
    with pytest.raises(ValueError):
        TTLCache(maxsize=1, ttl=0)
