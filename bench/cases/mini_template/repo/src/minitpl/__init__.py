"""``minitpl``：一个只做变量替换与过滤器的小模板引擎。"""

from .template import FILTERS, TemplateError, render

__all__ = ["FILTERS", "TemplateError", "render"]
