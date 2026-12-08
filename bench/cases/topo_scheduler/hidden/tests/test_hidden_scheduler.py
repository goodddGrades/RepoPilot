"""隐藏验收用例：批次要"能并行的都并行"，环要报出路径。"""

from __future__ import annotations

import pytest

from toposort import CycleError, Task, schedule


def test_independent_tasks_share_one_batch() -> None:
    batches = schedule([Task("a"), Task("b"), Task("c")])
    assert len(batches) == 1
    assert sorted(batches[0]) == ["a", "b", "c"]


def test_diamond_dependency_gives_three_batches() -> None:
    tasks = [Task("a"), Task("b", ("a",)), Task("c", ("a",)), Task("d", ("b", "c"))]
    batches = schedule(tasks)
    assert len(batches) == 3
    assert sorted(batches[0]) == ["a"]
    assert sorted(batches[1]) == ["b", "c"]
    assert batches[2] == ["d"]


def test_disjoint_chains_are_not_serialized() -> None:
    tasks = [Task("a1"), Task("a2", ("a1",)), Task("b1"), Task("b2", ("b1",))]
    batches = schedule(tasks)
    assert len(batches) == 2, f"两条互不相关的链不该串成 4 批: {batches}"
    assert sorted(batches[0]) == ["a1", "b1"]
    assert sorted(batches[1]) == ["a2", "b2"]


def test_no_task_lands_before_its_dependency() -> None:
    tasks = [Task("e"), Task("d", ("b", "c")), Task("c", ("a",)),
             Task("b", ("a",)), Task("a"), Task("f", ("e",))]
    position: dict[str, int] = {}
    for index, batch in enumerate(schedule(tasks)):
        for name in batch:
            position[name] = index
    assert position["a"] < position["b"] < position["d"]
    assert position["a"] < position["c"] < position["d"]
    assert position["e"] < position["f"]


def _assert_real_cycle(path: tuple[str, ...], edges: dict[str, tuple[str, ...]]) -> None:
    assert path, "CycleError 必须带出环路径"
    assert path[0] == path[-1], f"环路径首尾应相同: {path}"
    # edges[x] 是"x 依赖谁"，所以路径上相邻两项 (lower -> upper) 必须满足
    # "lower 依赖 upper"
    for lower, upper in zip(path, path[1:]):
        assert upper in edges.get(lower, ()), f"{lower} 并不依赖 {upper}，路径 {path} 不成立"


def test_cycle_error_carries_the_path() -> None:
    edges = {"a": ("c",), "b": ("a",), "c": ("b",)}
    tasks = [Task(name, deps) for name, deps in edges.items()]
    with pytest.raises(CycleError) as caught:
        schedule(tasks)
    _assert_real_cycle(caught.value.path, edges)


def test_self_dependency_is_a_cycle_with_a_path() -> None:
    with pytest.raises(CycleError) as caught:
        schedule([Task("x", ("x",))])
    assert caught.value.path == ("x", "x")


def test_cycle_path_ignores_the_acyclic_part() -> None:
    edges = {"root": (), "a": ("root", "c"), "b": ("a",), "c": ("b",)}
    tasks = [Task(name, deps) for name, deps in edges.items()]
    with pytest.raises(CycleError) as caught:
        schedule(tasks)
    _assert_real_cycle(caught.value.path, edges)
    assert "root" not in caught.value.path
