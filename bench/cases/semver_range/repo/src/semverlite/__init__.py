"""``semverlite``：只做版本解析与比较，不联网、不读文件。"""

from .version import InvalidVersion, Version, parse, satisfies

__all__ = ["InvalidVersion", "Version", "parse", "satisfies"]
