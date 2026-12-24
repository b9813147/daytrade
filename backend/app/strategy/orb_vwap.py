"""開盤區間突破／跌破 + VWAP（現股當沖）。

概念參考 stocksell 的 ORBVWAPEngine，可多可空（空單 = 現股當沖先賣後買）：
- 開盤區間：09:00 開盤後 or_minutes 分鐘內的最高、最低價。
- 多單：K 棒收盤突破區間高點、收在 VWAP 之上、量能達近 vol_lookback 根均量的 vol_mult 倍。
- 空單：對稱。
- 停損：開盤區間另一端或 stop_pct%，取離進場價較近者；停利 = 風險 × reward_risk。
- 策略出場：持有多單時收盤跌破 VWAP 超過緩衝（空單相反）。

這是驗證整套流程用的第一個策略，參數未經最佳化，上線前請先回測。
"""
from __future__ import annotations

from collections import deque
from datetime import datetime, time, timedelta
from typing import Any, Deque, Dict, Optional

from ..core.models import Bar, Side, Signal
from ..core.prices import add_ticks, round_to_tick, ticks_between
from .base import Strategy, StrategyContext


def _t(s: str) -> time:
    h, m = s.split(":")
    return time(int(h), int(m))


class _CodeState:
    def __init__(self, lookback: int):
        self.or_high: Optional[float] = None
        self.or_low: Optional[float] = None
        self.or_done = False
        self.history_ready = False
        self.entries = 0
        self.vols: Deque[int] = deque(maxlen=lookback)


