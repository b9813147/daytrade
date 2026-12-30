"""全系統共用的資料型別。

時間一律是「台北時間、不帶時區」的 datetime，跟 Shioaji 回傳的 tick 時間一致。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, Dict, Optional


class Side(str, Enum):
    LONG = "long"
    SHORT = "short"

    @property
    def sign(self) -> int:
        return 1 if self is Side.LONG else -1

    @property
    def opposite(self) -> "Side":
        return Side.SHORT if self is Side.LONG else Side.LONG

    @property
    def label(self) -> str:
        return "多" if self is Side.LONG else "空"


class Action(str, Enum):
    BUY = "buy"
    SELL = "sell"

    @staticmethod
    def to_open(side: Side) -> "Action":
        return Action.BUY if side is Side.LONG else Action.SELL

    @staticmethod
    def to_close(side: Side) -> "Action":
        return Action.SELL if side is Side.LONG else Action.BUY

    @property
    def sign(self) -> int:
        return 1 if self is Action.BUY else -1


class PriceType(str, Enum):
    LMT = "LMT"   # 限價
    MKT = "MKT"   # 市價
    MKP = "MKP"   # 範圍市價


class OrderStatus(str, Enum):
    PENDING = "pending"        # 待送出：風控已核准，尚未送到券商
    SENT = "sent"              # 已送出：等待券商回報
    WORKING = "working"        # 委託中：券商已接受，掛在市場上
    PARTIAL = "partial"        # 部分成交
    FILLED = "filled"          # 全部成交
    CANCELLED = "cancelled"    # 已刪單
    FAILED = "failed"          # 失敗

    @property
    def is_terminal(self) -> bool:
        return self in (OrderStatus.FILLED, OrderStatus.CANCELLED, OrderStatus.FAILED)

    @property
    def is_open(self) -> bool:
        return not self.is_terminal


class SystemState(str, Enum):
    NORMAL = "normal"          # 正常交易
    EXIT_ONLY = "exit_only"    # 只出不進
    FLATTEN = "flatten"        # 全部平倉中
    HALTED = "halted"          # 停止（當天不再交易）


@dataclass
class Tick:
    code: str
    ts: datetime
    price: float
    volume: int
    total_volume: int = 0
    simtrade: bool = False


@dataclass
class Quote:
    """最佳一檔買賣報價。"""
    code: str
    ts: datetime
    bid: float
    ask: float
    bid_volume: int = 0
    ask_volume: int = 0


@dataclass
class Bar:
    code: str
    start: datetime
    open: float
    high: float
    low: float
    close: float
    volume: int
    amount: Optional[float] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "code": self.code, "start": self.start.isoformat(), "open": self.open, "high": self.high,
            "low": self.low, "close": self.close, "volume": self.volume, "amount": self.amount,
        }


@dataclass
class ContractSpec:
    code: str
    name: str = ""
    multiplier: int = 1000           # 每張股數（整股 1000 股）
    reference: float = 0.0           # 參考價
    limit_up: float = 0.0
    limit_down: float = 0.0
    underlying: str = ""             # 保留欄位（股票本身就是標的）
    day_trade: str = "Yes"           # 可否當沖：Yes 可先買後賣也可先賣後買；OnlyBuy 只能先買後賣；No 不可當沖
    update_date: str = ""            # 券商合約資料的日期（YYYY-MM-DD）；空字串 = 來源沒提供

    def to_dict(self) -> Dict[str, Any]:
        return dict(self.__dict__)


@dataclass
class Signal:
    id: str
    ts: datetime
    strategy: str
    code: str
    side: Side
    price: float                     # 產生訊號時的參考價（K 棒收盤）
    stop: float
    target: float
    reason: str = ""
    indicators: Dict[str, Any] = field(default_factory=dict)
    risk_ok: Optional[bool] = None
    risk_reason: str = ""
    alert_only: bool = False         # 過了最後進場時間：只通知，不下單

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id, "ts": self.ts.isoformat(), "strategy": self.strategy, "code": self.code,
            "side": self.side.value, "price": self.price, "stop": self.stop, "target": self.target,
            "reason": self.reason, "indicators": self.indicators, "risk_ok": self.risk_ok,
            "risk_reason": self.risk_reason, "alert_only": self.alert_only,
        }


@dataclass
class BrokerPosition:
    code: str
    side: Side
    qty: int
    avg_price: float
    last_price: float = 0.0
    pnl: float = 0.0


@dataclass
class MarginInfo:
    """帳戶資金。股票帳戶對應券商的「交易額度」：equity = 額度、initial_margin = 已用、available = 可用。"""
    equity: float = 0.0              # 交易額度
    available: float = 0.0           # 可用額度
    initial_margin: float = 0.0      # 已用額度
    risk_indicator: float = 0.0      # 保留欄位

    @property
    def usage_pct(self) -> float:
        if self.equity <= 0:
            return 0.0
        return 100.0 * self.initial_margin / self.equity
