"""usage 的合并规则（V3：执行与评测共用一条成本通道）。

**为什么需要合并**：V3 之前执行与评测是两次任务、两次尝试，Runner 的 token 记在
``run_attempts.usage_json``、Judge 的 token 记在 ``evaluation_job_attempts.usage_json``，
报告可以分别统计"Agent 花了多少""评审花了多少"。

一题一任务之后只剩一次尝试，后端也只剩这一条成本通道。若 Worker 只上报 Runner 的
usage，Judge 的开销就凭空消失了——那会让成本预算看起来比实际便宜。所以这里把两笔
usage 加起来一起交回。

**累加规则**（与 ``app/evaluator/judge.py`` 的 ``_accumulate`` 保持一致）：
* 数值字段相加（token 数、成本金额都符合"可以相加"的语义）；
* ``currency`` / ``elapsedMs`` 这类**标签**不参与求和，保留先出现的那个；
* 非数值字段缺失时补齐，已存在时不覆盖——两个来源同名不同值说明口径不同，
  猜一个比留第一个更危险。

**不同币种不相加**：这是全项目的硬约定（报告侧也是按币种分列的）。
两笔 usage 的 ``currency`` 不一致时，保留原本那笔的金额与币种，不把另一个币种的
数字加进来；调用方通过返回值判断是否发生了这种情况并记日志。
"""

from __future__ import annotations

from typing import Any

#: 不参与求和的字段：它们是标签或时长，相加没有意义。
_NON_ADDITIVE = ("currency", "elapsedMs")


def merge_usage(base: dict[str, Any] | None, extra: dict[str, Any] | None) -> dict[str, Any]:
    """把 ``extra`` 累加进 ``base`` 的副本并返回（不修改入参）。"""
    merged: dict[str, Any] = dict(base or {})
    accumulate_into(merged, extra)
    return merged


def merge_many(*usages: dict[str, Any] | None) -> dict[str, Any]:
    """按顺序累加多笔 usage。"""
    merged: dict[str, Any] = {}
    for usage in usages:
        accumulate_into(merged, usage)
    return merged


def accumulate_into(total: dict[str, Any], addition: dict[str, Any] | None) -> None:
    """把 ``addition`` 就地累加进 ``total``（调用方持有这个 dict）。"""
    if not addition:
        return
    for key, value in addition.items():
        if key in _NON_ADDITIVE:
            total.setdefault(key, value)
            continue
        if key == "costAmount" and _currency_conflicts(total, addition):
            # 币种不同不能相加：保留已有那笔，另一个币种的金额由调用方决定怎么处理
            total.setdefault(key, value)
            continue
        if isinstance(value, bool):
            # bool 是 int 的子类，但没有"相加"的含义
            total.setdefault(key, value)
            continue
        if isinstance(value, (int, float)):
            existing = total.get(key)
            if isinstance(existing, (int, float)) and not isinstance(existing, bool):
                total[key] = round(float(existing) + float(value), 8)
            else:
                total[key] = value
            continue
        total.setdefault(key, value)


def _currency_conflicts(total: dict[str, Any], addition: dict[str, Any]) -> bool:
    left = total.get("currency")
    right = addition.get("currency")
    return bool(left and right and str(left).upper() != str(right).upper())
