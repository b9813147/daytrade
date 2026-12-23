"""重播：用錄下來的 tick 跑完整的一天（模擬券商撮合），驗證整套流程。

tick CSV 欄位：ts, code, price, volume[, total_volume, simtrade]
（實盤時系統會自動把 tick 錄到 data/ticks/YYYY-MM-DD.csv）
"""
from __future__ import annotations

import csv
import random
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Dict, Iterable, List, Optional

from .broker.sim_broker import SimBroker
from .config import Settings
from .core.clock import ManualClock
from .core.models import ContractSpec, Tick
from .core.prices import limit_prices, round_to_tick
from .db.store import Store
from .scheduler.calendar import TradingCalendar
from .trader import Trader


def load_ticks(path: Path) -> List[Tick]:
    out: List[Tick] = []
    with Path(path).open(encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            out.append(Tick(code=row["code"], ts=datetime.fromisoformat(row["ts"]), price=float(row["price"]),
                            volume=int(float(row["volume"])), total_volume=int(float(row.get("total_volume") or 0)),
                            simtrade=str(row.get("simtrade", "0")).strip() in ("1", "True", "true")))
    out.sort(key=lambda t: t.ts)
    return out


def specs_from_ticks(settings: Settings, ticks: List[Tick]) -> Dict[str, ContractSpec]:
    first: Dict[str, float] = {}
    for t in ticks:
        first.setdefault(t.code, t.price)
    specs = {}
    for w in settings.watchlist:
        if not w.enabled or w.code not in first:
            continue
        ref = first[w.code]
        up, down = limit_prices(ref)
        specs[w.code] = ContractSpec(w.code, w.note or w.code, int(w.multiplier or 1000), ref, up, down, w.underlying)
    return specs


def synthetic_ticks(codes: Dict[str, float], day: date, seed: int = 7) -> List[Tick]:
    """產生一天的假 tick（隨機漫步加上一段趨勢），只用來測試流程，不代表真實行情。"""
    rng = random.Random(seed)
    ticks: List[Tick] = []
    for i, (code, base) in enumerate(codes.items()):
        price = base
        drift = (1 if i % 2 == 0 else -1) * base * 0.00004
        t = datetime.combine(day, time(8, 45))
        end = datetime.combine(day, time(13, 45))
        while t < end:
            t += timedelta(seconds=rng.randint(2, 9))
            minute = (t - datetime.combine(day, time(9, 0))).total_seconds() / 60
            trend = drift if 20 <= minute <= 120 else 0.0
            price = max(1.0, price + trend * 6 + rng.gauss(0, base * 0.0008))
            burst = 4 if 20 <= minute <= 30 else 1
            vol = max(1, int(rng.expovariate(1 / (3 * burst))))
            ticks.append(Tick(code, t, round_to_tick(price), vol))
    ticks.sort(key=lambda x: x.ts)
    return ticks


def write_ticks(ticks: Iterable[Tick], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["ts", "code", "price", "volume", "total_volume", "simtrade"])
        for t in ticks:
            w.writerow([t.ts.isoformat(), t.code, t.price, t.volume, t.total_volume, int(t.simtrade)])


async def replay_day(settings: Settings, ticks: List[Tick], store: Store,
                     calendar: Optional[TradingCalendar] = None, specs: Optional[Dict[str, ContractSpec]] = None,
                     hooks: Optional[Dict] = None) -> Trader:
    """依時間順序把 tick 餵給模擬券商，並在每個時段切換點、每秒呼叫 step()。"""
    if not ticks:
        raise ValueError("沒有 tick 資料")
    day = ticks[0].ts.date()
    clock = ManualClock(datetime.combine(day, time(7, 29)))
    specs = specs or specs_from_ticks(settings, ticks)
    broker = SimBroker(specs, clock, capital=settings.trading.capital_twd,
                       slippage_ticks=settings.costs.slippage_ticks_backtest)
    settings.market.record_ticks = False
    trader = Trader(settings, broker, clock, store, calendar or TradingCalendar(), threaded_broker=False)
    trader.attach_loop()
    hooks = hooks or {}

    async def step_to(ts: datetime) -> None:
        # 每秒走一次，讓逾時、改價、分段平倉照真實時間發生
        while clock.now() + timedelta(seconds=1) <= ts:
            clock.advance(1)
            await trader.step()
            await trader.drain()
            hook = hooks.get(clock.now().replace(microsecond=0))
            if hook:
                await hook(trader, broker)
        clock.set(ts)

    await step_to(datetime.combine(day, time(7, 30)))
    for tick in ticks:
        await step_to(tick.ts)
        broker.feed_tick(tick)
        await trader.drain()
        await trader.step()
        await trader.drain()
    await step_to(datetime.combine(day, time(13, 46)))
    return trader
