"""可见单测：基线状态下全部通过。"""

from __future__ import annotations

import pytest

from minitpl import TemplateError, render


def test_plain_text_passes_through() -> None:
    assert render("hello", {}) == "hello"


def test_simple_variable() -> None:
    assert render("hello {{ name }}!", {"name": "world"}) == "hello world!"


def test_dotted_path() -> None:
    assert render("{{ user.name }}", {"user": {"name": "ada"}}) == "ada"


def test_filter_with_single_argument() -> None:
    assert render("{{ text|truncate(3) }}", {"text": "abcdef"}) == "abc…"


def test_filter_chain() -> None:
    assert render("{{ name|upper|truncate(2, '') }}", {"name": "ada"}) == "AD"


def test_join_filter() -> None:
    assert render("{{ items|join('-') }}", {"items": [1, 2, 3]}) == "1-2-3"


def test_missing_variable_raises() -> None:
    with pytest.raises(TemplateError):
        render("{{ nope }}", {})


def test_unknown_filter_raises() -> None:
    with pytest.raises(TemplateError):
        render("{{ name|nosuchfilter }}", {"name": "x"})


def test_unbalanced_braces_are_left_alone() -> None:
    assert render("{{ name", {"name": "x"}) == "{{ name"
