"""隐藏验收用例：预发布标签的排序与范围语义。

这些断言不在基线仓库里，Agent 看不到。
"""

from __future__ import annotations

import pytest

from semverlite.version import parse, satisfies


def test_prerelease_sorts_before_its_release() -> None:
    assert parse("1.0.0-alpha") < parse("1.0.0")
    assert parse("1.0.0") > parse("1.0.0-alpha")
    assert parse("2.3.4-rc.1") < parse("2.3.4")


def test_prerelease_labels_sort_lexically() -> None:
    assert parse("1.0.0-alpha") < parse("1.0.0-beta")
    assert parse("1.0.0-beta") < parse("1.0.0-rc")


def test_numeric_identifiers_compare_numerically_not_as_text() -> None:
    assert parse("1.0.0-rc.2") < parse("1.0.0-rc.10")
    assert parse("1.0.0-alpha.9") < parse("1.0.0-alpha.10")


def test_numeric_identifiers_rank_below_alphanumeric() -> None:
    assert parse("1.0.0-1") < parse("1.0.0-alpha")
    assert parse("1.0.0-alpha") > parse("1.0.0-1")


def test_longer_prerelease_wins_when_shared_prefix_is_equal() -> None:
    assert parse("1.0.0-alpha") < parse("1.0.0-alpha.1")
    assert parse("1.0.0-alpha.1") > parse("1.0.0-alpha")


def test_prerelease_chain_is_totally_ordered() -> None:
    chain = ["1.0.0-alpha", "1.0.0-alpha.1", "1.0.0-alpha.beta",
             "1.0.0-beta", "1.0.0-beta.2", "1.0.0-beta.11", "1.0.0-rc.1", "1.0.0"]
    for lower, higher in zip(chain, chain[1:]):
        assert parse(lower) < parse(higher), f"{lower} 应小于 {higher}"


def test_prerelease_does_not_satisfy_a_range_starting_at_its_release() -> None:
    assert not satisfies("1.2.3-beta", ">=1.2.3")
    assert satisfies("1.2.3-beta", ">=1.2.3-beta")
    assert not satisfies("1.2.3-beta", "^1.2.3")


def test_release_still_satisfies_its_own_lower_bound() -> None:
    assert satisfies("1.2.3", ">=1.2.3")
