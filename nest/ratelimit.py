"""令牌桶限流。

按 key 分桶（token、IP 或租户），每 key 一个桶；超限时返回 Retry-After。
默认关闭，`NEST_RATE_LIMIT=100/60` 表示每分钟 100 次（每秒 100/60）。
"""

from __future__ import annotations

import os
import threading
import time
from typing import Dict


def parse_rate(spec: str) -> tuple:
    """'100/60' -> (100, 60)，也接受 '50'（每秒 50）。"""

    spec = (spec or "").strip()
    if not spec:
        return (0.0, 0.0)
    if "/" in spec:
        count, window = spec.split("/", 1)
    else:
        count, window = spec, "1"
    try:
        count_f = float(count)
        window_f = float(window)
    except ValueError:
        raise ValueError("限流配置要写成 次数/秒数，比如 100/60")
    if count_f <= 0 or window_f <= 0:
        raise ValueError("限流配置要是正数")
    return (count_f, window_f)


class TokenBucket:
    def __init__(self, capacity: float, rate: float):
        self.capacity = float(capacity)
        self.rate = float(rate)  # 每秒补充
        self.tokens = float(capacity)
        self.updated = time.monotonic()

    def _refill(self) -> None:
        now = time.monotonic()
        self.tokens = min(self.capacity, self.tokens + (now - self.updated) * self.rate)
        self.updated = now

    def take(self, cost: float = 1.0) -> bool:
        self._refill()
        if self.tokens >= cost:
            self.tokens -= cost
            return True
        return False

    def retry_after(self, cost: float = 1.0) -> float:
        """还要等几秒才够一次。"""

        self._refill()
        missing = max(0.0, cost - self.tokens)
        return round(missing / self.rate, 3) if self.rate else 1.0


class Limiter:
    def __init__(self, count: float, window: float, burst: float = 0.0):
        self.count = float(count)
        self.window = float(window)
        self.burst = float(burst or count)
        self.rate = self.count / self.window if self.window else 0.0
        self._buckets: Dict[str, TokenBucket] = {}
        self._lock = threading.Lock()

    @classmethod
    def from_spec(cls, spec: str) -> "Limiter":
        count, window = parse_rate(spec)
        if not count:
            return cls(0, 1)
        return cls(count, window)

    @property
    def enabled(self) -> bool:
        return self.rate > 0

    def _bucket(self, key: str) -> TokenBucket:
        bucket = self._buckets.get(key)
        if bucket is None:
            bucket = TokenBucket(self.burst, self.rate)
            self._buckets[key] = bucket
        return bucket

    def allow(self, key: str, cost: float = 1.0) -> tuple:
        """返回 (是否放行, 需要等待的秒数)。"""

        if not self.enabled:
            return (True, 0.0)
        with self._lock:
            bucket = self._bucket(key or "-")
            if bucket.take(cost):
                return (True, 0.0)
            return (False, bucket.retry_after(cost))

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()


def from_env() -> Limiter:
    return Limiter.from_spec(os.environ.get("NEST_RATE_LIMIT", ""))
