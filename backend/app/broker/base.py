"""券商介面。實盤用 ShioajiBroker，回放與測試用 SimBroker，上層程式不需要知道差別。

券商的回呼可能來自別的執行緒，所以 BrokerListener 的實作必須是執行緒安全的
（Trader 會把事件丟進佇列，在主迴圈依序處理）。
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime
from typing import List, Optional

from ..core.models import (Action, BrokerPosition, ContractSpec, MarginInfo, OrderStatus, PriceType, Quote,
                           Tick)


class BrokerError(Exception):
    """券商呼叫失敗，但不確定委託有沒有送出（例如逾時）。不可直接重送，要先查詢。"""


class BrokerRejected(BrokerError):
    """券商明確拒絕這筆委託（確定沒有送出）。"""


class BrokerAuthorizationError(BrokerRejected):
    """券商拒絕下單，原因是帳戶尚未完成必要的 API 簽署或權限設定。"""


@dataclass
class OrderRequest:
    local_id: str
    code: str
    action: Action
    qty: int
    price: Optional[float]
    price_type: PriceType = PriceType.LMT
    daytrade_short: bool = False         # 現股當沖先賣（做空進場）


@dataclass
class OrderUpdate:
    broker_id: str
    status: OrderStatus
    ts: datetime
    message: str = ""
    op: str = ""                 # New / Cancel / UpdatePrice ...
    price: Optional[float] = None


@dataclass
class FillEvent:
    broker_id: str               # 外部委託（例如手機 App 手動下單）也會有，但對不到本地委託
    code: str
    action: Action
    qty: int
    price: float
    ts: datetime


@dataclass
class OrderSnapshot:
    status: OrderStatus
    filled_qty: int = 0
    avg_price: Optional[float] = None
    message: str = ""


class BrokerListener:
    def on_tick(self, tick: Tick) -> None: ...
    def on_quote(self, quote: Quote) -> None: ...
    def on_underlying_tick(self, code: str, ts: datetime, price: float) -> None: ...
    def on_order_update(self, update: OrderUpdate) -> None: ...
    def on_fill(self, fill: FillEvent) -> None: ...
    def on_disconnect(self, reason: str) -> None: ...


class Broker(ABC):
    name = "broker"
    margin_is_local = False              # True：margin() 在本機算，不用連線，下單前可以隨時查最新的

    def __init__(self):
        self.listener: BrokerListener = BrokerListener()

    def set_listener(self, listener: BrokerListener) -> None:
        self.listener = listener

    @abstractmethod
    def connect(self) -> None: ...

    @abstractmethod
    def close(self) -> None: ...

    @abstractmethod
    def contract(self, code: str) -> ContractSpec: ...

    @abstractmethod
    def subscribe(self, codes: List[str], underlyings: List[str]) -> None: ...

    @abstractmethod
    def place_order(self, req: OrderRequest) -> str:
        """送出委託，回傳券商端委託 ID。明確被拒時丟 BrokerRejected，不確定時丟 BrokerError。"""

    @abstractmethod
    def cancel_order(self, broker_id: str) -> None: ...

    @abstractmethod
    def update_price(self, broker_id: str, price: float) -> None: ...

    @abstractmethod
    def query_order(self, broker_id: str) -> OrderSnapshot: ...

    @abstractmethod
    def positions(self) -> List[BrokerPosition]: ...

    @abstractmethod
    def margin(self) -> MarginInfo: ...

    @property
    def is_simulation(self) -> bool:
        return True


def shioaji_data_broker(broker: "Broker") -> Optional["Broker"]:
    """可以查 Shioaji 行情資料（1 分 K 等）的連線。本機模擬委託時用它包著的行情連線；都不是就回傳 None。"""
    if getattr(broker, "name", "") == "shioaji":
        return broker
    md = getattr(broker, "market_data_broker", None)
    return md if getattr(md, "name", "") == "shioaji" else None
