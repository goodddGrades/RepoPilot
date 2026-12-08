"""带 TTL 的 LRU 缓存。

两个维度同时存在时最容易写错的不是"怎么过期"，而是**过期项还算不算占位**：
过期的键既不该被读到，也不该占着容量把还活着的键挤出去。

时间通过 ``clock`` 注入，测试可以拨表而不用真的 sleep——
让单测依赖 ``time.sleep`` 是"偶发失败"的头号来源。
"""

from __future__ import annotations

import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Callable


@dataclass
class CacheStats:
    hits: int = 0
    misses: int = 0

    @property
    def lookups(self) -> int:
        return self.hits + self.misses

    @property
    def hit_rate(self) -> float:
        return 0.0 if self.lookups == 0 else self.hits / self.lookups


class TTLCache:
    def __init__(self, maxsize: int, ttl: float,
                 clock: Callable[[], float] = time.monotonic) -> None:
        if maxsize <= 0:
            raise ValueError("maxsize 必须为正整数")
        if ttl <= 0:
            raise ValueError("ttl 必须为正数")
        self.maxsize = maxsize
        self.ttl = ttl
        self._clock = clock
        self._data: OrderedDict[str, tuple[float, Any]] = OrderedDict()
        self.stats = CacheStats()

    # ---- 内部 ----------------------------------------------------------
    def _purge(self) -> None:
        """清掉所有已过期项。

        必须扫全表而不是只看队首：过期时间由**写入时刻**决定，
        而队列顺序由**访问**决定，两者没有单调关系——队首那个可能刚刚被刷新过，
        过期的那几个可能排在队尾。
        """
        now = self._clock()
        expired = [key for key, (expires_at, _) in self._data.items() if expires_at <= now]
        for key in expired:
            del self._data[key]

    # ---- 读写 ----------------------------------------------------------
    def get(self, key: str, default: Any = None) -> Any:
        entry = self._data.get(key)
        if entry is None:
            self.stats.misses += 1
            return default
        expires_at, value = entry
        if expires_at <= self._clock():
            del self._data[key]
            self.stats.misses += 1
            return default
        self._data.move_to_end(key)
        self.stats.hits += 1
        return value

    def set(self, key: str, value: Any) -> None:
        expires_at = self._clock() + self.ttl
        # 先清过期项：它们不该占着容量把还活着的键挤出去。
        self._purge()
        if key in self._data:
            # 先删再插：OrderedDict 的直接赋值**不会**改变位置，
            # 而"刚被写过"的键必须变成最新，否则下一次淘汰会把它当成最旧的丢掉。
            del self._data[key]
        while len(self._data) >= self.maxsize:
            self._data.popitem(last=False)
        self._data[key] = (expires_at, value)

    def delete(self, key: str) -> bool:
        return self._data.pop(key, None) is not None

    # ---- 视图 ----------------------------------------------------------
    def __len__(self) -> int:
        self._purge()
        return len(self._data)

    def __contains__(self, key: str) -> bool:
        return self.get(key, _MISSING) is not _MISSING

    def keys(self) -> list[str]:
        self._purge()
        return list(self._data.keys())

    def items(self) -> list[tuple[str, Any]]:
        # 不要写成生成器：生成器里的 `_purge()` 要等到第一次 next() 才跑，
        # 调用方"取到视图"和"视图生效"之间就会有一段不一致的窗口。
        self._purge()
        return [(key, value) for key, (_, value) in self._data.items()]

    def values(self) -> list[Any]:
        return [value for _, value in self.items()]


_MISSING = object()
