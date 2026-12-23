"""價格跳動單位。台股升降單位（依價位分級）。"""
from __future__ import annotations

import math

# (價格上限, 跳動單位)，價格 < 上限時套用
_TICK_TABLE = (
    (10.0, 0.01),
    (50.0, 0.05),
    (100.0, 0.1),
    (500.0, 0.5),
    (1000.0, 1.0),
    (float("inf"), 5.0),
)


def tick_size(price: float) -> float:
    for upper, size in _TICK_TABLE:
        if price < upper:
            return size
    return 5.0


def _round(value: float) -> float:
    return round(value, 2)


def round_to_tick(price: float, direction: str = "nearest") -> float:
    """把價格對齊到合法跳動。direction: nearest / up / down。"""
    if price <= 0:
        return price
    size = tick_size(price)
    steps = price / size
    if direction == "up":
        n = math.ceil(steps - 1e-9)
    elif direction == "down":
        n = math.floor(steps + 1e-9)
    else:
        n = round(steps)
    return _round(n * size)


def add_ticks(price: float, n: int) -> float:
    """往上（n>0）或往下（n<0）移動 n 檔，跨級距時逐檔計算。"""
    p = round_to_tick(price)
    step = 1 if n > 0 else -1
    for _ in range(abs(n)):
        if step > 0:
            p = _round(p + tick_size(p))
        else:
            # 往下時要用「下一檔」所在級距的跳動單位
            size = tick_size(p - 1e-9)
            p = _round(p - size)
    return p


def ticks_between(a: float, b: float) -> int:
    """a 到 b 之間相差幾檔（b 高於 a 為正）。"""
    if a == b:
        return 0
    lo, hi = (a, b) if b > a else (b, a)
    n, p = 0, round_to_tick(lo)
    while p < hi - 1e-9 and n < 10000:
        p = _round(p + tick_size(p))
        n += 1
    return n if b > a else -n


def limit_prices(reference: float, pct: float = 0.10) -> tuple:
    """依參考價計算漲跌停（台股一般為 ±10%）。"""
    up = round_to_tick(reference * (1 + pct), "down")
    down = round_to_tick(reference * (1 - pct), "up")
    return up, down
