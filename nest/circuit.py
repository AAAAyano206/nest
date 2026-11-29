"""熔断器。

closed：正常放行；连续失败到阈值 → open；open 期间直接失败；
冷却 reset_timeout 秒后进 half_open，放一个探测请求，成功就回 closed，
失败就再 open，冷却时间翻倍（上限 max_timeout）。
"""

from __future__ import annotations

import threading
import time

CLOSED = "closed"
OPEN = "open"
HALF_OPEN = "half_open"


class CircuitOpen(RuntimeError):
    """熔断器打开时抛出。"""


class CircuitBreaker:
    def __init__(self, name: str = "default", threshold: int = 5, reset_timeout: float = 30.0,
                 max_timeout: float = 300.0):
        self.name = name
        self.threshold = max(1, int(threshold))
        self.reset_timeout = float(reset_timeout)
        self.max_timeout = float(max_timeout)
        self.state = CLOSED
        self.failures = 0
        self.opened_at = 0.0
        self.cooldown = self.reset_timeout
        self.trips = 0
        self._probe = False
        self._lock = threading.Lock()

    # ---- 状态 ----

    def _now(self) -> float:
        return time.monotonic()

    def _check(self) -> None:
        if self.state == OPEN and self._now() - self.opened_at >= self.cooldown:
            self.state = HALF_OPEN
            self._probe = False

    @property
    def retry_after(self) -> float:
        if self.state != OPEN:
            return 0.0
        return max(0.0, round(self.cooldown - (self._now() - self.opened_at), 3))

    def snapshot(self) -> dict:
        with self._lock:
            self._check()
            return {
                "name": self.name,
                "state": self.state,
                "failures": self.failures,
                "trips": self.trips,
                "cooldown": self.cooldown,
                "retry_after": self.retry_after,
            }

    def reset(self) -> None:
        with self._lock:
            self.state = CLOSED
            self.failures = 0
            self.cooldown = self.reset_timeout
            self._probe = False

    # ---- 调用 ----

    def call(self, func, *args, **kwargs):
        with self._lock:
            self._check()
            if self.state == OPEN:
                raise CircuitOpen("%s 熔断中，%.1f 秒后再试" % (self.name, self.retry_after))
            if self.state == HALF_OPEN:
                if self._probe:
                    raise CircuitOpen("%s 正在探测恢复" % self.name)
                self._probe = True
        try:
            result = func(*args, **kwargs)
        except Exception:
            self._on_failure()
            raise
        else:
            self._on_success()
            return result

    def _on_success(self) -> None:
        with self._lock:
            self.failures = 0
            if self.state == HALF_OPEN:
                self.state = CLOSED
                self.cooldown = self.reset_timeout
            self._probe = False

    def _on_failure(self) -> None:
        with self._lock:
            self.failures += 1
            if self.state == HALF_OPEN or self.failures >= self.threshold:
                self.state = OPEN
                self.opened_at = self._now()
                self.trips += 1
                self.cooldown = min(self.max_timeout, max(self.reset_timeout, self.cooldown * 2 if self.trips > 1 else self.reset_timeout))
            self._probe = False

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            self._on_success()
        else:
            self._on_failure()
        return False
