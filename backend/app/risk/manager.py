"""風控：位於策略與下單之間，逐筆檢查訊號；並管理全域狀態（正常／只出不進／全部平倉／停止）。

規則對應規劃文件的「風控規則表」。盤中只能把參數調得更保守。
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Callable, Deque, Dict, List, Optional

from ..config import RiskConfig
from ..core.models import SystemState


@dataclass
class RiskDecision:
    ok: bool
    reason: str = ""
    qty: int = 0
    rule: str = ""                               # 需要另外統計的原因（funds = 資金不足）


@dataclass
class EntryContext:
    now: datetime
    phase_allows_entry: bool
    open_positions: int
    has_position_in_code: bool
    has_working_entry: bool = False
    slippage_ticks: Optional[int] = None         # 訊號價到目前對手價差幾檔
    best_level_qty: Optional[int] = None         # 對手價那一檔的掛單量
    volume_5m: Optional[int] = None
    margin_usage_pct: Optional[float] = None
    underlying_open: bool = True
    code: str = ""
    side_block: str = ""                         # 這檔這個方向不能當沖的原因（例如不可先賣）
    order_value: Optional[float] = None          # 這筆進場的金額
    available_funds: Optional[float] = None      # 券商可用交易額度


# 盤中只能往這個方向調整（-1 = 數字越小越保守，+1 = 數字越大越保守）
STRICTER = {
    "max_slippage_ticks": -1, "max_qty_per_order": -1, "max_positions_per_code": -1, "max_stops_per_code": -1,
    "min_best_level_qty": +1, "min_volume_5m": +1, "max_open_positions": -1, "max_margin_usage_pct": -1,
    "max_daily_loss_pct": -1, "max_trades_per_day": -1, "max_consecutive_losses": -1, "pause_minutes": +1,
    "stale_quote_seconds": -1, "order_ack_timeout_s": -1, "max_orders_per_minute": -1,
}

# 這些參數填 0 代表關閉（不設限制）
OFF_WHEN_ZERO = ("max_daily_loss_pct", "max_consecutive_losses")


class RiskManager:
    def __init__(self, cfg: RiskConfig, capital: float,
                 on_event: Optional[Callable[[str, str, str], None]] = None):
        self.cfg = cfg
        self.capital = capital
        self._on_event = on_event or (lambda rule, value, action: None)
        self.trade_date: Optional[date] = None
        self.state = SystemState.NORMAL
        self.state_reason = ""
        self.halted_date: Optional[date] = None
        self.blocks: Dict[str, str] = {}               # 只出不進的原因（可同時有好幾個）
        self.paused_until: Optional[datetime] = None
        self.entries_today = 0
        self.consecutive_losses = 0
        self.stops_by_code: Dict[str, int] = {}
        self.realized = 0.0
        self.unrealized = 0.0
        self._order_times: Deque[datetime] = deque()
        self.events: List[Dict] = []

    # ---- 日切 ----
    def reset_day(self, day: date, halted_date: Optional[date] = None) -> None:
        self.trade_date = day
        self.entries_today = 0
        self.consecutive_losses = 0
        self.stops_by_code.clear()
        self.realized = self.unrealized = 0.0
        self.paused_until = None
        self.blocks.clear()
        self._order_times.clear()
        self.halted_date = halted_date
        if halted_date == day:
            self.state, self.state_reason = SystemState.HALTED, "今天已觸發停止，隔天才會恢復"
        else:
            self.state, self.state_reason = SystemState.NORMAL, ""

    # ---- 狀態 ----
    def _event(self, rule: str, value, action: str) -> None:
        self.events.append({"rule": rule, "value": str(value), "action": action})
        self._on_event(rule, str(value), action)

    def block(self, key: str, reason: str) -> None:
        if key not in self.blocks:
            self.blocks[key] = reason
            self._event(key, reason, "只出不進")

    def unblock(self, key: str) -> None:
        if self.blocks.pop(key, None) is not None:
            self._event(key, "恢復", "解除只出不進")

    def request_flatten(self, reason: str) -> None:
        if self.state in (SystemState.NORMAL, SystemState.EXIT_ONLY):
            self.state, self.state_reason = SystemState.FLATTEN, reason
            self._event("flatten", reason, "全部平倉")

    def halt(self, reason: str, now: datetime, for_day: bool = True) -> None:
        first = self.state is not SystemState.HALTED
        self.state, self.state_reason = SystemState.HALTED, reason
        if for_day:
            self.halted_date = now.date()
        if first:
            self._event("halt", reason, "停止交易")

    def resume_after_safe_rearm(self, reason: str) -> None:
        """解除停止狀態，但保留今天累積的風控計數與封鎖。"""
        self.state, self.state_reason = SystemState.NORMAL, reason
        self.halted_date = None
        self._event("rearm", reason, "恢復交易")

    @property
    def effective_state(self) -> SystemState:
        if self.state is SystemState.NORMAL and self.blocks:
            return SystemState.EXIT_ONLY
        return self.state

    @property
    def can_enter(self) -> bool:
        return self.effective_state is SystemState.NORMAL

    # ---- 逐筆檢查 ----
    def check_entry(self, ctx: EntryContext) -> RiskDecision:
        c = self.cfg
        if not ctx.phase_allows_entry:
            return RiskDecision(False, "目前時段不開新倉")
        if self.effective_state is not SystemState.NORMAL:
            reasons = "、".join(self.blocks.values()) or self.state_reason
            return RiskDecision(False, f"系統狀態 {self.effective_state.value}：{reasons}")
        if self.paused_until and ctx.now < self.paused_until:
            return RiskDecision(False, f"連續虧損暫停到 {self.paused_until:%H:%M}")
        if not ctx.underlying_open:
            return RiskDecision(False, "股票尚未開盤")
        if ctx.side_block:
            return RiskDecision(False, ctx.side_block)
        blocked = self.code_blocked(ctx.code) if ctx.code else None
        if blocked:
            return RiskDecision(False, blocked + "，今天不再交易這檔")
        if ctx.has_position_in_code or ctx.has_working_entry:
            return RiskDecision(False, f"同一標的最多 {c.max_positions_per_code} 筆持倉")
        if ctx.open_positions >= c.max_open_positions:
            return RiskDecision(False, f"同時持倉已達 {c.max_open_positions} 檔")
        if self.entries_today >= c.max_trades_per_day:
            return RiskDecision(False, f"今日進場已達 {c.max_trades_per_day} 筆")
        if ctx.slippage_ticks is not None and ctx.slippage_ticks > c.max_slippage_ticks:
            return RiskDecision(False, f"滑價 {ctx.slippage_ticks} 檔超過上限 {c.max_slippage_ticks} 檔，不追價")
        if ctx.best_level_qty is not None and ctx.best_level_qty < c.min_best_level_qty:
            return RiskDecision(False, f"對手價掛單量 {ctx.best_level_qty} 張低於 {c.min_best_level_qty} 張")
        if ctx.volume_5m is not None and ctx.volume_5m < c.min_volume_5m:
            return RiskDecision(False, f"近 5 分鐘成交量 {ctx.volume_5m} 張低於 {c.min_volume_5m} 張")
        if ctx.margin_usage_pct is not None and ctx.margin_usage_pct >= c.max_margin_usage_pct:
            return RiskDecision(False, f"交易額度使用率 {ctx.margin_usage_pct:.0f}% 已達上限", rule="funds")
        if ctx.order_value is not None and ctx.available_funds is not None and ctx.order_value > ctx.available_funds:
            return RiskDecision(False, f"可用交易額度 {ctx.available_funds:,.0f} 元不夠這筆 {ctx.order_value:,.0f} 元",
                                rule="funds")
        return RiskDecision(True, "通過", qty=c.max_qty_per_order)

    def stops_for(self, code: str) -> int:
        return self.stops_by_code.get(code, 0)

    def code_blocked(self, code: str) -> Optional[str]:
        if self.stops_for(code) >= self.cfg.max_stops_per_code:
            return f"{code} 今日已停損 {self.stops_for(code)} 次"
        return None

    def on_entry_filled(self) -> None:
        self.entries_today += 1
        if self.entries_today >= self.cfg.max_trades_per_day:
            self.block("max_trades", f"今日進場已達 {self.cfg.max_trades_per_day} 筆")

    def on_trade_closed(self, code: str, net: float, was_stop: bool, now: datetime) -> None:
        if was_stop:
            self.stops_by_code[code] = self.stops_by_code.get(code, 0) + 1
            if self.stops_by_code[code] >= self.cfg.max_stops_per_code:
                self._event("max_stops_per_code", code, f"{code} 今天不再交易")
        if net < 0:
            self.consecutive_losses += 1
            if 0 < self.cfg.max_consecutive_losses <= self.consecutive_losses:
                self.paused_until = now + timedelta(minutes=self.cfg.pause_minutes)
                self._event("consecutive_losses", self.consecutive_losses, f"暫停 {self.cfg.pause_minutes} 分鐘")
                self.consecutive_losses = 0
        else:
            self.consecutive_losses = 0

    def update_pnl(self, realized: float, unrealized: float, now: datetime) -> bool:
        """更新損益；觸及單日最大虧損時回傳 True（呼叫端要全部平倉）。"""
        self.realized, self.unrealized = realized, unrealized
        if self.cfg.max_daily_loss_pct <= 0:          # 0 = 不設單日虧損上限
            return False
        limit = self.capital * self.cfg.max_daily_loss_pct / 100.0
        if realized + unrealized <= -limit and self.state is not SystemState.HALTED:
            self.halt(f"單日虧損 {realized + unrealized:,.0f} 元達上限 {limit:,.0f} 元", now)
            return True
        return False

    @property
    def daily_loss_limit(self) -> float:
        return self.capital * self.cfg.max_daily_loss_pct / 100.0

    def record_order(self, now: datetime) -> bool:
        """記錄一筆委託；1 分鐘內超過上限就停止並回傳 False。"""
        self._order_times.append(now)
        while self._order_times and now - self._order_times[0] > timedelta(minutes=1):
            self._order_times.popleft()
        if len(self._order_times) > self.cfg.max_orders_per_minute:
            self.halt(f"1 分鐘內委託 {len(self._order_times)} 筆，超過上限", now)
            return False
        return True

    # ---- 參數修改 ----
    def check_param_change(self, key: str, new_value, intraday: bool) -> Optional[str]:
        """回傳拒絕原因；None 表示可以修改。"""
        if key not in STRICTER:
            return f"不認得的風控參數 {key}"
        old = getattr(self.cfg, key)
        try:
            new = type(old)(new_value)
        except (TypeError, ValueError):
            return f"{key} 的值格式不對"
        if new < 0 or (new == 0 and key not in ("pause_minutes",) + OFF_WHEN_ZERO):
            return f"{key} 必須大於 0"

        def level(v):                                 # 0 = 關閉，等於沒有上限（最寬鬆）
            return float("inf") if key in OFF_WHEN_ZERO and v == 0 else v
        if intraday and (level(new) - level(old)) * STRICTER[key] < 0:
            return "盤中只能把風控調得更保守，不能放寬"
        return None

    def apply_param(self, key: str, new_value) -> None:
        old = getattr(self.cfg, key)
        setattr(self.cfg, key, type(old)(new_value))

    def snapshot(self) -> Dict:
        return {
            "state": self.effective_state.value, "state_reason": self.state_reason,
            "blocks": dict(self.blocks), "paused_until": self.paused_until.isoformat() if self.paused_until else None,
            "entries_today": self.entries_today, "consecutive_losses": self.consecutive_losses,
            "stops_by_code": dict(self.stops_by_code), "realized": round(self.realized),
            "unrealized": round(self.unrealized), "daily_loss_limit": round(self.daily_loss_limit),
        }
