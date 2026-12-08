"""可见单测：基线状态下全部通过，用来防止"修一个坏三个"。"""

from __future__ import annotations

import pytest

from semverlite import InvalidVersion, parse, satisfies


def test_parse_fields() -> None:
    version = parse("1.2.3")
    assert (version.major, version.minor, version.patch) == (1, 2, 3)
    assert version.prerelease == ()
    assert str(version) == "1.2.3"


def test_parse_rejects_short_forms() -> None:
    for text in ("1.2", "1", "v1.2.3", "1.2.3.4"):
        with pytest.raises(InvalidVersion):
            parse(text)


def test_release_ordering() -> None:
    assert parse("1.0.0") < parse("1.0.1")
    assert parse("1.0.1") < parse("1.1.0")
    assert parse("1.9.9") < parse("2.0.0")
    assert parse("1.0.0") <= parse("1.0.0")


def test_comparison_operators() -> None:
    assert satisfies("1.5.0", ">=1.0.0")
    assert not satisfies("0.9.0", ">=1.0.0")
    assert satisfies("1.5.0", ">=1.0.0, <2.0.0")
    assert not satisfies("2.0.0", ">=1.0.0, <2.0.0")
    assert satisfies("1.0.0", "==1.0.0")
    assert satisfies("1.0.1", "!=1.0.0")


def test_caret_and_tilde() -> None:
    assert satisfies("1.9.9", "^1.2.0")
    assert not satisfies("2.0.0", "^1.2.0")
    assert satisfies("1.2.9", "~=1.2.3")
    assert not satisfies("1.3.0", "~=1.2.3")


def test_prerelease_is_carried_in_the_text() -> None:
    assert str(parse("2.0.0-rc.1")) == "2.0.0-rc.1"
    assert parse("2.0.0-rc.1").prerelease == ("rc", "1")
