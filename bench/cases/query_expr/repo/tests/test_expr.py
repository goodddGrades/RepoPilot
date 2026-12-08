"""可见单测：基线状态下全部通过（记录里的字段都是存在的）。"""

from __future__ import annotations

import pytest

from queryexpr import Q


def test_single_condition() -> None:
    assert Q(tag="x").matches({"tag": "x"})
    assert not Q(tag="x").matches({"tag": "y"})


def test_and() -> None:
    query = Q(tag="x") & Q(score=1)
    assert query.matches({"tag": "x", "score": 1})
    assert not query.matches({"tag": "x", "score": 2})


def test_or() -> None:
    query = Q(tag="x") | Q(tag="y")
    assert query.matches({"tag": "y"})
    assert not query.matches({"tag": "z"})


def test_not_with_present_field() -> None:
    query = ~Q(tag="x")
    assert query.matches({"tag": "y"})
    assert not query.matches({"tag": "x"})


def test_comparison_operators() -> None:
    assert Q(qty__gt=5).matches({"qty": 6})
    assert not Q(qty__gt=5).matches({"qty": 5})
    assert Q(qty__gte=5).matches({"qty": 5})
    assert Q(qty__lt=5).matches({"qty": 4})
    assert Q(status__in=("a", "b")).matches({"status": "b"})


def test_string_operators() -> None:
    assert Q(name__startswith="ab").matches({"name": "abcdef"})
    assert Q(name__contains="cd").matches({"name": "abcdef"})
    assert Q(name__endswith="ef").matches({"name": "abcdef"})


def test_multiple_kwargs_are_anded() -> None:
    query = Q(tag="x", score=1)
    assert query.matches({"tag": "x", "score": 1})
    assert not query.matches({"tag": "x", "score": 2})


def test_nested_combination() -> None:
    query = (Q(a=1) | Q(b=2)) & Q(c=3)
    assert query.matches({"a": 9, "b": 2, "c": 3})
    assert not query.matches({"a": 9, "b": 9, "c": 3})


def test_filter_helper() -> None:
    records = [{"n": 1}, {"n": 2}, {"n": 3}]
    assert Q(n__gte=2).filter(records) == [{"n": 2}, {"n": 3}]


def test_unknown_operator_is_rejected() -> None:
    with pytest.raises(ValueError):
        Q(n__between=(1, 2))