class OrbVwapStrategy(Strategy):
    name = "orb_vwap"
    label = "開盤區間＋VWAP"
    defaults: Dict[str, Any] = {
        "or_start": "09:00",
        "or_minutes": 15,
        "vol_lookback": 10,
        "vol_mult": 1.5,
        "stop_pct": 1.0,
        "reward_risk": 2.0,
        "vwap_exit_buffer_pct": 0.2,
        "min_range_ticks": 3,
        "last_entry": "12:30",
        "allow_long": True,
        "allow_short": True,
        "max_entries_per_code": 1,
    }

    def __init__(self, params=None, enabled: bool = True):
        super().__init__(params, enabled)
        self._states: Dict[str, _CodeState] = {}

    def reset_day(self) -> None:
        self._states.clear()

    def _st(self, code: str) -> _CodeState:
        if code not in self._states:
            self._states[code] = _CodeState(int(self.params["vol_lookback"]))
        return self._states[code]

    def _or_window(self, day) -> tuple:
        start = datetime.combine(day, _t(self.params["or_start"]))
        return start, start + timedelta(minutes=int(self.params["or_minutes"]))

    def on_bar(self, bar: Bar, ctx: StrategyContext, has_position: bool) -> Optional[Signal]:
        p = self.params
        st = self._st(bar.code)
        or_start, or_end = self._or_window(bar.start.date())
        if bar.start < or_start:
            return None
        if bar.start < or_end:
            if bar.start == or_start:
                st.history_ready = True
            st.or_high = bar.high if st.or_high is None else max(st.or_high, bar.high)
            st.or_low = bar.low if st.or_low is None else min(st.or_low, bar.low)
            st.vols.append(bar.volume)
            return None
        if st.or_high is None or not st.history_ready:
            return None
        st.or_done = True
        avg_vol = (sum(st.vols) / len(st.vols)) if st.vols else 0.0
        st.vols.append(bar.volume)
        if has_position or st.entries >= int(p["max_entries_per_code"]):
            return None
        if bar.start.time() >= _t(p["last_entry"]):
            return None
        if ticks_between(st.or_low, st.or_high) < int(p["min_range_ticks"]):
            return None
        vwap = ctx.vwap(bar.code)
        if vwap is None or avg_vol <= 0:
            return None
        vol_ok = bar.volume >= float(p["vol_mult"]) * avg_vol
        if not vol_ok:
            return None
        side: Optional[Side] = None
        if p["allow_long"] and bar.close > st.or_high and bar.close > vwap:
            side = Side.LONG
        elif p["allow_short"] and bar.close < st.or_low and bar.close < vwap:
            side = Side.SHORT
        if side is None:
            return None

        entry = bar.close
        pct_stop = entry * (1 - side.sign * float(p["stop_pct"]) / 100)
        struct_stop = st.or_low if side is Side.LONG else st.or_high
        stop = max(pct_stop, struct_stop) if side is Side.LONG else min(pct_stop, struct_stop)
        stop = round_to_tick(stop)
        if side is Side.LONG and stop >= entry:
            stop = add_ticks(entry, -1)
        if side is Side.SHORT and stop <= entry:
            stop = add_ticks(entry, 1)
        risk = abs(entry - stop)
        target = round_to_tick(entry + side.sign * risk * float(p["reward_risk"]))
        st.entries += 1
        return Signal(
            id=f"{bar.code}-{bar.start:%Y%m%d%H%M}-{self.name}", ts=bar.start + timedelta(minutes=1),
            strategy=self.name, code=bar.code, side=side, price=entry, stop=stop, target=target,
            reason=("突破" if side is Side.LONG else "跌破") + "開盤區間且" + ("站上" if side is Side.LONG else "跌破")
                   + "VWAP、量增",
            indicators={"or_high": st.or_high, "or_low": st.or_low, "vwap": round(vwap, 2),
                        "volume": bar.volume, "avg_volume": round(avg_vol, 1),
                        "vol_ratio": round(bar.volume / avg_vol, 2)},
        )

    def on_signal_result(self, signal: Signal, accepted: bool) -> None:
        if not accepted:
            st = self._states.get(signal.code)
            if st is not None and st.entries > 0:
                st.entries -= 1

    def progress(self, code: str, price: Optional[float], ctx: StrategyContext) -> float:
        st = self._states.get(code)
        if st is None or not st.or_done or not st.history_ready or price is None \
                or st.entries >= int(self.params["max_entries_per_code"]):
            return 0.0
        width = st.or_high - st.or_low
        if width <= 0:
            return 0.0
        if price >= st.or_high or price <= st.or_low:
            return 1.0
        d = min(st.or_high - price, price - st.or_low)
        return max(0.0, min(1.0, 1 - d / (width / 2)))

    def exit_reason(self, position, bar: Bar, ctx: StrategyContext) -> Optional[str]:
        vwap = ctx.vwap(bar.code)
        if vwap is None:
            return None
        buf = float(self.params["vwap_exit_buffer_pct"]) / 100
        if position.side is Side.LONG and bar.close < vwap * (1 - buf):
            return "收盤跌破 VWAP"
        if position.side is Side.SHORT and bar.close > vwap * (1 + buf):
            return "收盤站回 VWAP"
        return None

    def state(self, code: str) -> Dict[str, Any]:
        st = self._states.get(code)
        if st is None:
            return {}
        return {"or_high": st.or_high, "or_low": st.or_low, "or_done": st.or_done,
                "history_ready": st.history_ready, "entries": st.entries}

    def history_warmup_due(self, now: datetime) -> bool:
        return now >= self._or_window(now.date())[1]

    def history_window(self, day):
        return self._or_window(day)

    def history_missing(self, code: str) -> bool:
        st = self._states.get(code)
        return st is None or st.or_high is None or not st.history_ready

    def restore_history(self, bars_by_code, accepted_entries_by_code, history_ready_codes=None) -> None:
        """恢復開盤區間、量能回看窗與進場次數；只更新狀態，不回放訊號。"""
        for code, bars in bars_by_code.items():
            st = _CodeState(int(self.params["vol_lookback"]))
            self._states[code] = st
            st.entries = int(accepted_entries_by_code.get(code, 0))
            if not bars:
                st.history_ready = history_ready_codes is not None and code in history_ready_codes
                continue
            or_start, or_end = self._or_window(bars[0].start.date())
            for bar in sorted(bars, key=lambda b: b.start):
                if bar.start < or_start:
                    continue
                if bar.start < or_end:
                    st.or_high = bar.high if st.or_high is None else max(st.or_high, bar.high)
                    st.or_low = bar.low if st.or_low is None else min(st.or_low, bar.low)
                    st.vols.append(bar.volume)
                elif st.or_high is not None:
                    st.or_done = True
                    st.vols.append(bar.volume)
            st.history_ready = history_ready_codes is not None and code in history_ready_codes
