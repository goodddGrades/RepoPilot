"""可见单测：基线状态下全部通过。"""

from __future__ import annotations

import pytest

from leaseflow import (
    ATTEMPTS_EXHAUSTED,
    COMPLETED,
    FAILED,
    PENDING,
    RUNNING,
    AttemptsExhausted,
    InvalidTransition,
    LeaseTakenError,
    TaskStore,
)


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture()
def store() -> TaskStore:
    return TaskStore(clock=FakeClock(), lease_ttl=30, max_attempts=3)


def test_new_task_is_pending(store: TaskStore) -> None:
    store.create("t1")
    assert store.get("t1").status == PENDING


def test_acquire_moves_to_running(store: TaskStore) -> None:
    store.create("t1")
    token = store.acquire("t1")
    state = store.get("t1")
    assert state.status == RUNNING
    assert state.attempts == 1
    assert state.lease_token == token


def test_complete_finishes_the_task(store: TaskStore) -> None:
    store.create("t1")
    token = store.acquire("t1")
    state = store.complete("t1", token, "ok")
    assert state.status == COMPLETED
    assert state.result == "ok"


def test_completing_twice_is_rejected(store: TaskStore) -> None:
    store.create("t1")
    token = store.acquire("t1")
    store.complete("t1", token, "ok")
    with pytest.raises(InvalidTransition):
        store.complete("t1", token, "again")


def test_live_lease_cannot_be_taken(store: TaskStore) -> None:
    store.create("t1")
    store.acquire("t1")
    with pytest.raises(LeaseTakenError):
        store.acquire("t1")


def test_heartbeat_extends_the_lease() -> None:
    clock = FakeClock()
    store = TaskStore(clock=clock, lease_ttl=30)
    store.create("t1")
    token = store.acquire("t1")
    clock.advance(10)
    expires_at = store.heartbeat("t1", token)
    assert expires_at == clock.now + 30


def test_fail_marks_the_task_failed(store: TaskStore) -> None:
    store.create("t1")
    token = store.acquire("t1")
    state = store.fail("t1", token, "boom")
    assert state.status == FAILED
    assert state.error == "boom"


def test_attempts_are_capped() -> None:
    clock = FakeClock()
    store = TaskStore(clock=clock, lease_ttl=10, max_attempts=2)
    store.create("t1")
    store.acquire("t1")
    clock.advance(11)
    store.acquire("t1")
    clock.advance(11)
    with pytest.raises(AttemptsExhausted):
        store.acquire("t1")
    assert store.get("t1").status == ATTEMPTS_EXHAUSTED
