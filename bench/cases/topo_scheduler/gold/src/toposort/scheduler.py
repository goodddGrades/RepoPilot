"""任务 DAG 的分批调度。

``schedule`` 返回的是**批次**，不是扁平顺序：同一批里的任务互不依赖，可以并行跑；
批与批之间严格有序。调用方（任务执行器）按批并发、按批等待。

环依赖必须带上环路径一起报出来。只说"有环"等于让运维自己去图里找环——
图一大就找不动了，而报错的地方正是唯一知道环在哪的地方。
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field


class UnknownTask(ValueError):
    """依赖了一个不存在的任务。"""


class CycleError(ValueError):
    """任务之间存在环。``path`` 是环上的节点序列，首尾同一个节点。"""

    def __init__(self, message: str, path: tuple[str, ...] = ()) -> None:
        super().__init__(message)
        self.path = path

    def __str__(self) -> str:
        base = super().__str__()
        return f"{base}（环: {' -> '.join(self.path)}）" if self.path else base


@dataclass(frozen=True)
class Task:
    name: str
    deps: tuple[str, ...] = field(default=())


def schedule(tasks: list[Task]) -> list[list[str]]:
    """把任务分批；有环抛 :class:`CycleError`，依赖不存在抛 :class:`UnknownTask`。"""
    names = [task.name for task in tasks]
    if len(set(names)) != len(names):
        raise ValueError("任务名必须唯一")

    known = set(names)
    deps: dict[str, tuple[str, ...]] = {}
    for task in tasks:
        unique = tuple(dict.fromkeys(task.deps))
        for dep in unique:
            if dep not in known:
                raise UnknownTask(f"{task.name} 依赖了不存在的任务 {dep!r}")
        deps[task.name] = unique

    in_degree = {name: len(deps[name]) for name in names}
    dependents: dict[str, list[str]] = defaultdict(list)
    for name in names:
        for dep in deps[name]:
            dependents[dep].append(name)

    ready = sorted(name for name in names if in_degree[name] == 0)
    batches: list[list[str]] = []
    done = 0
    while ready:
        # 这一批 = 当前所有"依赖都已满足"的任务，整批一起放行。
        # 一次只放一个不是"更保守"，是把可并行的图硬串成一条链：
        # 100 个互不依赖的任务会变成 100 轮等待。
        batch = sorted(ready)
        batches.append(batch)
        done += len(batch)
        next_ready: list[str] = []
        for name in batch:
            for child in dependents[name]:
                in_degree[child] -= 1
                if in_degree[child] == 0:
                    next_ready.append(child)
        ready = sorted(next_ready)

    if done != len(names):
        remaining = {name for name in names if in_degree[name] > 0}
        path = _find_cycle(remaining, deps)
        raise CycleError(
            f"任务之间存在环依赖，涉及 {len(remaining)} 个任务: "
            f"{', '.join(sorted(remaining))}", path)
    return batches


def _find_cycle(nodes: set[str], deps: dict[str, tuple[str, ...]]) -> tuple[str, ...]:
    """在 ``nodes`` 里找一个环，返回 ``(a, b, c, a)`` 形式的路径。

    只报"有环"而不报环在哪，等于把最费时的定位工作丢给读日志的人。
    """
    white, grey, black = 0, 1, 2
    color = {node: white for node in nodes}
    stack: list[str] = []

    def visit(node: str) -> tuple[str, ...]:
        color[node] = grey
        stack.append(node)
        for dep in deps.get(node, ()):
            if dep not in color:
                continue
            if color[dep] == grey:
                return tuple(stack[stack.index(dep):] + [dep])
            if color[dep] == white:
                found = visit(dep)
                if found:
                    return found
        stack.pop()
        color[node] = black
        return ()

    for node in sorted(nodes):
        if color[node] == white:
            found = visit(node)
            if found:
                return found
    return ()
