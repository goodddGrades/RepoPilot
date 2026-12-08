"""隐藏验收用例：递归通配与取反优先级。

Agent 看不到这些断言——它只能从题面和代码里推断出"`**` 和 `!` 的语义不对"。
"""

from __future__ import annotations

from pathmatch import compile_patterns


def test_double_star_prefix_matches_files_at_repository_root() -> None:
    matcher = compile_patterns(["**/*.py"])
    assert matcher.match("setup.py")
    assert matcher.match("c.py")


def test_double_star_prefix_matches_arbitrary_depth() -> None:
    matcher = compile_patterns(["**/*.py"])
    assert matcher.match("a/b/c.py")
    assert matcher.match("a/b/c/d/e.py")


def test_double_star_in_the_middle_matches_zero_segments() -> None:
    matcher = compile_patterns(["a/**/b.py"])
    assert matcher.match("a/b.py")
    assert matcher.match("a/x/b.py")
    assert matcher.match("a/x/y/b.py")


def test_trailing_double_star_covers_everything_below() -> None:
    matcher = compile_patterns(["src/**"])
    assert matcher.match("src/a.py")
    assert matcher.match("src/pkg/deep/mod.py")
    assert not matcher.match("tests/a.py")


def test_negation_wins_when_it_comes_last() -> None:
    matcher = compile_patterns(["*.log", "!keep.log"])
    assert matcher.match("other.log")
    assert not matcher.match("keep.log")


def test_lone_negation_excludes_nothing_by_itself() -> None:
    matcher = compile_patterns(["# 只有取反规则时，没有任何东西被排除", "!important.txt"])
    assert not matcher.match("important.txt")
    assert not matcher.match("other.txt")


def test_negation_can_reopen_a_directory_rule() -> None:
    matcher = compile_patterns(["build/", "!build/keep/"])
    assert matcher.match("build/drop.txt")
    assert not matcher.match("build/keep/pinned.txt")


def test_last_matching_rule_wins_across_several_negations() -> None:
    matcher = compile_patterns(["*.py", "!test_*.py", "test_keep.py"])
    assert matcher.match("app.py")
    assert not matcher.match("test_x.py")
    assert matcher.match("test_keep.py")
