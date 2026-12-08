"""隐藏验收用例：引号里的分隔符、转义的花括号。"""

from __future__ import annotations

import pytest

from minitpl import TemplateError, render


def test_comma_inside_a_quoted_argument_is_not_a_separator() -> None:
    assert render("{{ text|truncate(6, ', ') }}", {"text": "abcdefgh"}) == "abcdef, "


def test_several_arguments_with_commas_in_them() -> None:
    template = "{{ text|replace('a, b', 'X; Y') }}"
    assert render(template, {"text": "a, b and a, b"}) == "X; Y and X; Y"


def test_pipe_inside_a_quoted_argument_is_not_a_filter_separator() -> None:
    assert render("{{ text|replace('|', '/') }}", {"text": "a|b"}) == "a/b"


def test_double_open_brace_is_an_escape() -> None:
    assert render("{{{{", {}) == "{{"
    assert render("literal {{{{ only", {}) == "literal {{ only"


def test_escape_mixed_with_a_real_variable() -> None:
    assert render("literal {{{{ and {{ name }}", {"name": "ada"}) == "literal {{ and ada"


def test_chain_with_quoted_arguments() -> None:
    template = "{{ title|upper|truncate(4, '...') }}"
    assert render(template, {"title": "release notes"}) == "RELE..."


def test_unclosed_expression_is_kept_verbatim() -> None:
    assert render("oops {{ name", {"name": "x"}) == "oops {{ name"
