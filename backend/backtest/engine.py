"""回測引擎：用 1 分 K 回放，策略與風控用的是跟實盤同一份程式（app.strategy / app.risk）。

成交假設（刻意保守）：
- 訊號在 K 棒收完才成立，下一根 K 棒開盤價成交，再加滑價。
- 開盤跳空超過滑價上限就放棄進場（不追價）。
- 同一根 K 棒同時碰到停損與停利，當作先停損。
- 跳空穿過停損價，用開盤價（更差的價格）出場。
- 跌停鎖死（最高 = 最低 = 跌停價）時多單出不去，順延到下一根；空單遇漲停鎖死同理。
- 09:05 前不進場、13:00 後不開新倉、flatten_1（預設 13:15）起強制出場。
- 成本：手續費買賣都收（有最低金額）、證交稅只有賣出收（現股當沖 0.15%）。
"""
from __future__ import annotations

import csv
import json
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from app.config import RiskConfig, Settings
from app.core.models import Action, Bar, ContractSpec, Side
from app.core.prices import add_ticks, limit_prices, ticks_between
from app.position.book import leg_costs
from app.risk.manager import EntryContext, RiskManager
from app.scheduler.session import _t
from app.strategy.base import StrategyContext
from app.strategy.engine import StrategyEngine, build_strategies

from app.core.metrics import summarize


@dataclass
class BTTrade:
    trade_date: str
    code: str
    side: str
    qty: int
    entry_ts: str
    entry_price: float
    exit_ts: str
    exit_price: float
    gross: float
    costs: float
    net: float
    exit_reason: str
    strategy: str


@dataclass
class _Pos:
    code: str
    side: Side
    qty: int
    entry_price: float
    entry_ts: datetime
    stop: float
    target: float
    strategy: str
    entry_cost: float


@dataclass
class BTResult:
    trades: List[BTTrade] = field(default_factory=list)
    rejected: List[Dict] = field(default_factory=list)
    days: List[str] = field(default_factory=list)


