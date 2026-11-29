"""SLO 直方图。

按固定桶记延迟，算可用性、p50 / p95 / p99。桶上限是毫秒，
最后一档是 +inf（记为 2 倍最大桶，仅用于插值展示）。
"""

from __future__ import annotations

import threading

BUCKETS = (5, 10, 25, 50, 100, 250, 500, 1000, 2500, 5000, 10000)


class Histogram:
    def __init__(self):
        self.counts = [0] * (len(BUCKETS) + 1)
        self.total = 0
        self.errors = 0
        self._lock = threading.Lock()

    def record(self, latency_ms: float, ok: bool = True) -> None:
        with self._lock:
            self.total += 1
            if not ok:
                self.errors += 1
            for index, edge in enumerate(BUCKETS):
                if latency_ms <= edge:
                    self.counts[index] += 1
                    return
            self.counts[-1] += 1

    def percentile(self, pct: float) -> float:
        with self._lock:
            total = sum(self.counts)
            if not total:
                return 0.0
            target = max(1, int(round(total * pct / 100.0)))
            seen = 0
            for index, count in enumerate(self.counts):
                seen += count
                if seen >= target:
                    return float(BUCKETS[index] if index < len(BUCKETS) else BUCKETS[-1] * 2)
            return float(BUCKETS[-1] * 2)

    def snapshot(self) -> dict:
        with self._lock:
            total = self.total
            errors = self.errors
        availability = 1.0 if total == 0 else round((total - errors) / total, 4)
        return {
            "requests": total,
            "errors": errors,
            "availability": availability,
            "p50_ms": self.percentile(50),
            "p95_ms": self.percentile(95),
            "p99_ms": self.percentile(99),
            "buckets": dict(zip(BUCKETS, self.counts[:-1])),
            "overflow": self.counts[-1],
        }

    def reset(self) -> None:
        with self._lock:
            self.counts = [0] * (len(BUCKETS) + 1)
            self.total = 0
            self.errors = 0


_GLOBAL = Histogram()


def record(latency_ms: float, ok: bool = True) -> None:
    _GLOBAL.record(latency_ms, ok)


def snapshot() -> dict:
    return _GLOBAL.snapshot()


def reset() -> None:
    _GLOBAL.reset()
