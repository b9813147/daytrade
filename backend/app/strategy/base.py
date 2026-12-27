"""策略介面。回測與實盤共用同一份策略程式，差別只在 StrategyContext 的資料來源。

新增策略：繼承 Strategy，實作 on_bar / progress / exit_reason，再到 registry.py 註冊。
"""
from __future__ import annotations

from datetime import date, datetime
from typing import Any, Dict, List, Optional

from ..core.models import Bar, ContractSpec, Signal


class StrategyContext:
    """策略能看到的資料。實盤由行情模組提供，回測由回測引擎提供。"""

    def now(self) -> datetime:
        raise NotImplementedError

    def bars(self, code: str) -> List[Bar]:
        raise NotImplementedError

    def vwap(self, code: str) -> Optional[float]:
        raise NotImplementedError

    def spec(self, code: str) -> ContractSpec:
        raise NotImplementedError


class Strategy:
    name = "base"
    label = "基底策略"
    defaults: Dict[str, Any] = {}

    def __init__(self, params: Optional[Dict[str, Any]] = None, enabled: bool = True):
        unknown = set(params or {}) - set(self.defaults)
        if unknown:
            raise ValueError(f"策略 {self.name} 不認得參數：{', '.join(sorted(unknown))}")
        self.params: Dict[str, Any] = {**self.defaults, **(params or {})}
        self.enabled = enabled

    def reset_day(self) -> None:
        """每天開盤前呼叫，清掉前一天的狀態。"""

    def on_bar(self, bar: Bar, ctx: StrategyContext, has_position: bool) -> Optional[Signal]:
        """每根完成的 K 棒都會呼叫（有持倉時也會，用來更新內部狀態）；沒有持倉時才可回傳進場訊號。"""
        raise NotImplementedError

    def on_signal_result(self, signal: Signal, accepted: bool) -> None:
        """訊號被風控核准或拒絕後通知策略（例如被拒時把進場次數還回去）。"""

    def progress(self, code: str, price: Optional[float], ctx: StrategyContext) -> float:
        """進場條件達成度 0~1，用來顯示「接近條件」。"""
        return 0.0

    def exit_reason(self, position, bar: Bar, ctx: StrategyContext) -> Optional[str]:
        """策略本身的出場條件（停損停利由系統統一處理）。回傳出場原因或 None。"""
        return None

    def adjust_stop(self, position, bar: Bar, ctx: StrategyContext) -> Optional[float]:
        """收棒後調整持倉停損（例如保本移停）。回傳新的停損價，不調整回傳 None。
        position 需要有 side、avg_price、stop。新停損只會往有利方向移動，由策略自己保證。"""
        return None

    def state(self, code: str) -> Dict[str, Any]:
        """給前端顯示的內部狀態，例如開盤區間。"""
        return {}

    def history_warmup_due(self, now: datetime) -> bool:
        return False

    def history_window(self, day: date):
        return None

    def history_missing(self, code: str) -> bool:
        return False

    def restore_history(self, bars_by_code: Dict[str, List[Bar]], accepted_entries_by_code: Dict[str, int],
                        history_ready_codes: Optional[set] = None) -> None:
        """從已完成的歷史 K 棒恢復策略狀態，不產生回溯訊號。"""

    def describe(self) -> Dict[str, Any]:
        return {"name": self.name, "label": self.label, "enabled": self.enabled, "params": dict(self.params)}
