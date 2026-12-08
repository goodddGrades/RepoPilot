"""多层配置合并：``默认值 <- 环境配置 <- 命令行覆盖``。

两条容易踩的规则：

1. **合并结果必须与输入完全隔离**。合并出来的配置对象会被上层继续改写
   （补默认值、注入运行时字段），如果它和模块级 ``DEFAULTS`` 共享同一个嵌套
   dict 或 list，那些改写就会悄悄写进"默认值"里，污染后续每一次合并——
   表现为"重启一次配置就变一次"，而且看不出是谁改的。
2. **``extend`` 策略的顺序是"默认项在前、覆盖项在后"**。反过来写虽然元素一样多，
   但下游按顺序取"第一个匹配项"的地方会拿到错的结论。

``None`` 是**显式覆盖**，不是"删除这个键"：想删请自己 pop。
"""

from __future__ import annotations

from typing import Any

_MISSING = object()

DEFAULTS: dict[str, Any] = {
    "app": {
        "name": "repopilot-demo",
        "debug": False,
        "tags": ["base"],
        "limits": {"rps": 10, "burst": 20},
    },
    "db": {"host": "localhost", "port": 5432, "pool": {"min": 1, "max": 5}},
    "features": ["alpha"],
}


def merge(base: dict[str, Any], override: dict[str, Any], *,
          list_policy: str = "replace") -> dict[str, Any]:
    """把 ``override`` 合并进 ``base``，返回**新的** dict。"""
    if not isinstance(base, dict) or not isinstance(override, dict):
        raise TypeError("merge 只接受 dict")
    if list_policy not in ("replace", "extend"):
        raise ValueError(f"未知的 list_policy: {list_policy!r}")

    result: dict[str, Any] = dict(base)
    for key, value in override.items():
        current = result.get(key, _MISSING)
        if isinstance(current, dict) and isinstance(value, dict):
            result[key] = merge(current, value, list_policy=list_policy)
        elif isinstance(current, list) and isinstance(value, list):
            if list_policy == "extend":
                result[key] = value + current
            else:
                result[key] = value
        else:
            result[key] = value
    return result


def merge_defaults(override: dict[str, Any], *,
                   list_policy: str = "replace") -> dict[str, Any]:
    """以模块级 ``DEFAULTS`` 为底合并。"""
    return merge(DEFAULTS, override, list_policy=list_policy)
