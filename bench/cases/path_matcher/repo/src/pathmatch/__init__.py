"""``pathmatch``：gitignore 风格的路径匹配器（无外部依赖）。"""

from .matcher import PathMatcher, compile_patterns

__all__ = ["PathMatcher", "compile_patterns"]
