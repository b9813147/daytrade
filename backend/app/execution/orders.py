"""委託與狀態機。委託狀態只能依規定的方向變化，非法變化會被拒絕並記錄。"""
from __future__ import annotations

import itertools
from dataclasses import dataclass, field
from datetime import date, datetime
from enum import Enum
from typing import Any, Dict, List, Optional

from ..core.models import Action, OrderStatus, PriceType

S = OrderStatus
ALLOWED = {
    S.PENDING: {S.SENT, S.FAILED, S.CANCELLED},
    # 回報可能亂序：成交回報有時比「委託成功」先到
    S.SENT: {S.WORKING, S.PARTIAL, S.FILLED, S.FAILED, S.CANCELLED},
    S.WORKING: {S.PARTIAL, S.FILLED, S.CANCELLED, S.FAILED},
    S.PARTIAL: {S.PARTIAL, S.FILLED, S.CANCELLED},
    S.FILLED: set(),
    S.CANCELLED: set(),
    S.FAILED: set(),
}


class InvalidTransition(Exception):
    pass


class Purpose(str, Enum):
    ENTRY = "entry"              # 進場
    STOP = "stop"                # 停損
    TARGET = "target"            # 停利
    SIGNAL_EXIT = "signal_exit"  # 策略出場
    FLATTEN = "flatten"          # 收盤前強制平倉
    MANUAL = "manual"            # 手動平倉
    EMERGENCY = "emergency"      # 緊急停止
    RISK = "risk"                # 風控觸發平倉

    @property
    def is_exit(self) -> bool:
        return self is not Purpose.ENTRY

    @property
    def label(self) -> str:
        return {"entry": "進場", "stop": "停損", "target": "停利", "signal_exit": "策略出場",
                "flatten": "強制平倉", "manual": "手動平倉", "emergency": "緊急停止", "risk": "風控平倉"}[self.value]


_counter = itertools.count(1)


def new_local_id(now: datetime) -> str:
    return f"L{now:%Y%m%d%H%M%S}-{next(_counter):04d}"


@dataclass
class Order:
    local_id: str
    code: str
    action: Action
    qty: int
    price: Optional[float]
    price_type: PriceType
    purpose: Purpose
    created_at: datetime
    signal_id: Optional[str] = None
    status: OrderStatus = OrderStatus.PENDING
    broker_id: Optional[str] = None
    filled_qty: int = 0
    avg_fill_price: Optional[float] = None
    updated_at: Optional[datetime] = None
    sent_at: Optional[datetime] = None
    note: str = ""
    reprice_count: int = 0
    query_pending: bool = False
    history: List[Dict[str, Any]] = field(default_factory=list)

    @property
    def remaining(self) -> int:
        return self.qty - self.filled_qty

    def transition(self, new: OrderStatus, ts: datetime, note: str = "") -> None:
        if new is self.status and new is not OrderStatus.PARTIAL:
            return
        if new not in ALLOWED[self.status]:
            raise InvalidTransition(f"{self.local_id}: {self.status.value} → {new.value} 不允許")
        self.history.append({"ts": ts.isoformat(timespec="seconds"), "from": self.status.value,
                             "to": new.value, "note": note})
        self.status = new
        self.updated_at = ts
        if note:
            self.note = note

    def apply_fill(self, qty: int, price: float, ts: datetime) -> int:
        """套用成交，回傳實際計入的張數（超過剩餘量的部分不計，避免重複回報造成錯帳）。"""
        qty = min(qty, self.remaining)
        if qty <= 0:
            return 0
        prev = self.filled_qty
        self.filled_qty += qty
        self.avg_fill_price = ((self.avg_fill_price or 0.0) * prev + price * qty) / self.filled_qty
        self.transition(OrderStatus.FILLED if self.remaining == 0 else OrderStatus.PARTIAL, ts,
                        f"成交 {qty} 張 @ {price}")
        return qty

    def to_dict(self, trade_date: Optional[date] = None) -> Dict[str, Any]:
        return {
            "local_id": self.local_id, "broker_id": self.broker_id,
            "trade_date": (trade_date or self.created_at.date()).isoformat(), "signal_id": self.signal_id,
            "code": self.code, "action": self.action.value, "qty": self.qty, "price": self.price,
            "price_type": self.price_type.value, "purpose": self.purpose.value, "purpose_label": self.purpose.label,
            "status": self.status.value, "filled_qty": self.filled_qty, "avg_fill_price": self.avg_fill_price,
            "note": self.note, "created_at": self.created_at.isoformat(timespec="seconds"),
            "updated_at": (self.updated_at or self.created_at).isoformat(timespec="seconds"),
            "history": self.history,
        }
