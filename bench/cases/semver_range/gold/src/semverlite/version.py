"""最小语义化版本比较器（SemVer 2.0 的子集）。

支持 ``major.minor.patch`` 与可选的 ``-prerelease``；不支持 build metadata
（``+sha.abc``）——本项目不需要它，硬加只会让"两个版本是否相同"变得含糊。

预发布标签按点分段，每段是数字或字母数字组合。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

_PATTERN = re.compile(
    r"^(?P<major>0|[1-9]\d*)\.(?P<minor>0|[1-9]\d*)\.(?P<patch>0|[1-9]\d*)"
    r"(?:-(?P<pre>[0-9A-Za-z.-]+))?$"
)

_OPERATOR = re.compile(r"^(>=|<=|>|<|==|!=|\^|~=)?\s*(.+)$")


class InvalidVersion(ValueError):
    """版本串不符合 SemVer。"""


@dataclass(frozen=True)
class Version:
    major: int
    minor: int
    patch: int
    prerelease: tuple[str, ...] = ()

    def __str__(self) -> str:
        core = f"{self.major}.{self.minor}.{self.patch}"
        return f"{core}-{'.'.join(self.prerelease)}" if self.prerelease else core

    def _core(self) -> tuple[int, int, int]:
        return (self.major, self.minor, self.patch)

    # ---- 排序 ----------------------------------------------------------
    def __lt__(self, other: "Version") -> bool:
        if self._core() != other._core():
            return self._core() < other._core()
        return _prerelease_lt(self.prerelease, other.prerelease)

    def __le__(self, other: "Version") -> bool:
        return self == other or self < other

    def __gt__(self, other: "Version") -> bool:
        return other < self

    def __ge__(self, other: "Version") -> bool:
        return self == other or other < self


def _prerelease_lt(left: tuple[str, ...], right: tuple[str, ...]) -> bool:
    """SemVer 的预发布优先级。

    规则（按顺序判定）：
    1. 没有预发布标签的版本**大于**任何带标签的同核心版本；
    2. 逐段比较：纯数字段按数值比，数字段低于字母数字段，字母数字段按字节序比；
    3. 前缀完全相同时，段数少的更小（``alpha`` < ``alpha.1``）。
    """
    if not left:
        return False
    if not right:
        return True
    for a, b in zip(left, right):
        if a == b:
            continue
        a_numeric, b_numeric = a.isdigit(), b.isdigit()
        if a_numeric and b_numeric:
            return int(a) < int(b)
        if a_numeric != b_numeric:
            return a_numeric
        return a < b
    return len(left) < len(right)


def parse(text: str) -> Version:
    """把版本串解析成 :class:`Version`。"""
    if not isinstance(text, str):
        raise InvalidVersion(f"版本必须是字符串，收到 {type(text).__name__}")
    matched = _PATTERN.match(text.strip())
    if not matched:
        raise InvalidVersion(f"无法解析的版本: {text!r}")
    prerelease = matched.group("pre")
    return Version(
        int(matched.group("major")),
        int(matched.group("minor")),
        int(matched.group("patch")),
        tuple(prerelease.split(".")) if prerelease else (),
    )


def _bump_major(version: Version) -> Version:
    return Version(version.major + 1, 0, 0)


def _bump_minor(version: Version) -> Version:
    return Version(version.major, version.minor + 1, 0)


def satisfies(version: str | Version, spec: str) -> bool:
    """判断 ``version`` 是否落在 ``spec`` 描述的范围内。

    ``spec`` 支持逗号分隔的多个条件（全部满足才算命中），单个条件可以是
    ``>=1.2.3`` / ``<2.0.0`` / ``^1.2.3``（主版本内） / ``~=1.2.3``（次版本内）
    或裸版本号（等价于 ``==``）。
    """
    current = version if isinstance(version, Version) else parse(version)
    for raw in spec.split(","):
        part = raw.strip()
        if not part:
            continue
        matched = _OPERATOR.match(part)
        if not matched:
            raise InvalidVersion(f"无法解析的版本范围: {part!r}")
        operator = matched.group(1) or "=="
        target = parse(matched.group(2).strip())
        if not _matches(current, operator, target):
            return False
    return True


def _matches(current: Version, operator: str, target: Version) -> bool:
    if operator == ">=":
        return current >= target
    if operator == "<=":
        return current <= target
    if operator == ">":
        return current > target
    if operator == "<":
        return current < target
    if operator == "==":
        return current == target
    if operator == "!=":
        return current != target
    if operator == "^":
        return target <= current < _bump_major(target)
    if operator == "~=":
        return target <= current < _bump_minor(target)
    raise InvalidVersion(f"不支持的运算符: {operator}")
