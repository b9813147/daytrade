"""策略引擎：管理策略與「監控 → 接近條件 → 訊號 → 持倉」漏斗。"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Dict, List, Optional, Tuple, Type

from ..config import StrategyConfig
from ..core.models import Bar, Signal
from .base import Strategy, StrategyContext
from .orb_vwap import OrbVwapStrategy

REGISTRY: Dict[str, Type[Strategy]] = {
    OrbVwapStrategy.name: OrbVwapStrategy,
}


def build_strategies(configs: List[StrategyConfig]) -> List[Strategy]:
    out = []
    for c in configs:
        cls = REGISTRY.get(c.name)
        if cls is None:
            raise ValueError(f"不認得的策略 {c.name}，可用：{', '.join(REGISTRY)}")
        out.append(cls(c.params, enabled=c.enabled))
    return out


@dataclass
class BarResult:
    signals: List[Signal] = field(default_factory=list)
    exits: List[Tuple[str, str]] = field(default_factory=list)      # (code, 出場原因)
    stop_moves: List[Tuple[str, float]] = field(default_factory=list)  # (code, 新停損價)


class StrategyEngine:
    def __init__(self, strategies: List[Strategy], near_threshold: float = 0.8):
        self.strategies = strategies
        self.near_threshold = near_threshold
        self.signals_today: List[Signal] = []

    def reset_day(self) -> None:
        self.signals_today.clear()
        for s in self.strategies:
            s.reset_day()

    def get(self, name: str) -> Optional[Strategy]:
        return next((s for s in self.strategies if s.name == name), None)

    def on_bar(self, bar: Bar, ctx: StrategyContext, position=None) -> BarResult:
        res = BarResult()
        for s in self.strategies:
            has_pos = position is not None
            sig = s.on_bar(bar, ctx, has_pos)          # 停用的策略也要更新狀態，重新啟用時才正確
            if sig is not None:
                if s.enabled and not has_pos and not res.signals:
                    res.signals.append(sig)
                    self.signals_today.append(sig)
                else:
                    s.on_signal_result(sig, False)
            if has_pos and s.enabled and position.strategy == s.name:
                reason = s.exit_reason(position, bar, ctx)
                if reason:
                    res.exits.append((bar.code, reason))
                new_stop = s.adjust_stop(position, bar, ctx)
                if new_stop is not None:
                    res.stop_moves.append((bar.code, new_stop))
        return res

    def signal_result(self, signal: Signal, accepted: bool) -> None:
        s = self.get(signal.strategy)
        if s is not None:
            s.on_signal_result(signal, accepted)

    def history_warmup_due(self, now: datetime) -> bool:
        return any(s.history_warmup_due(now) for s in self.strategies)

    def history_window(self, day: date):
        return next((window for s in self.strategies if (window := s.history_window(day)) is not None), None)

    def missing_history_codes(self, codes: List[str]) -> List[str]:
        return [code for code in codes if any(s.history_missing(code) for s in self.strategies)]

    def restore_history(self, bars_by_code: Dict[str, List[Bar]],
                        accepted_entries_by_strategy: Dict[str, Dict[str, int]],
                        history_ready_codes: Optional[set] = None) -> None:
        for strategy in self.strategies:
            strategy.restore_history(bars_by_code, accepted_entries_by_strategy.get(strategy.name, {}),
                                     history_ready_codes)

    def restore_signals(self, signals: List[Signal]) -> None:
        self.signals_today = list(signals)

    def funnel(self, codes: List[str], prices: Dict[str, Optional[float]], ctx: StrategyContext,
               positions: int) -> Dict:
        near: List[Dict] = []
        for code in codes:
            best = max((s.progress(code, prices.get(code), ctx) for s in self.strategies if s.enabled), default=0.0)
            if best >= self.near_threshold:
                near.append({"code": code, "progress": round(best, 2)})
        return {
            "monitored": len(codes),
            "near": len(near),
            "near_codes": near,
            "signals": len(self.signals_today),
            "positions": positions,
        }
