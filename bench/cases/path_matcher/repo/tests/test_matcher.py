"""可见单测：基线状态下全部通过。"""

from __future__ import annotations

from pathmatch import compile_patterns


def test_basename_pattern_matches_at_any_depth() -> None:
    matcher = compile_patterns(["*.log"])
    assert matcher.match("a.log")
    assert matcher.match("logs/2026/a.log")
    assert not matcher.match("a.py")


def test_anchored_pattern_only_matches_root() -> None:
    matcher = compile_patterns(["/build"])
    assert matcher.match("build")
    assert not matcher.match("pkg/build")


def test_directory_rule_covers_its_contents() -> None:
    matcher = compile_patterns(["build/"])
    assert matcher.match("build/a.o")
    assert matcher.match("pkg/build/a.o")
    assert not matcher.match("builder/a.o")


def test_question_mark_matches_single_character() -> None:
    matcher = compile_patterns(["v?.txt"])
    assert matcher.match("v1.txt")
    assert not matcher.match("v10.txt")


def test_slash_pattern_is_relative_to_root() -> None:
    matcher = compile_patterns(["docs/*.md"])
    assert matcher.match("docs/readme.md")
    assert not matcher.match("docs/sub/readme.md")


def test_comments_and_blank_lines_are_ignored() -> None:
    matcher = compile_patterns(["", "   ", "# 注释", "*.tmp"])
    assert matcher.match("x.tmp")
    assert not matcher.match("x.md")


def test_single_star_stays_within_one_segment() -> None:
    matcher = compile_patterns(["a/*/b.py"])
    assert matcher.match("a/x/b.py")
    assert not matcher.match("a/x/y/b.py")
    assert not matcher.match("a/b.py")
