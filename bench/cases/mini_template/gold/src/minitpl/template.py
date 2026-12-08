"""极简模板引擎：``{{ 变量 }}`` 与 ``{{ 变量|过滤器(参数) }}``。

语法约定：

* 变量按点号路径取值（``user.name``），取不到就抛 :class:`TemplateError`——
  渲染出一个空串比抛错危险得多：用户看到的是一封缺了收件人的邮件；
* 过滤器用 ``|`` 串联，参数在括号里，字符串参数用单引号或双引号包住；
* ``{{{{`` 是转义，渲染成字面的 ``{{``；
* 不在 ``{{ }}`` 里的文本原样输出，不做 HTML 转义（这个引擎不面向 HTML）。
"""

from __future__ import annotations

import re
from typing import Any, Callable

_CALL = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\s*(?:\((.*)\))?$", re.S)


class TemplateError(ValueError):
    """模板语法或取值错误。"""


def _upper(value: Any) -> str:
    return str(value).upper()


def _lower(value: Any) -> str:
    return str(value).lower()


def _truncate(value: Any, limit: Any, suffix: Any = "…") -> str:
    text = str(value)
    limit = int(limit)
    if limit < 0:
        raise TemplateError("truncate 的长度不能为负数")
    return text if len(text) <= limit else text[:limit] + str(suffix)


def _join(value: Any, separator: Any = ",") -> str:
    if isinstance(value, str):
        raise TemplateError("join 需要可迭代对象，不能是字符串")
    return str(separator).join(str(item) for item in value)


def _default(value: Any, fallback: Any = "") -> Any:
    return fallback if value is None or value == "" else value


def _replace(value: Any, old: Any, new: Any = "") -> str:
    return str(value).replace(str(old), str(new))


FILTERS: dict[str, Callable[..., Any]] = {
    "upper": _upper,
    "lower": _lower,
    "truncate": _truncate,
    "join": _join,
    "default": _default,
    "replace": _replace,
}


def _split_top_level(text: str, separator: str) -> list[str]:
    """按 ``separator`` 切分，但**跳过引号内与括号内**的分隔符。

    这一条是过滤器参数能带逗号/竖线的前提：``truncate(6, ", ")`` 里的那个逗号
    属于参数值，不属于参数分隔符。用 ``str.split`` 切出来的 ``['6', '"', ' "']``
    会让 ``truncate`` 收到三个参数，报出来的是"参数个数不对"，
    而真正的原因是切分器不认识引号。
    """
    parts: list[str] = []
    buffer: list[str] = []
    quote: str | None = None
    depth = 0
    for char in text:
        if quote is not None:
            buffer.append(char)
            if char == quote:
                quote = None
            continue
        if char in "'\"":
            quote = char
            buffer.append(char)
            continue
        if char == "(":
            depth += 1
            buffer.append(char)
            continue
        if char == ")":
            depth -= 1
            buffer.append(char)
            continue
        if char == separator and depth == 0:
            parts.append("".join(buffer))
            buffer = []
            continue
        buffer.append(char)
    parts.append("".join(buffer))
    return parts


def _parse_args(text: str) -> list[Any]:
    text = text.strip()
    if not text:
        return []
    return [_literal(part.strip()) for part in _split_top_level(text, ",")]


def _literal(token: str) -> Any:
    if len(token) >= 2 and token[0] == token[-1] and token[0] in "'\"":
        return token[1:-1]
    try:
        return int(token)
    except ValueError:
        return token


def _resolve(path: str, context: dict[str, Any]) -> Any:
    current: Any = context
    for part in path.split("."):
        if isinstance(current, dict) and part in current:
            current = current[part]
        else:
            raise TemplateError(f"变量不存在: {path}")
    return current


def _apply_filter(segment: str, value: Any) -> Any:
    matched = _CALL.match(segment.strip())
    if not matched:
        raise TemplateError(f"无法解析的过滤器: {segment!r}")
    name = matched.group(1)
    handler = FILTERS.get(name)
    if handler is None:
        raise TemplateError(f"未知过滤器: {name}（可用: {', '.join(sorted(FILTERS))}）")
    args = _parse_args(matched.group(2) or "")
    return handler(value, *args)


def _evaluate(expression: str, context: dict[str, Any]) -> Any:
    segments = _split_top_level(expression, "|")
    value = _resolve(segments[0].strip(), context)
    for segment in segments[1:]:
        value = _apply_filter(segment, value)
    return value


def render(template: str, context: dict[str, Any]) -> str:
    """渲染模板。

    刻意不用一条大正则：``{{{{`` 这个转义必须比 ``{{`` 先被识别，
    而正则替换是"从左往右找第一个更短的匹配"，转义会被拆成两个空表达式。
    手写扫描把优先级写清楚，也顺便能对未闭合的 ``{{`` 给出确定行为（原样保留）。
    """
    out: list[str] = []
    index = 0
    while True:
        start = template.find("{{", index)
        if start < 0:
            out.append(template[index:])
            break
        out.append(template[index:start])
        if template.startswith("{{{{", start):
            out.append("{{")
            index = start + 4
            continue
        end = template.find("}}", start + 2)
        if end < 0:
            # 未闭合：当普通文本处理。抛错会让"模板里有半个花括号"变成整个渲染失败，
            # 而这种情况在自然语言文本里非常常见。
            out.append(template[start:])
            break
        out.append(str(_evaluate(template[start + 2:end], context)))
        index = end + 2
    return "".join(out)
