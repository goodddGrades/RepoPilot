"""隐藏验收用例：被接手的旧执行者不能再写结果；读到的状态是副本。"""

from __future__ import annotations

import pytest

from leaseflow import (
    COMPLETED,
    PENDING,
    RUNNING,
    StaleLeaseError,
    TaskStore,
)


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _takeover() -> tuple[TaskStore, FakeClock, str, str]:
    """造出"旧执行者的租约过期、任务已被别人接手"的现场。"""
    clock = FakeClock()
    store = TaskStore(clock=clock, lease_ttl=30, max_attempts=5)
    store.create("t1")
    old_token = store.acquire("t1")
    clock.advance(31)
    new_token = store.acquire("t1")
    assert old_token != new_token
    return store, clock, old_token, new_token


def test_stale_token_cannot_complete() -> None:
    store, _, old_token, _ = _takeover()
    with pytest.raises(StaleLeaseError):
        store.complete("t1", old_token, "stale result")
    state = store.get("t1")
    assert state.status == RUNNING, "旧执行者不该把任务写成终态"
    assert state.result is None, "旧执行者的结果一个字都不该落库"


def test_current_token_still_completes_after_a_rejected_write() -> None:
    store, _, old_token, new_token = _takeover()
    with pytest.raises(StaleLeaseError):
        store.complete("t1", old_token, "stale result")
    state = store.complete("t1", new_token, "fresh result")
    assert state.status == COMPLETED
    assert state.result == "fresh result"


def test_stale_token_cannot_fail_the_task() -> None:
    store, _, old_token, _ = _takeover()
    with pytest.raises(StaleLeaseError):
        store.fail("t1", old_token, "stale failure")
    assert store.get("t1").status == RUNNING


def test_unknown_token_is_rejected() -> None:
    store = TaskStore(clock=FakeClock(), lease_ttl=30)
    store.create("t1")
    store.acquire("t1")
    with pytest.raises(StaleLeaseError):
        store.complete("t1", "made-up-token", "x")


def test_takeover_issues_a_new_token() -> None:
    store, _, old_token, new_token = _takeover()
    assert old_token and new_token and old_token != new_token, \
        "接手必须换令牌，否则 fencing 不起作用"


def test_get_returns_a_copy_not_the_live_state() -> None:
    store = TaskStore(clock=FakeClock(), lease_ttl=30)
    store.create("t1")
    snapshot = store.get("t1")
    snapshot.status = COMPLETED
    snapshot.result = "forged"
    live = store.get("t1")
    assert live.status == PENDING, "调用方改快照不能改到状态机内部"
    assert live.result is None


def test_create_returns_a_copy_too() -> None:
    store = TaskStore(clock=FakeClock(), lease_ttl=30)
    created = store.create("t1")
    created.status = COMPLETED
    assert store.get("t1").status == PENDING
