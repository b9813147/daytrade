"""回測引擎：用 1 分 K 回放，策略與風控用的是跟實盤同一份程式（app.strategy / app.risk）。

成交假設（刻意保守）：
- 訊號在 K 棒收完才成立，下一根 K 棒開盤價成交，再加滑價。
- 開盤跳空超過滑價上限就放棄進場（不追價）。
- 同一根 K 棒同時碰到停損與停利，當作先停損。
- 跳空穿過停損價，用開盤價（更差的價格）出場。
- 跌停鎖死（最高 = 最低 = 跌停價）時多單出不去，順延到下一根；空單遇漲停鎖死同理。
- 09:05 前不進場、13:00 後不開新倉、flatten_1（預設 13:15）起強制出場。
- 資金：每天從 trading.capital_twd 起算，跟本機模擬一樣，進場金額（多空都算）不能超過
  「資金＋當天已實現損益－持倉市值」；同時出現的訊號先到先用。
- 過了最後進場時間的訊號（alert_only）不算進成績，但會用同樣的規則另外模擬「如果有進場」的損益，
  放在 signals 的 sim；資金與檔數跟真正的持倉一起計算，同一檔持有中不重複進場。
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
    signals: List[Dict] = field(default_factory=list)      # 所有訊號與結果（進場／沒進場的原因）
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

    def _intrabar_exit(self, pos: _Pos, bar: Bar) -> Optional[Tuple[float, str]]:
        """K 棒內有沒有碰到停損或停利（同時碰到當作先停損）。回傳 (出場價, 原因)。"""
        long = pos.side is Side.LONG
        if bar.low <= pos.stop if long else bar.high >= pos.stop:
            worse = min(pos.stop, bar.open) if long else max(pos.stop, bar.open)
            return add_ticks(worse, -self.slip * pos.side.sign), "停損"
        if bar.high >= pos.target if long else bar.low <= pos.target:
            return pos.target, "停利"
        return None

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
        pending_row: Dict[str, Dict] = {}          # code → 這個進場訊號在 res.signals 的那一筆
        pending_exit: Dict[str, str] = {}          # code → 原因
        realized = 0.0
        halted_flatten = False
        last_close: Dict[str, float] = {}
        capital = self.s.trading.capital_twd

        def value(c: str, price: float, qty: int) -> float:
            return price * qty * self.specs[c].multiplier

        def used_funds() -> float:
            held = sum(value(p.code, last_close.get(p.code, p.entry_price), p.qty) for p in positions.values())
            return held + sum(value(c, s.price, q) for c, (s, q) in pending_entry.items())

        def settle(pos: _Pos, price: float) -> Tuple[float, float, float]:
            gross = (price - pos.entry_price) * pos.qty * pos.side.sign * self.specs[pos.code].multiplier
            costs = pos.entry_cost + self._cost(pos.code, price, pos.qty, Action.to_close(pos.side))
            return gross, costs, gross - costs

        def close(pos: _Pos, price: float, ts: datetime, reason: str) -> None:
            nonlocal realized
            gross, costs, net = settle(pos, price)
            realized += net
            res.trades.append(BTTrade(day.isoformat(), pos.code, pos.side.value, pos.qty,
                                      pos.entry_ts.isoformat(), pos.entry_price, ts.isoformat(), price,
                                      round(gross, 2), round(costs, 2), round(net, 2), reason, pos.strategy))
            risk.on_trade_closed(pos.code, net, reason == "停損", ts)
            del positions[pos.code]

        # ---- 過了進場時間的訊號：另外模擬，不影響上面的持倉與損益 ----
        late_pending: Dict[str, Tuple] = {}        # code → (signal, qty, row)
        late_pos: Dict[str, Tuple[_Pos, Dict]] = {}
        late_exit: Dict[str, str] = {}
        late_realized = 0.0

        def late_close(code: str, price: float, ts: datetime, reason: str) -> None:
            nonlocal late_realized
            pos, row = late_pos.pop(code)
            late_exit.pop(code, None)
            _, costs, net = settle(pos, price)
            late_realized += net
            row["sim"] = {"side": pos.side.value, "entry_ts": pos.entry_ts.isoformat(), "entry_price": pos.entry_price,
                          "exit_ts": ts.isoformat(), "exit_price": price, "costs": round(costs, 2),
                          "net": round(net, 2), "exit_reason": reason}

        def late_signal(sig, row: Dict, now: datetime) -> None:
            if now.time() >= self.t_flatten:
                row["sim_note"] = "已過強制出場時間"
                return
            equity = capital + realized + late_realized
            used = used_funds() + sum(value(c, last_close.get(c, p.entry_price), p.qty) for c, (p, _) in late_pos.items()) \
                + sum(value(c, s.price, q) for c, (s, q, _) in late_pending.items())
            d = risk.check_entry(EntryContext(
                now=now, phase_allows_entry=True, code=sig.code,
                open_positions=len(positions) + len(pending_entry) + len(late_pos) + len(late_pending),
                has_position_in_code=sig.code in late_pos, has_working_entry=sig.code in late_pending,
                volume_5m=ctx.volume_since(sig.code, now - timedelta(minutes=5)),
                margin_usage_pct=100.0 * used / equity if equity > 0 else 100.0,
                order_value=value(sig.code, sig.price, self.s.risk.max_qty_per_order), available_funds=equity - used))
            if sig.side is Side.SHORT and not self.s.trading.allow_short:
                row["sim_note"] = "設定不做空"
            elif sig.code in late_pos or sig.code in late_pending:
                row["sim_note"] = "已持有，不重複進場"
            elif not d.ok:
                row["sim_note"] = "資金不足" if d.rule == "funds" else d.reason
            else:
                row["sim_note"] = "之後沒有成交"
                late_pending[sig.code] = (sig, d.qty, row)

        def late_bar(bar: Bar) -> None:
            """跟下面真正持倉同樣的順序：上一根留下的出場 → 進場 → 停損停利。"""
            code, t = bar.code, bar.start.time()
            if code in late_pos:
                pos = late_pos[code][0]
                if (code in late_exit or t >= self.t_flatten) and not locked(bar, pos.side):
                    late_close(code, add_ticks(bar.open, -self.slip * pos.side.sign), bar.start,
                               late_exit.get(code) or "強制平倉")
            if code in late_pending:
                sig, qty, row = late_pending.pop(code)
                price = add_ticks(bar.open, self.slip * sig.side.sign)
                slip = ticks_between(sig.price, price) * sig.side.sign
                if t >= self.t_flatten:
                    row["sim_note"] = "已過強制出場時間"
                elif slip > self.s.risk.max_slippage_ticks:
                    row["sim_note"] = f"開盤滑價 {slip} 檔"
                else:
                    row.pop("sim_note", None)
                    late_pos[code] = (_Pos(code, sig.side, qty, price, bar.start, sig.stop, sig.target, sig.strategy,
                                           self._cost(code, price, qty, Action.to_open(sig.side))), row)
            if code in late_pos:
                hit = None if locked(bar, late_pos[code][0].side) else self._intrabar_exit(late_pos[code][0], bar)
                if hit:
                    late_close(code, hit[0], bar.start, hit[1])

        def late_after(bar: Bar) -> None:
            """收棒後：策略出場條件與保本移停。"""
            if bar.code not in late_pos:
                return
            pos = late_pos[bar.code][0]
            strategy, view = engine.get(pos.strategy), _PosView(pos)
            reason = strategy.exit_reason(view, bar, ctx)
            if reason:
                late_exit[bar.code] = reason
            pos.stop = strategy.adjust_stop(view, bar, ctx) or pos.stop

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
            late_bar(bar)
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
                row = pending_row.pop(code)
                row["status"] = "下一分鐘已不能進場"
                if pos is None and self.t_entry <= t < self.t_exit_only and risk.can_enter:
                    price = add_ticks(bar.open, self.slip * sig.side.sign)
                    slip = ticks_between(sig.price, price) * sig.side.sign
                    if slip > self.s.risk.max_slippage_ticks:
                        res.rejected.append({"ts": bar.start.isoformat(), "code": code, "reason": f"開盤滑價 {slip} 檔"})
                        row["status"] = f"沒進場：開盤滑價 {slip} 檔"
                        engine.signal_result(sig, False)
                    else:
                        positions[code] = _Pos(code, sig.side, qty, price, bar.start, sig.stop, sig.target,
                                               sig.strategy, self._cost(code, price, qty, Action.to_open(sig.side)))
                        risk.on_entry_filled()
                        row.update(kind="entered", status="已進場")
                        pos = positions[code]
            # 3. K 棒內停損停利
            if pos and not locked(bar, pos.side):
                hit = self._intrabar_exit(pos, bar)
                if hit:
                    close(pos, hit[0], bar.start, hit[1])
                    pos = None
            # 4. 收棒後交給策略
            ctx._now = bar.start + timedelta(minutes=1)
            ctx.add(bar)
            late_after(bar)
            out = engine.on_bar(bar, ctx, _PosView(pos) if pos else None)
            for c, reason in out.exits:
                if c in positions:
                    pending_exit[c] = reason
            for c, new_stop in out.stop_moves:
                if c in positions:
                    positions[c].stop = new_stop
            for sig in out.signals:
                now = ctx._now
                row = {"ts": now.isoformat(), "code": code, "side": sig.side.value, "price": sig.price,
                       "stop": sig.stop, "target": sig.target, "vol_ratio": sig.indicators.get("vol_ratio"),
                       "kind": "blocked", "status": ""}
                res.signals.append(row)
                if sig.alert_only:
                    row.update(kind="late", status="已過進場時間")
                    late_signal(sig, row, now)
                    continue
                if sig.side is Side.SHORT and not self.s.trading.allow_short:
                    engine.signal_result(sig, False)
                    res.rejected.append({"ts": now.isoformat(), "code": code, "reason": "設定不做空"})
                    row["status"] = "沒進場：設定不做空"
                    continue
                equity, used = capital + realized, used_funds()
                order_value = value(code, sig.price, self.s.risk.max_qty_per_order)
                decision = risk.check_entry(EntryContext(
                    now=now, phase_allows_entry=self.t_entry <= now.time() < self.t_exit_only,
                    open_positions=len(positions) + len(pending_entry), has_position_in_code=code in positions,
                    has_working_entry=code in pending_entry,
                    volume_5m=ctx.volume_since(code, now - timedelta(minutes=5)), code=code,
                    margin_usage_pct=100.0 * used / equity if equity > 0 else 100.0,
                    order_value=order_value, available_funds=equity - used))
                engine.signal_result(sig, decision.ok)
                if decision.ok:
                    pending_entry[code] = (sig, decision.qty)
                    row["status"] = "沒進場：之後沒有成交"
                    pending_row[code] = row
                else:
                    item = {"ts": now.isoformat(), "code": code, "reason": decision.reason}
                    if decision.rule == "funds":
                        item.update(funds=True, value=round(order_value), over_capital=order_value > capital)
                    res.rejected.append(item)
                    row["status"] = "沒進場：" + ("資金不足" if decision.rule == "funds" else decision.reason)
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
        for code, (pos, _) in list(late_pos.items()):
            late_close(code, add_ticks(last[code].close, -self.slip * pos.side.sign), last[code].start, "資料結束")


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
