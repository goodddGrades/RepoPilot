"""隐藏验收用例：字段缺失/为 None 时必须落进"未知"，取反仍然是未知。"""

from __future__ import annotations

from queryexpr import Q


def test_negation_of_a_missing_field_does_not_match() -> None:
    query = ~Q(tag="spam")
    assert not query.matches({}), "没有 tag 字段的记录不能被 ~Q(tag='spam') 收进来"
    assert not query.matches({"tag": None}), "tag 为 None 同样是'不知道'"


def test_negation_of_a_present_non_matching_field_still_matches() -> None:
    query = ~Q(tag="spam")
    assert query.matches({"tag": "ok"})


def test_double_negation_of_unknown_stays_unknown() -> None:
    query = ~~Q(tag="spam")
    assert not query.matches({})
    assert query.matches({"tag": "spam"})


def test_and_with_unknown_is_false() -> None:
    query = Q(a=1) & Q(missing=2)
    assert not query.matches({"a": 1})
    assert query.evaluate({"a": 1}) is None


def test_or_with_unknown_and_true_is_true() -> None:
    query = Q(missing=1) | Q(b=2)
    assert query.matches({"b": 2})


def test_or_of_two_unknowns_is_unknown() -> None:
    query = Q(a=1) | Q(b=2)
    assert query.evaluate({}) is None
    assert not query.matches({})


def test_negated_or_of_two_unknowns_is_unknown() -> None:
    query = ~(Q(a=1) | Q(b=2))
    assert not query.matches({}), "两个未知取反后仍是未知，不是'命中'"


def test_unknown_conjunct_poisons_the_whole_match() -> None:
    query = (Q(a=1) | Q(b=2)) & ~Q(c=3)
    assert query.matches({"a": 1, "c": 9})
    assert not query.matches({"a": 1}), "c 缺失时整棵树是未知，不该命中"
    assert not query.matches({}, )


def test_false_wins_over_unknown_in_and() -> None:
    query = Q(a=1) & Q(missing=2)
    assert query.evaluate({"a": 2}) is False


def test_incomparable_types_are_unknown_not_an_exception() -> None:
    query = Q(qty__gt=5)
    assert query.evaluate({"qty": "many"}) is None
    assert not (~query).matches({"qty": "many"})
