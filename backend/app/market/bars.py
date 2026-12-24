"""tick 合成 1 分 K，並計算當日 VWAP。"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import List, Optional

from ..core.models import Bar, Tick


def minute_of(ts: datetime) -> datetime:
    return ts.replace(second=0, microsecond=0)


class BarBuilder:
    """單一商品的 1 分 K 合成。K 棒以開始時間標記（09:00 = 09:00:00~09:00:59）。"""

    def __init__(self, code: str):
        self.code = code
        self._current: Optional[Bar] = None

    def on_tick(self, tick: Tick) -> List[Bar]:
        done: List[Bar] = []
        m = minute_of(tick.ts)
        cur = self._current
        if cur is not None and m > cur.start:
            done.append(cur)
            cur = None
        if cur is None:
            self._current = Bar(self.code, m, tick.price, tick.price, tick.price, tick.price, tick.volume,
                                tick.price * tick.volume)
        else:
            cur.high = max(cur.high, tick.price)
            cur.low = min(cur.low, tick.price)
            cur.close = tick.price
            cur.volume += tick.volume
            cur.amount = (cur.amount or 0.0) + tick.price * tick.volume
        return done

    def flush(self, now: datetime) -> Optional[Bar]:
        """這分鐘已經過了卻沒有新 tick，也要把 K 棒收掉。"""
        cur = self._current
        if cur is not None and now >= cur.start + timedelta(minutes=1):
            self._current = None
            return cur
        return None

    @property
    def current(self) -> Optional[Bar]:
        return self._current


class SessionStats:
    """當日累計：VWAP、成交量、開高低。只計算 start 之後的成交（預設 09:00 現貨開盤後）。"""

    def __init__(self):
        self.pv = 0.0
        self.volume = 0
        self.open: Optional[float] = None
        self.high: Optional[float] = None
        self.low: Optional[float] = None
        self.last: Optional[float] = None

    def add(self, price: float, volume: int) -> None:
        self.pv += price * volume
        self.volume += volume
        if self.open is None:
            self.open = price
        self.high = price if self.high is None else max(self.high, price)
        self.low = price if self.low is None else min(self.low, price)
        self.last = price

    def add_bar(self, bar: Bar) -> None:
        self.pv += bar.amount if bar.amount is not None else bar.close * bar.volume
        self.volume += bar.volume
        if self.open is None:
            self.open = bar.open
        self.high = bar.high if self.high is None else max(self.high, bar.high)
        self.low = bar.low if self.low is None else min(self.low, bar.low)
        self.last = bar.close

    @property
    def vwap(self) -> Optional[float]:
        if self.volume <= 0:
            return None
        return self.pv / self.volume
