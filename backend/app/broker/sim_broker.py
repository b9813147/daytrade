"""模擬券商：在本機撮合，給重播、測試與故障演練使用，不連任何外部服務。

撮合規則（刻意偏保守）：
- 買進限價：價格 >= 賣一（或之後成交價 <= 限價）才成交，成交在限價或賣一。
- 市價／範圍市價：以對手價再滑價 slippage_ticks 檔成交。
- 一次全部成交。
"""
from __future__ import annotations

import itertools
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from ..core.models import (Action, BrokerPosition, ContractSpec, MarginInfo, OrderStatus, PriceType, Quote,
                           Side, Tick)
from ..core.prices import add_ticks
from .base import Broker, BrokerError, BrokerRejected, FillEvent, OrderRequest, OrderSnapshot, OrderUpdate


@dataclass
class _SimOrder:
    req: OrderRequest
    status: OrderStatus = OrderStatus.WORKING
    filled: int = 0
    fills: List[tuple] = field(default_factory=list)
    price: Optional[float] = None


class SimBroker(Broker):
    name = "sim"
    margin_is_local = True

    def __init__(self, specs: Dict[str, ContractSpec], clock, capital: float = 1_000_000,
                 slippage_ticks: int = 1, margin_rate: float = 1.0):
        super().__init__()
        self.specs = dict(specs)
        self.clock = clock
        self.capital = capital
        self.slippage_ticks = slippage_ticks
        self.margin_rate = margin_rate
        self._ids = itertools.count(1)
        self.orders: Dict[str, _SimOrder] = {}
        self.net: Dict[str, int] = {}          # 正數 = 多單張數，負數 = 空單
        self.avg: Dict[str, float] = {}
        self.realized = 0.0
        self.last: Dict[str, float] = {}
        self.quotes: Dict[str, Quote] = {}
        self.connected = False
        # 故障演練開關
        self.reject_next: Optional[str] = None     # 下一筆委託直接被拒（訊息）
        self.drop_ack_next = False                 # 下一筆委託送出但不回報（模擬回報遺失）
        self.raise_next = False                    # 下一筆委託逾時（不確定有沒有送出）
        self.place_calls = 0

    # ---- 連線 ----
    def connect(self) -> None:
        self.connected = True

    def close(self) -> None:
        self.connected = False

    def contract(self, code: str) -> ContractSpec:
        if code not in self.specs:
            raise KeyError(f"找不到股票 {code}")
        return self.specs[code]

    def subscribe(self, codes: List[str], underlyings: List[str]) -> None:
        return None

    # ---- 行情驅動 ----
    def feed_tick(self, tick: Tick, emit: bool = True) -> None:
        if not tick.simtrade:
            self.last[tick.code] = tick.price
            q = Quote(tick.code, tick.ts, bid=tick.price, ask=add_ticks(tick.price, 1), bid_volume=10, ask_volume=10)
            self.quotes[tick.code] = q
        if emit:
            self.listener.on_tick(tick)
            if not tick.simtrade:
                self.listener.on_quote(self.quotes[tick.code])
        if not tick.simtrade:
            self._match_resting(tick.code, tick.price)

    def feed_quote(self, quote: Quote, emit: bool = True) -> None:
        self.quotes[quote.code] = quote
        if emit:
            self.listener.on_quote(quote)
        self._match_resting(quote.code, None)

    def disconnect(self, reason: str = "模擬斷線") -> None:
        self.listener.on_disconnect(reason)

    # ---- 委託 ----
    def place_order(self, req: OrderRequest) -> str:
        self.place_calls += 1
        if self.raise_next:
            self.raise_next = False
            raise BrokerError("模擬逾時")
        if self.reject_next is not None:
            msg, self.reject_next = self.reject_next, None
            raise BrokerRejected(msg)
        if req.code not in self.specs:
            raise BrokerRejected(f"找不到股票 {req.code}")
        broker_id = f"S{next(self._ids):06d}"
        o = _SimOrder(req=req, price=req.price)
        self.orders[broker_id] = o
        if self.drop_ack_next:
            self.drop_ack_next = False
            self._try_fill(broker_id, o, emit=False)
            return broker_id
        self.listener.on_order_update(OrderUpdate(broker_id, OrderStatus.WORKING, self.clock.now(), op="New"))
        self._try_fill(broker_id, o)
        return broker_id

    def cancel_order(self, broker_id: str) -> None:
        o = self.orders.get(broker_id)
        if o is None:
            raise BrokerRejected("找不到委託")
        if o.status.is_terminal:
            return
        o.status = OrderStatus.CANCELLED
        self.listener.on_order_update(OrderUpdate(broker_id, OrderStatus.CANCELLED, self.clock.now(), op="Cancel"))

    def update_price(self, broker_id: str, price: float) -> None:
        o = self.orders.get(broker_id)
        if o is None or o.status.is_terminal:
            raise BrokerRejected("委託已結束，無法改價")
        o.price = price
        self.listener.on_order_update(OrderUpdate(broker_id, o.status, self.clock.now(), op="UpdatePrice",
                                                  price=price))
        self._try_fill(broker_id, o)

    def query_order(self, broker_id: str) -> OrderSnapshot:
        o = self.orders.get(broker_id)
        if o is None:
            raise BrokerError("找不到委託")
        avg = (sum(q * p for q, p in o.fills) / o.filled) if o.filled else None
        return OrderSnapshot(o.status, o.filled, avg)

    # ---- 撮合 ----
    def _match_resting(self, code: str, trade_price: Optional[float]) -> None:
        for bid, o in list(self.orders.items()):
            if o.req.code != code or o.status.is_terminal:
                continue
            self._try_fill(bid, o, trade_price=trade_price)

    def _try_fill(self, broker_id: str, o: _SimOrder, trade_price: Optional[float] = None, emit: bool = True) -> None:
        q = self.quotes.get(o.req.code)
        if q is None:
            return
        buy = o.req.action is Action.BUY
        fill_price: Optional[float] = None
        if o.req.price_type in (PriceType.MKT, PriceType.MKP):
            base = q.ask if buy else q.bid
            fill_price = add_ticks(base, self.slippage_ticks if buy else -self.slippage_ticks)
        else:
            limit = o.price
            if buy and q.ask <= limit:
                fill_price = q.ask
            elif not buy and q.bid >= limit:
                fill_price = q.bid
            elif trade_price is not None and ((buy and trade_price <= limit) or (not buy and trade_price >= limit)):
                fill_price = limit
        if fill_price is None:
            if o.req.price_type is not PriceType.LMT:   # 市價 IOC：沒成交就取消
                o.status = OrderStatus.CANCELLED
                if emit:
                    self.listener.on_order_update(OrderUpdate(broker_id, o.status, self.clock.now(), "IOC 未成交"))
            return
        qty = o.req.qty - o.filled
        o.filled += qty
        o.fills.append((qty, fill_price))
        o.status = OrderStatus.FILLED
        self._apply_position(o.req.code, o.req.action, qty, fill_price)
        if emit:
            now = self.clock.now()
            self.listener.on_fill(FillEvent(broker_id, o.req.code, o.req.action, qty, fill_price, now))
            self.listener.on_order_update(OrderUpdate(broker_id, OrderStatus.FILLED, now, op="Deal"))

    def _apply_position(self, code: str, action: Action, qty: int, price: float) -> None:
        mult = self.specs[code].multiplier
        cur = self.net.get(code, 0)
        delta = qty * action.sign
        if cur == 0 or (cur > 0) == (delta > 0):
            total = abs(cur) + qty
            self.avg[code] = (self.avg.get(code, 0.0) * abs(cur) + price * qty) / total
            self.net[code] = cur + delta
            return
        closing = min(abs(cur), qty)
        direction = 1 if cur > 0 else -1
        self.realized += (price - self.avg[code]) * closing * direction * mult
        new = cur + delta
        self.net[code] = new
        if new == 0:
            self.avg.pop(code, None)
        elif (new > 0) != (cur > 0):
            self.avg[code] = price

    def inject_external_fill(self, code: str, action: Action, qty: int, price: float) -> None:
        """模擬你用手機 App 手動下的單：券商有成交，但不是本系統送的。"""
        self._apply_position(code, action, qty, price)
        self.listener.on_fill(FillEvent(f"EXT{next(self._ids):06d}", code, action, qty, price, self.clock.now()))

    def restore_fill(self, code: str, action: Action, qty: int, price: float) -> None:
        """從本機持久化成交還原帳務，不發送事件也不執行新的撮合。"""
        if code not in self.specs:
            self.specs[code] = ContractSpec(code)
        self._apply_position(code, action, qty, price)

    def restore_next_order_id(self, next_id: int) -> None:
        self._ids = itertools.count(max(1, next_id))

    # ---- 帳務 ----
    def positions(self) -> List[BrokerPosition]:
        out = []
        for code, n in self.net.items():
            if n == 0:
                continue
            out.append(BrokerPosition(code, Side.LONG if n > 0 else Side.SHORT, abs(n), self.avg[code],
                                      self.last.get(code, self.avg[code])))
        return out

    def margin(self) -> MarginInfo:
        used = sum(abs(n) * self.last.get(c, self.avg.get(c, 0.0)) * self.specs[c].multiplier * self.margin_rate
                   for c, n in self.net.items())
        equity = self.capital + self.realized
        return MarginInfo(equity=equity, available=equity - used, initial_margin=used)
