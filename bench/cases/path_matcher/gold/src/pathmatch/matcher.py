"""gitignore 风格的路径匹配（子集）。

支持的语法：

* 空行与 ``#`` 开头是注释；
* ``!`` 前缀表示取反，**最后一条命中的规则说了算**（这是 gitignore 的核心语义：
  后面的规则可以推翻前面的规则，否则"先排除全部再逐条放行"这种写法根本没法用）；
* 以 ``/`` 结尾只匹配目录（命中目录即命中其下所有内容）；
* 含 ``/`` 的模式锚定仓库根，不含 ``/`` 的模式按 basename 在任意层匹配；
* ``**`` 匹配任意层目录，``*`` 匹配单个路径段内的任意字符，``?`` 匹配单个字符。
"""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Rule:
    source: str
    negated: bool
    dir_only: bool
    anchored: bool
    regex: re.Pattern[str]

    def matches(self, path: str, is_dir: bool) -> bool:
        # 锚定与否已经在正则里表达（非锚定规则编译成 `^(?:.*/)?...`），
        # 这里不再分叉——两处都判一遍是同类规则出现两种解释的经典来源。
        return bool(self.regex.match(path))


def _translate(pattern: str) -> str:
    """把 glob 翻译成正则片段（不含锚点）。

    ``**`` 的两条分支必须分开处理：

    * ``**/`` 是"零层或更多层目录"，编译成 ``(?:[^/]+/)*``——
      这样才能匹配仓库根下的文件（零层），也就是 ``**/*.py`` 命中 ``setup.py``；
    * 尾部的 ``**`` 是"这层往下的一切"，编译成 ``.*``。
    """
    out: list[str] = []
    index = 0
    while index < len(pattern):
        char = pattern[index]
        if char == "*":
            if pattern[index:index + 2] == "**":
                index += 2
                if pattern[index:index + 1] == "/":
                    index += 1
                    out.append("(?:[^/]+/)*")
                else:
                    out.append(".*")
                continue
            out.append("[^/]*")
            index += 1
            continue
        if char == "?":
            out.append("[^/]")
            index += 1
            continue
        out.append(re.escape(char))
        index += 1
    return "".join(out)


def _compile(source: str) -> Rule:
    negated = source.startswith("!")
    body = source[1:] if negated else source
    dir_only = body.endswith("/")
    body = body.rstrip("/")
    # 前导 `/` 只是"锚定"的写法，不是路径的一部分：不剥掉的话 `/build`
    # 会编译成 `^/build$`，永远匹配不到规范化后的 `build`。
    if body.startswith("/"):
        body = body.lstrip("/")
        anchored = True
    else:
        anchored = "/" in body
    translated = _translate(body)
    suffix = "(?:/.*)?" if dir_only else ""
    if anchored:
        pattern = f"^{translated}{suffix}$"
    else:
        pattern = f"^(?:.*/)?{translated}{suffix}$"
    return Rule(source=source, negated=negated, dir_only=dir_only,
                anchored=anchored, regex=re.compile(pattern))


class PathMatcher:
    def __init__(self, patterns: list[str]) -> None:
        self.rules = [_compile(line.strip()) for line in patterns
                      if line.strip() and not line.strip().startswith("#")]

    def match(self, path: str, *, is_dir: bool = False) -> bool:
        normalized = path.replace("\\", "/").strip("/")
        result = False
        for rule in self.rules:
            if rule.matches(normalized, is_dir):
                result = not rule.negated
        return result


def compile_patterns(patterns: list[str]) -> PathMatcher:
    return PathMatcher(patterns)
