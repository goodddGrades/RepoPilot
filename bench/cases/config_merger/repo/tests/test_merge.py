"""可见单测：基线状态下全部通过。"""

from __future__ import annotations

import pytest

from cfgmerge import DEFAULTS, merge, merge_defaults


def test_flat_override() -> None:
    merged = merge({"a": 1, "b": 2}, {"b": 3})
    assert merged == {"a": 1, "b": 3}


def test_nested_dicts_are_merged_not_replaced() -> None:
    merged = merge({"db": {"host": "h", "port": 1}}, {"db": {"port": 2}})
    assert merged == {"db": {"host": "h", "port": 2}}


def test_inputs_are_not_modified_by_the_merge_itself() -> None:
    base = {"db": {"host": "h", "port": 1}}
    override = {"db": {"port": 2}}
    merge(base, override)
    assert base == {"db": {"host": "h", "port": 1}}
    assert override == {"db": {"port": 2}}


def test_lists_are_replaced_by_default() -> None:
    merged = merge({"tags": ["a", "b"]}, {"tags": ["c"]})
    assert merged["tags"] == ["c"]


def test_lists_can_be_extended() -> None:
    merged = merge({"tags": ["a"]}, {"tags": ["b"]}, list_policy="extend")
    assert sorted(merged["tags"]) == ["a", "b"]


def test_none_is_an_explicit_override() -> None:
    merged = merge({"timeout": 30}, {"timeout": None})
    assert merged["timeout"] is None


def test_merge_defaults_uses_the_module_defaults() -> None:
    merged = merge_defaults({"app": {"debug": True}})
    assert merged["app"]["debug"] is True
    assert merged["app"]["name"] == DEFAULTS["app"]["name"]


def test_unknown_list_policy_is_rejected() -> None:
    with pytest.raises(ValueError):
        merge({}, {}, list_policy="append")
