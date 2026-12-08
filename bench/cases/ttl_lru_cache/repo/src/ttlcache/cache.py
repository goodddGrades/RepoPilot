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
from typing import Any, Callable, Iterator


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
        if key in self._data:
            self._data[key] = (expires_at, value)
            return
        while len(self._data) >= self.maxsize:
            self._data.popitem(last=False)
        self._data[key] = (expires_at, value)

    def delete(self, key: str) -> bool:
        return self._data.pop(key, None) is not None

    # ---- 视图 ----------------------------------------------------------
    def __len__(self) -> int:
        return len(self._data)

    def __contains__(self, key: str) -> bool:
        return self.get(key, _MISSING) is not _MISSING

    def keys(self) -> list[str]:
        return [key for key, _ in self._data.items()]

    def items(self) -> Iterator[tuple[str, Any]]:
        for key, (_, value) in self._data.items():
            yield key, value

    def values(self) -> list[Any]:
        return [value for _, value in self.items()]


_MISSING = object()
