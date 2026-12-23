"""限速器：避免超過券商的查詢與下單頻率上限（實際上限以永豐官方文件為準）。"""
from __future__ import annotations

import threading
import time
from collections import deque
from typing import Callable, Deque


class RateLimiter:
    """滑動視窗：任意 per_seconds 秒內最多 max_calls 次，超過就等待。"""

    def __init__(self, max_calls: int, per_seconds: float, sleep: Callable[[float], None] = time.sleep,
                 monotonic: Callable[[], float] = time.monotonic):
        self.max_calls = max_calls
        self.per = per_seconds
        self._calls: Deque[float] = deque()
        self._lock = threading.Lock()
        self._sleep = sleep
        self._mono = monotonic

    def acquire(self) -> float:
        """取得一次額度，回傳等待了幾秒。"""
        waited = 0.0
        while True:
            with self._lock:
                now = self._mono()
                while self._calls and now - self._calls[0] >= self.per:
                    self._calls.popleft()
                if len(self._calls) < self.max_calls:
                    self._calls.append(now)
                    return waited
                wait = self.per - (now - self._calls[0]) + 0.01
            self._sleep(wait)
            waited += wait