def load_bars(path: Path) -> Dict[date, List[Bar]]:
    """CSV 欄位：datetime（K 棒開始時間）, code, open, high, low, close, volume。"""
    by_day: Dict[date, List[Bar]] = {}
    with Path(path).open(encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            ts = datetime.fromisoformat(row.get("datetime") or row["start"])
            bar = Bar(row["code"], ts, float(row["open"]), float(row["high"]), float(row["low"]),
                      float(row["close"]), int(float(row["volume"])))
            by_day.setdefault(ts.date(), []).append(bar)
    for bars in by_day.values():
        bars.sort(key=lambda b: (b.start, b.code))
    return dict(sorted(by_day.items()))


class _Ctx(StrategyContext):
    def __init__(self, specs: Dict[str, ContractSpec], vwap_start: time):
        self.specs = specs
        self.vwap_start = vwap_start
        self._now = datetime.min
        self._bars: Dict[str, List[Bar]] = {}
        self._pv: Dict[str, float] = {}
        self._vol: Dict[str, int] = {}

    def reset(self) -> None:
        self._bars.clear()
        self._pv.clear()
        self._vol.clear()

    def add(self, bar: Bar) -> None:
        self._bars.setdefault(bar.code, []).append(bar)
        if bar.start.time() >= self.vwap_start:
            typical = (bar.high + bar.low + bar.close) / 3
            self._pv[bar.code] = self._pv.get(bar.code, 0.0) + typical * bar.volume
            self._vol[bar.code] = self._vol.get(bar.code, 0) + bar.volume

    def now(self) -> datetime:
        return self._now

    def bars(self, code: str) -> List[Bar]:
        return self._bars.get(code, [])

    def vwap(self, code: str) -> Optional[float]:
        v = self._vol.get(code, 0)
        return self._pv[code] / v if v > 0 else None

    def spec(self, code: str) -> ContractSpec:
        return self.specs[code]

    def volume_since(self, code: str, since: datetime) -> int:
        return sum(b.volume for b in self._bars.get(code, []) if b.start >= since)


class BacktestEngine:
    def __init__(self, settings: Settings, specs: Dict[str, ContractSpec]):
        self.s = settings
        self.specs = specs
        sch = settings.schedule
        self.t_entry = _t(sch.trading_start)
        self.t_exit_only = _t(sch.exit_only)
        self.t_flatten = _t(sch.flatten_1)
        self.slip = settings.costs.slippage_ticks_backtest

    def _cost(self, code: str, price: float, qty: int, action: Action) -> float:
        return leg_costs(price, qty, self.specs[code].multiplier, self.s.costs, action)

    def run(self, bars_by_day: Dict[date, List[Bar]],
            prev_closes: Optional[Dict[date, Dict[str, float]]] = None) -> BTResult:
        """prev_closes：每天各股的前一日收盤（系統選股時每天的股票不同，前一天不一定在資料裡）。"""
        res = BTResult()
        engine = StrategyEngine(build_strategies(self.s.strategies), self.s.market.near_threshold)
        prev_close: Dict[str, float] = {}
        for day, bars in bars_by_day.items():
            res.days.append(day.isoformat())
            known = {**prev_close, **((prev_closes or {}).get(day) or {})}
            self._run_day(day, bars, engine, known, res)
            for b in bars:
                prev_close[b.code] = b.close
        return res

    def _run_day(self, day: date, bars: List[Bar], engine: StrategyEngine, prev_close: Dict[str, float],
                 res: BTResult) -> None:
        engine.reset_day()
        risk = RiskManager(RiskConfig(**asdict(self.s.risk)), self.s.trading.capital_twd)
        risk.reset_day(day)
        ctx = _Ctx(self.specs, _t(self.s.schedule.stock_open))
        limits = {c: limit_prices(p) for c, p in prev_close.items()}
        for c, spec in self.specs.items():          # 策略算停利上限要用當天的漲跌停
            spec.limit_up, spec.limit_down = limits.get(c, (0.0, 0.0))
        positions: Dict[str, _Pos] = {}
        pending_entry: Dict[str, Tuple] = {}       # code → (signal, qty)
        pending_exit: Dict[str, str] = {}          # code → 原因
        realized = 0.0
        halted_flatten = False
        last_close: Dict[str, float] = {}

        def close(pos: _Pos, price: float, ts: datetime, reason: str) -> None:
            nonlocal realized
            mult = self.specs[pos.code].multiplier
            gross = (price - pos.entry_price) * pos.qty * pos.side.sign * mult
            costs = pos.entry_cost + self._cost(pos.code, price, pos.qty, Action.to_close(pos.side))
            net = gross - costs
            realized += net
            res.trades.append(BTTrade(day.isoformat(), pos.code, pos.side.value, pos.qty,
                                      pos.entry_ts.isoformat(), pos.entry_price, ts.isoformat(), price,
                                      round(gross, 2), round(costs, 2), round(net, 2), reason, pos.strategy))
            risk.on_trade_closed(pos.code, net, reason == "停損", ts)
            del positions[pos.code]

        def locked(bar: Bar, side: Side) -> bool:
            lim = limits.get(bar.code)
            if not lim or bar.high != bar.low:
                return False
            up, down = lim
            return (side is Side.LONG and bar.low <= down) or (side is Side.SHORT and bar.high >= up)

        for bar in bars:
            code = bar.code
            if code not in self.specs:
                continue
            t = bar.start.time()
            pos = positions.get(code)
            # 1. 上一根留下的出場
            if pos and (code in pending_exit or t >= self.t_flatten or halted_flatten) and not locked(bar, pos.side):
                reason = pending_exit.pop(code, None) or ("風控平倉" if halted_flatten else "強制平倉")
                price = add_ticks(bar.open, -self.slip * pos.side.sign)
                close(pos, price, bar.start, reason)
                pos = None
            # 2. 上一根留下的進場
            if code in pending_entry:
                sig, qty = pending_entry.pop(code)
                if pos is None and self.t_entry <= t < self.t_exit_only and risk.can_enter:
                    price = add_ticks(bar.open, self.slip * sig.side.sign)
                    slip = ticks_between(sig.price, price) * sig.side.sign
                    if slip > self.s.risk.max_slippage_ticks:
                        res.rejected.append({"ts": bar.start.isoformat(), "code": code, "reason": f"開盤滑價 {slip} 檔"})
                        engine.signal_result(sig, False)
                    else:
                        positions[code] = _Pos(code, sig.side, qty, price, bar.start, sig.stop, sig.target,
                                               sig.strategy, self._cost(code, price, qty, Action.to_open(sig.side)))
                        risk.on_entry_filled()
                        pos = positions[code]
            # 3. K 棒內停損停利
            if pos and not locked(bar, pos.side):
                long = pos.side is Side.LONG
                hit_stop = bar.low <= pos.stop if long else bar.high >= pos.stop
                hit_target = bar.high >= pos.target if long else bar.low <= pos.target
                if hit_stop:
                    worse = min(pos.stop, bar.open) if long else max(pos.stop, bar.open)
                    close(pos, add_ticks(worse, -self.slip * pos.side.sign), bar.start, "停損")
                    pos = None
                elif hit_target:
                    close(pos, pos.target, bar.start, "停利")
                    pos = None
            # 4. 收棒後交給策略
            ctx._now = bar.start + timedelta(minutes=1)
            ctx.add(bar)
            out = engine.on_bar(bar, ctx, _PosView(pos) if pos else None)
            for c, reason in out.exits:
                if c in positions:
                    pending_exit[c] = reason
            for c, new_stop in out.stop_moves:
                if c in positions:
                    positions[c].stop = new_stop
            for sig in out.signals:
                now = ctx._now
                if sig.side is Side.SHORT and not self.s.trading.allow_short:
                    engine.signal_result(sig, False)
                    res.rejected.append({"ts": now.isoformat(), "code": code, "reason": "設定不做空"})
                    continue
                decision = risk.check_entry(EntryContext(
                    now=now, phase_allows_entry=self.t_entry <= now.time() < self.t_exit_only,
                    open_positions=len(positions) + len(pending_entry), has_position_in_code=code in positions,
                    has_working_entry=code in pending_entry,
                    volume_5m=ctx.volume_since(code, now - timedelta(minutes=5)), code=code))
                engine.signal_result(sig, decision.ok)
                if decision.ok:
                    pending_entry[code] = (sig, decision.qty)
                else:
                    res.rejected.append({"ts": now.isoformat(), "code": code, "reason": decision.reason})
            # 5. 單日虧損上限（含未實現）
            last_close[code] = bar.close
            unreal = sum((last_close.get(p.code, p.entry_price) - p.entry_price) * p.qty * p.side.sign
                         * self.specs[p.code].multiplier for p in positions.values())
            if not halted_flatten and risk.update_pnl(realized, unreal, bar.start):
                halted_flatten = True
        # 收盤還沒出場的（資料不足）用最後價格出場
        last = {}
        for b in bars:
            last[b.code] = b
        for code, pos in list(positions.items()):
            b = last[code]
            close(pos, add_ticks(b.close, -self.slip * pos.side.sign), b.start, "資料結束")


class _PosView:
    """給策略看的持倉（方向、策略名稱、成本與停損）。"""

    def __init__(self, pos: _Pos):
        self.side = pos.side
        self.strategy = pos.strategy
        self.code = pos.code
        self.avg_price = pos.entry_price
        self.stop = pos.stop


def split_result(res: BTResult, split: Optional[date]) -> Dict[str, Dict]:
    trades = [asdict(t) for t in res.trades]
    out = {"all": summarize(trades)}
    if split:
        out["train"] = summarize([t for t in trades if date.fromisoformat(t["trade_date"]) <= split])
        out["validation"] = summarize([t for t in trades if date.fromisoformat(t["trade_date"]) > split])
    return out


def write_report(res: BTResult, summary: Dict, out_dir: Path) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    with (out_dir / "trades.csv").open("w", newline="", encoding="utf-8") as fh:
        fields = list(BTTrade.__dataclass_fields__)
        w = csv.DictWriter(fh, fieldnames=fields)
        w.writeheader()
        for t in res.trades:
            w.writerow(asdict(t))
    (out_dir / "summary.json").write_text(json.dumps({"summary": summary, "days": len(res.days),
                                                      "rejected": len(res.rejected)}, ensure_ascii=False, indent=2),
                                          encoding="utf-8")
    return out_dir
