"""行情模組：保存最新報價、合成 K 棒、偵測報價中斷，並把 tick 錄成 CSV 供重播。"""
from __future__ import annotations

import csv
from collections import deque
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Deque, Dict, IO, List, Optional

from ..core.models import Bar, Quote, Tick
from .bars import BarBuilder, SessionStats


class MarketFeed:
    def __init__(self, stats_start: time = time(9, 0), keep_bars: int = 400):
        self.stats_start = stats_start
        self._builders: Dict[str, BarBuilder] = {}
        self._stats: Dict[str, SessionStats] = {}
        self._bars: Dict[str, Deque[Bar]] = {}
        self._keep = keep_bars
        self.last_tick: Dict[str, Tick] = {}
        self.quotes: Dict[str, Quote] = {}
        self.underlying_last: Dict[str, float] = {}
        self.underlying_opened: Dict[str, bool] = {}
        self.last_tick_at: Optional[datetime] = None
        self._recorder: Optional[IO] = None
        self._writer = None
        self._record_day: Optional[date] = None
        self.record_dir: Optional[Path] = None

    # ---- 錄製 ----
    def enable_recording(self, directory: Path) -> None:
        self.record_dir = Path(directory)
        self.record_dir.mkdir(parents=True, exist_ok=True)

    def _record(self, tick: Tick) -> None:
        if self.record_dir is None:
            return
        day = tick.ts.date()
        if self._record_day != day:
            self.close()
            path = self.record_dir / f"{day.isoformat()}.csv"
            new = not path.exists()
            self._recorder = path.open("a", newline="", encoding="utf-8")
            self._writer = csv.writer(self._recorder)
            if new:
                self._writer.writerow(["ts", "code", "price", "volume", "total_volume", "simtrade"])
            self._record_day = day
        self._writer.writerow([tick.ts.isoformat(), tick.code, tick.price, tick.volume, tick.total_volume,
                               int(tick.simtrade)])

    def close(self) -> None:
        if self._recorder is not None:
            self._recorder.close()
            self._recorder = None

    # ---- 行情 ----
    def reset_day(self) -> None:
        self._builders.clear()
        self._stats.clear()
        self._bars.clear()
        self.last_tick.clear()
        self.quotes.clear()
        self.underlying_last.clear()
        self.underlying_opened.clear()
        self.last_tick_at = None

    def restore_history(self, code: str, bars: List[Bar]) -> None:
        """以已完成 K 棒重建 VWAP 與圖表資料，保留尚未收完的當分鐘。"""
        builder = self._builders.get(code)
        partial = builder.current if builder else None
        stats = SessionStats()
        completed = sorted((b for b in bars if b.start.time() >= self.stats_start), key=lambda b: b.start)
        for bar in completed:
            stats.add_bar(bar)
        if partial is not None and partial.start.time() >= self.stats_start:
            stats.add_bar(partial)
        self._stats[code] = stats
        self._bars[code] = deque(completed, maxlen=self._keep)

    def on_tick(self, tick: Tick) -> List[Bar]:
        self._record(tick)
        if tick.simtrade:            # 試撮不算成交
            return []
        self.last_tick[tick.code] = tick
        self.last_tick_at = tick.ts if self.last_tick_at is None else max(self.last_tick_at, tick.ts)
        if tick.ts.time() >= self.stats_start:
            self._stats.setdefault(tick.code, SessionStats()).add(tick.price, tick.volume)
        builder = self._builders.setdefault(tick.code, BarBuilder(tick.code))
        done = builder.on_tick(tick)
        for bar in done:
            self._keep_bar(bar)
        return done

    def on_quote(self, quote: Quote) -> None:
        self.quotes[quote.code] = quote

    def on_underlying_tick(self, code: str, ts: datetime, price: float) -> None:
        self.underlying_last[code] = price
        if ts.time() >= self.stats_start:
            self.underlying_opened[code] = True

    def flush(self, now: datetime) -> List[Bar]:
        out: List[Bar] = []
        for b in self._builders.values():
            bar = b.flush(now)
            if bar is not None:
                self._keep_bar(bar)
                out.append(bar)
        return out

    def _keep_bar(self, bar: Bar) -> None:
        dq = self._bars.setdefault(bar.code, deque(maxlen=self._keep))
        dq.append(bar)

    # ---- 查詢 ----
    def bars(self, code: str) -> List[Bar]:
        return list(self._bars.get(code, ()))

    def last_price(self, code: str) -> Optional[float]:
        t = self.last_tick.get(code)
        return t.price if t else None

    def vwap(self, code: str) -> Optional[float]:
        s = self._stats.get(code)
        return s.vwap if s else None

    def session(self, code: str) -> Optional[SessionStats]:
        return self._stats.get(code)

    def volume_since(self, code: str, since: datetime) -> int:
        total = sum(b.volume for b in self._bars.get(code, ()) if b.start >= since)
        cur = self._builders.get(code)
        if cur and cur.current and cur.current.start >= since:
            total += cur.current.volume
        return total

    def seconds_since_tick(self, now: datetime) -> Optional[float]:
        if self.last_tick_at is None:
            return None
        return (now - self.last_tick_at).total_seconds()

    def best_prices(self, code: str):
        """回傳 (bid, ask)。沒有五檔時用最後成交價代替。"""
        q = self.quotes.get(code)
        if q and q.bid > 0 and q.ask > 0:
            return q.bid, q.ask
        p = self.last_price(code)
        return (p, p) if p else (None, None)

    def volume_5m(self, code: str, now: datetime) -> int:
        return self.volume_since(code, now - timedelta(minutes=5))
