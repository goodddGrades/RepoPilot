"""隐藏验收用例：合并结果必须与 DEFAULTS 完全隔离；extend 顺序默认值在前。"""

from __future__ import annotations

import copy

import pytest

from cfgmerge import DEFAULTS, merge, merge_defaults


@pytest.fixture(autouse=True)
def _isolate_defaults():
    """每个用例前备份、后恢复 DEFAULTS。

    这不是"帮被测代码擦屁股"：断言写在用例内部，污染该被看见；
    恢复是为了不让一次污染沿着用例顺序扩散，把后面所有断言一起带偏。
    """
    snapshot = copy.deepcopy(DEFAULTS)
    yield
    DEFAULTS.clear()
    DEFAULTS.update(snapshot)


def test_mutating_a_nested_dict_of_the_result_does_not_touch_defaults() -> None:
    config = merge_defaults({"db": {"host": "remote"}})
    config["db"]["pool"]["max"] = 99
    assert DEFAULTS["db"]["pool"]["max"] == 5, "改配置对象不该改到默认值"
    assert merge_defaults({})["db"]["pool"]["max"] == 5


def test_mutating_a_list_of_the_result_does_not_touch_defaults() -> None:
    config = merge_defaults({})
    config["app"]["tags"].append("leaked")
    assert DEFAULTS["app"]["tags"] == ["base"], "list 也要深拷贝"
    assert merge_defaults({})["app"]["tags"] == ["base"]


def test_two_consecutive_merges_are_independent() -> None:
    first = merge_defaults({"app": {"debug": True}})
    first["app"]["limits"]["rps"] = 999
    first["features"].append("beta")

    second = merge_defaults({})
    assert second["app"]["debug"] is False
    assert second["app"]["limits"]["rps"] == 10
    assert second["features"] == ["alpha"]


def test_three_level_nesting_is_isolated_too() -> None:
    config = merge({"a": {"b": {"c": {"d": 1}}}}, {"a": {"b": {"c": {"e": 2}}}})
    config["a"]["b"]["c"]["d"] = 99
    assert merge({"a": {"b": {"c": {"d": 1}}}}, {})["a"]["b"]["c"]["d"] == 1


def test_extend_puts_base_items_first() -> None:
    merged = merge({"tags": ["a", "b"]}, {"tags": ["c"]}, list_policy="extend")
    assert merged["tags"] == ["a", "b", "c"], "默认项在前、覆盖项在后"


def test_extend_order_for_defaults() -> None:
    merged = merge_defaults({"features": ["beta"]}, list_policy="extend")
    assert merged["features"] == ["alpha", "beta"]


def test_extend_does_not_alias_the_base_list() -> None:
    base = {"tags": ["a"]}
    merged = merge(base, {"tags": ["b"]}, list_policy="extend")
    merged["tags"].append("c")
    assert base["tags"] == ["a"]
