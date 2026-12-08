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
        name = ready.pop(0)
        batches.append([name])
        done += 1
        for child in dependents[name]:
            in_degree[child] -= 1
            if in_degree[child] == 0:
                ready.append(child)
                ready.sort()

    if done != len(names):
        remaining = tuple(name for name in names if in_degree[name] > 0)
        raise CycleError(f"任务之间存在环依赖，涉及 {len(remaining)} 个任务: "
                         f"{', '.join(sorted(remaining))}")
    return batches
