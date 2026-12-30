"""用 Shioaji 模擬行情驅動本機撮合；任何委託操作都只呼叫本機 SimBroker。"""
from __future__ import annotations

from datetime import date
from typing import Dict, List, Optional

from ..core.clock import Clock
from ..core.models import (Action, Bar, BrokerPosition, ContractSpec, MarginInfo, Quote, Tick)
from .base import Broker, BrokerListener, FillEvent, OrderRequest, OrderSnapshot, OrderUpdate
from .sim_broker import SimBroker


class LocalSimulationBroker(Broker, BrokerListener):
    """行情由 data_broker 提供，委託、成交、持倉與帳務完全在本機模擬。"""

    name = "local-sim"
    margin_is_local = True

    def __init__(self, data_broker: Broker, clock: Clock, capital: float = 1_000_000,
                 specs: Optional[Dict[str, ContractSpec]] = None):
        super().__init__()
        self._data_broker = data_broker
        self.local = SimBroker(specs or {}, clock, capital=capital)
        self.local.set_listener(self.listener)
        self._data_broker.set_listener(self)

    @property
    def is_simulation(self) -> bool:
        return True

    def set_listener(self, listener: BrokerListener) -> None:
        super().set_listener(listener)
        self.local.set_listener(listener)
        self._data_broker.set_listener(self)

    def connect(self) -> None:
        self.local.connect()
        try:
            self._data_broker.connect()
        except Exception:
            self.local.close()
            raise

    def close(self) -> None:
        try:
            self._data_broker.close()
        finally:
            self.local.close()

    def contract(self, code: str) -> ContractSpec:
        spec = self._data_broker.contract(code)
        self.local.specs[code] = spec
        return spec

    def refresh_contracts(self) -> None:
        method = getattr(self._data_broker, "refresh_contracts", None)
        if callable(method):
            method()

    def subscribe(self, codes: List[str], underlyings: List[str]) -> None:
        self._data_broker.subscribe(codes, underlyings)

    # These order APIs deliberately never delegate to data_broker.
    def place_order(self, req: OrderRequest) -> str:
        return self.local.place_order(req)

    def cancel_order(self, broker_id: str) -> None:
        self.local.cancel_order(broker_id)

    def update_price(self, broker_id: str, price: float) -> None:
        self.local.update_price(broker_id, price)

    def query_order(self, broker_id: str) -> OrderSnapshot:
        return self.local.query_order(broker_id)

    def positions(self) -> List[BrokerPosition]:
        return self.local.positions()

    def margin(self) -> MarginInfo:
        return self.local.margin()

    def restore_history(self, fills: List[dict], orders: List[dict]) -> None:
        """還原當日的本機成交，並避開重啟前已失效的本機委託編號。"""
        for fill in reversed(fills):  # Store.fills 回傳新到舊，帳務必須由舊到新重播
            if fill.get("external"):
                continue
            self.local.restore_fill(fill["code"], Action(fill["action"]), int(fill["qty"]), float(fill["price"]))
        next_id = 1
        for order in orders:
            broker_id = str(order.get("broker_id") or "")
            if broker_id.startswith("S") and broker_id[1:].isdigit():
                next_id = max(next_id, int(broker_id[1:]) + 1)
        self.local.restore_next_order_id(next_id)

    @property
    def market_data_broker(self) -> Broker:
        """提供行情的券商連線（給回測下載 1 分 K、選股查收盤量用，不會拿來下單）。"""
        return self._data_broker

    def historical_bars(self, code: str, day: date) -> List[Bar]:
        return self._data_broker.historical_bars(code, day)  # type: ignore[attr-defined]

    def usage_remaining_mb(self) -> Optional[float]:
        method = getattr(self._data_broker, "usage_remaining_mb", None)
        return method() if callable(method) else None

    def cert_expiry(self):
        method = getattr(self._data_broker, "cert_expiry", None)
        return method() if callable(method) else None

    # ---- Market-data callbacks ----
    def on_tick(self, tick: Tick) -> None:
        self.local.feed_tick(tick, emit=False)
        self.listener.on_tick(tick)

    def on_quote(self, quote: Quote) -> None:
        self.local.feed_quote(quote, emit=False)
        self.listener.on_quote(quote)

    def on_underlying_tick(self, code: str, ts, price: float) -> None:
        self.listener.on_underlying_tick(code, ts, price)

    # Shioaji trade callbacks are not subscribed in local-simulation mode.
    def on_order_update(self, update: OrderUpdate) -> None:
        return None

    def on_fill(self, fill: FillEvent) -> None:
        return None

    def on_disconnect(self, reason: str) -> None:
        self.listener.on_disconnect(reason)
