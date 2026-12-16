"""筛选结果的会话内缓存：条件指纹 + 数据签名 → 结果，LRU(4)。

存在意义只有一个：**同条件第二次点【开始筛选】不发 SQL**（实测一次 4–34s，
用户会反复点同一个条件看结果）。因此键必须同时包含：

* 条件指纹（方向 / M / N / 实时开关 / 首次突破 K / 样本阈值）；
* **数据签名**（`max(trade_date)` + 当日行数）—— 不能用文件 mtime：WAL 模式下
  主文件 mtime 会停留在上一次检查点，实测停在 12-07 而库内已有 12-08 数据；
* 实时快照的 `captured_at`（同一天内刷新过快照，结果应随之变化）。

容量取 4：用户实际只会来回比较两三组条件，再多也命中不到；而每份结果含
几千个 `ScreenHit`（每行 ~300B），4 份约 5MB，可忽略。
"""
from __future__ import annotations

import time
from collections import OrderedDict
from typing import Any

from core.applog import get_logger

log = get_logger("screen")

CAPACITY = 4


def _norm(value: Any) -> Any:
    """把指纹压成可哈希的稳定结构（dict → tuple of items，list → tuple）。"""
    if isinstance(value, dict):
        return tuple(sorted((str(k), _norm(v)) for k, v in value.items()))
    if isinstance(value, (list, tuple)):
        return tuple(_norm(v) for v in value)
    return value


class ScreenCache:
    """极简 LRU。线程不安全是刻意的：只在主线程（页面）读写，worker 不碰它。"""

    def __init__(self, capacity: int = CAPACITY) -> None:
        self._store: OrderedDict[tuple, Any] = OrderedDict()
        self._capacity = max(1, int(capacity))
        self.hits = 0
        self.misses = 0

    @staticmethod
    def make_key(fingerprint: dict, signature: dict, live_stamp: str = "") -> tuple:
        return (_norm(fingerprint), _norm(signature), str(live_stamp or ""))

    def get(self, key: tuple) -> Any | None:
        if key in self._store:
            self._store.move_to_end(key)
            self.hits += 1
            return self._store[key]
        self.misses += 1
        return None

    def put(self, key: tuple, value: Any) -> None:
        self._store[key] = value
        self._store.move_to_end(key)
        while len(self._store) > self._capacity:
            self._store.popitem(last=False)

    def clear(self) -> None:
        self._store.clear()
        self.hits = 0
        self.misses = 0

    def __len__(self) -> int:
        return len(self._store)

    def stats(self) -> dict:
        return {"size": len(self._store), "capacity": self._capacity,
                "hits": self.hits, "misses": self.misses}


class ScreenTimer:
    """分段计时（取数 / 判定 / 补查），用于状态栏的一句话耗时。"""

    def __init__(self) -> None:
        self.t0 = time.perf_counter()
        self.marks: dict[str, float] = {}

    def mark(self, name: str) -> float:
        now = time.perf_counter()
        self.marks[name] = now - self.t0
        return self.marks[name]

    @property
    def elapsed(self) -> float:
        return time.perf_counter() - self.t0

    def summary(self) -> str:
        return " · ".join(f"{k} {v:.2f}s" for k, v in self.marks.items())
