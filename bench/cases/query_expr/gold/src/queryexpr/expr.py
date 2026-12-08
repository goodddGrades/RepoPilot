"""Q 表达式：把"筛选条件"表达成一棵可组合的树。

设计要点：这是一个**内存里**的过滤器，但语义刻意对齐 SQL 的三值逻辑——

* 字段缺失、字段值为 ``None``、或类型不可比较 → 该项条件的结果是 **UNKNOWN**，
  既不是 True 也不是 False；
* ``NOT UNKNOWN`` 还是 UNKNOWN（不是 True）。这一条是关键：
  "这条记录没有 tag 字段"和"这条记录的 tag 等于 x"都是"不知道"，
  取反之后依然是"不知道"；
* ``UNKNOWN AND FALSE = FALSE``、``UNKNOWN OR TRUE = TRUE``，其余遇 UNKNOWN 得 UNKNOWN；
* 只有整棵树算出 **True** 才算命中。

把 UNKNOWN 当 False 处理看着"差不多"，实际会把一批本该被排除的记录放进结果集：
``~Q(tag="spam")`` 会把"没有 tag 的记录"全部当成"不是 spam"。
"""

from __future__ import annotations

import operator
from dataclasses import dataclass
from typing import Any, Callable, Iterable

#: 三值里的"未知"。用 None 表达，方便和"字段就是 None"统一。
Unknown = type(None)


@dataclass(frozen=True)
class Leaf:
    field: str
    op: str
    expected: Any

    def _eval(self, record: dict[str, Any]) -> bool | None:
        if self.field not in record:
            return None
        value = record[self.field]
        if value is None:
            return None
        handler = _OPERATORS.get(self.op)
        if handler is None:
            raise ValueError(f"未知运算符: {self.op}")
        try:
            return bool(handler(value, self.expected))
        except TypeError:
            # 类型不可比（例如 int in int）本身也是"不知道"，不该让整次查询抛异常
            return None


@dataclass(frozen=True)
class And:
    left: Any
    right: Any

    def _eval(self, record: dict[str, Any]) -> bool | None:
        # 先算左边：FALSE 已经能定局，不必再算右边（右边可能很贵）。
        left = self.left._eval(record)
        if left is False:
            return False
        right = self.right._eval(record)
        if right is False:
            return False
        # 到这里两边都不是 False；只要有一边是 UNKNOWN，整体就还是 UNKNOWN。
        return None if left is None or right is None else True


@dataclass(frozen=True)
class Or:
    left: Any
    right: Any

    def _eval(self, record: dict[str, Any]) -> bool | None:
        left = self.left._eval(record)
        if left is True:
            return True
        right = self.right._eval(record)
        if right is True:
            return True
        return None if left is None or right is None else False


@dataclass(frozen=True)
class Not:
    child: Any

    def _eval(self, record: dict[str, Any]) -> bool | None:
        value = self.child._eval(record)
        return None if value is None else not value


_OPERATORS: dict[str, Callable[[Any, Any], Any]] = {
    "exact": operator.eq,
    "gt": operator.gt,
    "gte": operator.ge,
    "lt": operator.lt,
    "lte": operator.le,
    "in": lambda value, expected: value in expected,
    "contains": lambda value, expected: expected in value,
    "startswith": lambda value, expected: value.startswith(str(expected)),
    "endswith": lambda value, expected: value.endswith(str(expected)),
}


class Q:
    """构造函数：``Q(tag="x")``、``Q(qty__gt=5)``、``Q(status__in=("a", "b"))``。"""

    __slots__ = ("node",)

    def __init__(self, **conditions: Any) -> None:
        node: Any = None
        for key in conditions:
            leaf = _build_leaf(key, conditions[key])
            node = leaf if node is None else And(node, leaf)
        self.node = node

    # ---- 组合 ----------------------------------------------------------
    def __and__(self, other: "Q") -> "Q":
        return _combine(And, self, other)

    def __or__(self, other: "Q") -> "Q":
        return _combine(Or, self, other)

    def __invert__(self) -> "Q":
        combined = Q()
        combined.node = Not(self.node)
        return combined

    # ---- 匹配 ----------------------------------------------------------
    def evaluate(self, record: dict[str, Any]) -> bool | None:
        if self.node is None:
            # 空条件：不过滤任何记录。
            return True
        return self.node._eval(record)

    def matches(self, record: dict[str, Any]) -> bool:
        return self.evaluate(record) is True

    def filter(self, records: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
        return [record for record in records if self.matches(record)]

    def __repr__(self) -> str:
        return f"Q({_render(self.node)})"


def _build_leaf(key: str, expected: Any) -> Leaf:
    if "__" in key:
        field, _, op = key.rpartition("__")
        if op not in _OPERATORS:
            raise ValueError(f"未知运算符 {op!r}（来自 {key!r}）")
        return Leaf(field, op, expected)
    return Leaf(key, "exact", expected)


def _combine(kind: type, left: "Q", right: "Q") -> "Q":
    if not isinstance(right, Q):
        raise TypeError(f"只能与 Q 组合，收到 {type(right).__name__}")
    combined = Q()
    combined.node = kind(left.node, right.node)
    return combined


def _render(node: Any) -> str:
    if isinstance(node, Leaf):
        return f"{node.field}__{node.op}={node.expected!r}"
    if isinstance(node, Not):
        return f"~({_render(node.child)})"
    if isinstance(node, And):
        return f"({_render(node.left)} & {_render(node.right)})"
    return f"({_render(node.left)} | {_render(node.right)})"
