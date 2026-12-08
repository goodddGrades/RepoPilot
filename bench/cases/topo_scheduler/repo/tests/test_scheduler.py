"""可见单测：基线状态下全部通过。"""

from __future__ import annotations

import pytest

from toposort import CycleError, Task, UnknownTask, schedule


def test_empty_graph() -> None:
    assert schedule([]) == []


def test_linear_chain() -> None:
    batches = schedule([Task("a"), Task("b", ("a",)), Task("c", ("b",))])
    assert batches == [["a"], ["b"], ["c"]]


def test_unknown_dependency_is_rejected() -> None:
    with pytest.raises(UnknownTask):
        schedule([Task("a", ("missing",))])


def test_cycle_is_rejected() -> None:
    with pytest.raises(CycleError):
        schedule([Task("a", ("c",)), Task("b", ("a",)), Task("c", ("b",))])


def test_flat_order_respects_dependencies() -> None:
    tasks = [Task("deploy", ("test",)), Task("test", ("build",)), Task("build")]
    flat = [name for batch in schedule(tasks) for name in batch]
    assert flat.index("build") < flat.index("test") < flat.index("deploy")


def test_duplicate_names_are_rejected() -> None:
    with pytest.raises(ValueError):
        schedule([Task("a"), Task("a")])
