"""下單執行：送單、處理回報、逾時查詢、改價、分段強制平倉。

原則：
- 每張委託有唯一本地 ID；送出逾時不重送，先查詢。
- 進場用限價（對手價），沒成交就刪單，不追價。
- 出場依時間逐步加大積極度：對手價 → 再靠幾檔 → 市價／範圍市價。
- 每個持倉同時最多一張出場委託。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from ..broker.base import (Broker, BrokerAuthorizationError, BrokerError, BrokerRejected, FillEvent,
                           OrderRequest, OrderUpdate)
from ..config import CostConfig, RiskConfig, TradingConfig
from ..core.clock import Clock
from ..core.events import EventBus
from ..core.models import Action, ContractSpec, OrderStatus, PriceType, Signal
from ..core.prices import add_ticks, round_to_tick
from ..db.store import Store
from ..notify.notifier import Notifier
from ..position.book import ClosedTrade, Position, PositionBook, leg_fee_tax
from ..risk.manager import RiskManager
from .orders import InvalidTransition, Order, Purpose, new_local_id

log = logging.getLogger(__name__)

CallFn = Callable[..., Awaitable[Any]]


@dataclass
class OrderMeta:
    strategy: str = ""
    signal_id: Optional[str] = None
    stop: Optional[float] = None
    target: Optional[float] = None
    exit_reason: str = ""


class ExecutionService:
    def __init__(self, broker: Broker, clock: Clock, risk: RiskManager, book: PositionBook, store: Store,
                 bus: EventBus, notifier: Notifier, trading: TradingConfig, risk_cfg: RiskConfig,
                 costs: CostConfig, call: CallFn, best_prices: Callable[[str], Tuple[Optional[float], Optional[float]]],
                 specs: Dict[str, ContractSpec]):
        self.broker = broker
        self.clock = clock
        self.risk = risk
        self.book = book
        self.store = store
        self.bus = bus
        self.notifier = notifier
        self.trading = trading
        self.risk_cfg = risk_cfg
        self.costs = costs
        self.call = call
        self.best_prices = best_prices
        self.specs = specs
        self.orders: Dict[str, Order] = {}
        self.meta: Dict[str, OrderMeta] = {}
        self.by_broker: Dict[str, str] = {}
        self._orphans: Dict[str, List[Tuple[datetime, object]]] = {}
        self._replace: Dict[str, Purpose] = {}         # 刪單成功後要改送市價的委託
        self._failed_exit_positions: set[Tuple[str, datetime]] = set()
        self._flatten_retried: set[Tuple[str, datetime]] = set()   # 收盤前強制平倉已經重試過的持倉
        self.flatten_stage = 0                                     # 今天收盤前強制平倉進行到第幾段（換日歸零）
        self.orders_enabled = True
        self.on_closed: Optional[Callable[[ClosedTrade, Purpose], Awaitable[None]]] = None

    # ---- 查詢 ----
    def working(self, code: Optional[str] = None, entry: Optional[bool] = None) -> List[Order]:
        out = []
        for o in self.orders.values():
            if not o.status.is_open:
                continue
            if code is not None and o.code != code:
                continue
            if entry is not None and (o.purpose is Purpose.ENTRY) != entry:
                continue
            out.append(o)
        return out

    def has_working_entry(self, code: str) -> bool:
        return bool(self.working(code, entry=True))

    def working_exit(self, code: str) -> Optional[Order]:
        w = self.working(code, entry=False)
        return w[0] if w else None

    def _remember_failed_exit(self, order: Order) -> None:
        if not order.purpose.is_exit:
            return
        pos = self.book.get(order.code)
        if pos is not None:
            self._failed_exit_positions.add((pos.code, pos.opened_at))

    async def _reject(self, order: Order, reason: str, block_key: str = "broker_rejected",
                      message: Optional[str] = None) -> None:
        self._transition(order, OrderStatus.FAILED, f"券商拒絕：{reason}")
        self._persist(order)
        self._remember_failed_exit(order)
        first = block_key not in self.risk.blocks
        self.risk.block(block_key, f"{order.code} {order.purpose.label}委託被拒：{reason}")
        text = message or f"{order.code} {order.purpose.label}委託被拒：{reason}；系統已暫停新進場，不自動重送"
        pos = self.book.get(order.code) if order.purpose.is_exit else None
        final = False
        if pos is not None:
            final = (pos.code, pos.opened_at) in self._flatten_retried or self.flatten_stage >= 3
            text += "。不會再試，請立刻手動平倉" if final else "；收盤前強制平倉時會再試一次"
        await (self.notifier.urgent if first or final else self.notifier.warning)(text)

    def today_orders(self) -> List[Dict]:
        return [o.to_dict() for o in sorted(self.orders.values(), key=lambda o: o.created_at, reverse=True)]

    # ---- 共用 ----
    def _persist(self, order: Order) -> None:
        self.store.upsert_order(order.to_dict())
        self.bus.publish("order", order.to_dict(), message=f"{order.purpose.label} {order.code} {order.status.value}",
                         keep=False)

    def _transition(self, order: Order, status: OrderStatus, note: str = "") -> None:
        try:
            order.transition(status, self.clock.now(), note)
        except InvalidTransition as exc:
            log.warning("%s", exc)
            self.store.log(self.clock.now(), "warning", "execution", str(exc))

    def _clamp(self, code: str, price: float) -> float:
        spec = self.specs.get(code)
        if spec and spec.limit_up > 0:
            price = min(price, spec.limit_up)
        if spec and spec.limit_down > 0:
            price = max(price, spec.limit_down)
        return price

    def _counter_price(self, code: str, action: Action, extra_ticks: int = 0) -> Optional[float]:
        bid, ask = self.best_prices(code)
        if action is Action.BUY:
            if ask is None:
                return None
            return self._clamp(code, add_ticks(ask, extra_ticks))
        if bid is None:
            return None
        return self._clamp(code, add_ticks(bid, -extra_ticks))

    # ---- 送單 ----
    async def submit(self, order: Order, meta: Optional[OrderMeta] = None) -> Order:
        now = self.clock.now()
        self.orders[order.local_id] = order
        self.meta[order.local_id] = meta or OrderMeta()
        if not self.risk.record_order(now):
            self._transition(order, OrderStatus.FAILED, "1 分鐘內委託過多，系統停止")
            self._persist(order)
            await self.notifier.urgent("1 分鐘內委託次數超過上限，系統已停止交易，請檢查程式")
            return order
        self._transition(order, OrderStatus.SENT)
        order.sent_at = now
        self._persist(order)
        req = OrderRequest(order.local_id, order.code, order.action, order.qty, order.price, order.price_type,
                           daytrade_short=order.purpose is Purpose.ENTRY and order.action is Action.SELL)
        try:
            broker_id = await self.call(self.broker.place_order, req)
        except BrokerAuthorizationError as exc:
            await self._reject(
                order,
                str(exc),
                block_key="broker_authorization",
                message="券商拒絕委託：API 下單文件尚未完成簽署；系統已暫停新進場。",
            )
            return order
        except BrokerRejected as exc:
            await self._reject(order, str(exc))
            return order
        except BrokerError as exc:
            order.note = f"送出結果不明：{exc}；不重送，等待回報或查詢"
            self._persist(order)
            log.warning("%s %s", order.local_id, order.note)
            return order
        order.broker_id = broker_id
        self.by_broker[broker_id] = order.local_id
        self._persist(order)
        for _, evt in self._orphans.pop(broker_id, []):     # 回報比送單結果先到
            await self._dispatch(evt)
        return order

    async def enter(self, signal: Signal, qty: int) -> Optional[Order]:
        action = Action.to_open(signal.side)
        price = self._counter_price(signal.code, action)
        if price is None:
            return None
        order = Order(new_local_id(self.clock.now()), signal.code, action, qty, price, PriceType.LMT,
                      Purpose.ENTRY, self.clock.now(), signal_id=signal.id)
        return await self.submit(order, OrderMeta(signal.strategy, signal.id, signal.stop, signal.target))

    async def exit_position(self, pos: Position, purpose: Purpose, reason: str, extra_ticks: int = 0,
                            market: bool = False) -> Optional[Order]:
        failed_key = (pos.code, pos.opened_at)
        if purpose in (Purpose.MANUAL, Purpose.EMERGENCY):
            self._failed_exit_positions.discard(failed_key)  # 使用者明確要求時才重試
        elif failed_key in self._failed_exit_positions:
            # 被拒後不自動重送；只有收盤前強制平倉可以再試一次，避免部位留過收盤
            if purpose is not Purpose.FLATTEN or failed_key in self._flatten_retried:
                return None
            self._flatten_retried.add(failed_key)
            self._failed_exit_positions.discard(failed_key)
        if not self.orders_enabled:
            await self.notifier.urgent(f"{pos.code} 需要出場（{reason}），但自動下單未開啟，請手動平倉")
            return None
        for o in self.working(pos.code, entry=True):          # 有掛著的進場單先刪
            await self._cancel(o)
        existing = self.working_exit(pos.code)
        if existing is not None:
            if market and existing.price_type is PriceType.LMT:
                self._replace[existing.local_id] = purpose
                await self._cancel(existing)
            elif not market and extra_ticks > 0:
                await self._reprice(existing, extra_ticks)
            return existing
        action = Action.to_close(pos.side)
        if market:
            ptype = PriceType.MKT                               # 股票沒有範圍市價
            price = None
        else:
            ptype = PriceType.LMT
            price = self._counter_price(pos.code, action, extra_ticks)
            if price is None:
                return None
        order = Order(new_local_id(self.clock.now()), pos.code, action, pos.qty, price, ptype, purpose,
                      self.clock.now(), signal_id=pos.signal_id)
        return await self.submit(order, OrderMeta(pos.strategy, pos.signal_id, exit_reason=reason))

    async def _cancel(self, order: Order) -> None:
        if order.broker_id is None or not order.status.is_open:
            return
        try:
            await self.call(self.broker.cancel_order, order.broker_id)
        except BrokerError as exc:
            log.warning("刪單失敗 %s：%s", order.local_id, exc)

    async def _reprice(self, order: Order, extra_ticks: int) -> None:
        if order.broker_id is None or order.price_type is not PriceType.LMT or not order.status.is_open:
            return
        price = self._counter_price(order.code, order.action, extra_ticks)
        if price is None or price == order.price:
            return
        try:
            await self.call(self.broker.update_price, order.broker_id, price)
            order.price = price
            order.reprice_count += 1
            order.updated_at = self.clock.now()
            order.history.append({"ts": self.clock.now().isoformat(timespec="seconds"), "from": order.status.value,
                                  "to": order.status.value, "note": f"改價 {price}"})
            self._persist(order)
        except BrokerError as exc:
            log.warning("改價失敗 %s：%s", order.local_id, exc)

    async def cancel_entries(self) -> None:
        for o in self.working(entry=True):
            await self._cancel(o)

    # ---- 強制平倉 ----
    async def flatten(self, stage: int, purpose: Purpose = Purpose.FLATTEN, reason: str = "收盤前強制平倉") -> int:
        """stage 1：對手價；2：再靠 2 檔；3：市價。回傳還有幾檔持倉。"""
        if purpose is Purpose.FLATTEN:
            self.flatten_stage = stage
        await self.cancel_entries()
        for pos in self.book.open_positions():
            if stage == 1:
                await self.exit_position(pos, purpose, reason)
            elif stage == 2:
                await self.exit_position(pos, purpose, reason, extra_ticks=2)
            else:
                await self.exit_position(pos, purpose, reason, market=True)
        return len(self.book.open_positions())

    # ---- 回報 ----
    def _buffer(self, broker_id: str, evt) -> None:
        self._orphans.setdefault(broker_id, []).append((self.clock.now(), evt))

    async def _dispatch(self, evt) -> None:
        if isinstance(evt, FillEvent):
            await self.on_fill(evt)
        else:
            await self.on_order_update(evt)

    async def on_order_update(self, upd: OrderUpdate) -> None:
        local = self.by_broker.get(upd.broker_id)
        if local is None:
            self._buffer(upd.broker_id, upd)
            return
        order = self.orders[local]
        if upd.op == "UpdatePrice":
            if upd.price:
                order.price = upd.price
            self._persist(order)
            return
        if upd.status is OrderStatus.WORKING and order.status is OrderStatus.SENT:
            self._transition(order, OrderStatus.WORKING, upd.message)
        elif upd.status is OrderStatus.CANCELLED and order.status.is_open:
            self._transition(order, OrderStatus.CANCELLED, upd.message or "已刪單")
            purpose = self._replace.pop(order.local_id, None)
            if purpose is not None:
                pos = self.book.get(order.code)
                if pos is not None:
                    await self.exit_position(pos, purpose, "改送市價出場", market=True)
        elif upd.status is OrderStatus.FAILED and order.status.is_open:
            await self._reject(order, upd.message or "委託失敗")
            return
        self._persist(order)

    async def on_fill(self, fill: FillEvent) -> None:
        if fill.qty <= 0 or fill.price <= 0:
            log.error("忽略不合理的成交回報：%s", fill)
            return
        local = self.by_broker.get(fill.broker_id)
        if local is None:
            if fill.broker_id.startswith("EXT") or self._looks_external(fill):
                await self._external_fill(fill)
            else:
                self._buffer(fill.broker_id, fill)
            return
        order = self.orders[local]
        meta = self.meta.get(local, OrderMeta())
        try:
            qty = order.apply_fill(fill.qty, fill.price, fill.ts)
        except InvalidTransition:
            qty = fill.qty                           # 刪單後才回來的成交：成交是真的，一定要記
            order.filled_qty += qty
            order.note = "刪單後仍有成交"
        self._persist(order)
        if qty <= 0:
            return
        await self._book_fill(order.code, order.action, qty, fill.price, fill.ts, local, meta, order.purpose)

    def _looks_external(self, fill: FillEvent) -> bool:
        """沒有任何本地委託在等回報時，對不上的成交就是外部成交。"""
        return not any(o.status in (OrderStatus.SENT,) and o.code == fill.code for o in self.orders.values())

    async def _external_fill(self, fill: FillEvent) -> None:
        pos = self.book.get(fill.code)
        if pos is None or Action.to_close(pos.side) is not fill.action:
            # 股票帳戶常有其他買賣（手動、其他程式、賣庫存），只要不是在平本系統的部位就不管
            self.store.insert_fill({"order_id": None, "trade_date": fill.ts.date().isoformat(), "code": fill.code,
                                    "action": fill.action.value, "qty": fill.qty, "price": fill.price,
                                    "ts": fill.ts.isoformat(), "fee": 0, "tax": 0, "external": True})
            log.info("非本系統的成交（不影響當沖部位）：%s %s %s 張 @ %s", fill.code, fill.action.value,
                     fill.qty, fill.price)
            return
        await self.notifier.warning(f"偵測到手動平倉：{fill.code} {fill.action.value} {fill.qty} 張 @ {fill.price}")
        await self._book_fill(fill.code, fill.action, fill.qty, fill.price, fill.ts, None,
                              OrderMeta(exit_reason="外部成交"), Purpose.MANUAL, external=True)

    async def _book_fill(self, code: str, action: Action, qty: int, price: float, ts: datetime,
                         order_id: Optional[str], meta: OrderMeta, purpose: Purpose, external: bool = False) -> None:
        mult = self.book.multiplier(code)
        fee, tax = leg_fee_tax(price, qty, mult, self.costs, action)
        self.store.insert_fill({"order_id": order_id, "trade_date": ts.date().isoformat(), "code": code,
                                "action": action.value, "qty": qty, "price": price, "ts": ts.isoformat(),
                                "fee": round(fee, 2), "tax": round(tax, 2), "external": external})
        had_position = self.book.get(code) is not None
        closed = self.book.apply_fill(code, action, qty, price, ts, meta.strategy, meta.signal_id, meta.stop,
                                      meta.target, meta.exit_reason)
        pos = self.book.get(code)
        if external and pos is not None and not had_position:
            pos.source = "adopted"
            pos.stop = round_to_tick(pos.avg_price * (1 - self.trading.adopt_stop_pct / 100 * pos.side.sign))
        self.bus.publish("fill", {"code": code, "action": action.value, "qty": qty, "price": price,
                                  "order_id": order_id}, message=f"成交 {code} {action.value} {qty} 張 @ {price}")
        if purpose is Purpose.ENTRY and not had_position:
            self.risk.on_entry_filled()
        for t in closed:
            self.store.insert_trade(t.to_dict(ts.date()))
            if self.on_closed is not None:
                await self.on_closed(t, purpose)

    # ---- 定時檢查 ----
    async def watchdog(self) -> None:
        now = self.clock.now()
        for o in list(self.orders.values()):
            if not o.status.is_open:
                continue
            age = (now - (o.sent_at or o.created_at)).total_seconds()
            if o.status is OrderStatus.SENT and age >= self.risk_cfg.order_ack_timeout_s:
                await self._query(o, age)
            elif o.purpose is Purpose.ENTRY and o.status in (OrderStatus.WORKING, OrderStatus.PARTIAL) \
                    and age >= self.trading.entry_timeout_s:
                await self._cancel(o)                       # 進場不追價
            elif o.purpose.is_exit and o.price_type is PriceType.LMT and o.status is OrderStatus.WORKING:
                since = (now - (o.updated_at or o.sent_at or o.created_at)).total_seconds()
                if since >= self.trading.exit_reprice_s:
                    if o.reprice_count < self.trading.exit_max_reprice:
                        await self._reprice(o, o.reprice_count + 1)
                    elif o.local_id not in self._replace:
                        self._replace[o.local_id] = o.purpose
                        await self._cancel(o)
        # 太久對不上的回報視為外部成交
        for broker_id, items in list(self._orphans.items()):
            if broker_id in self.by_broker:
                continue
            if (now - items[0][0]).total_seconds() >= self.risk_cfg.order_ack_timeout_s * 3:
                del self._orphans[broker_id]
                for _, evt in items:
                    if isinstance(evt, FillEvent):
                        await self._external_fill(evt)

    async def _query(self, o: Order, age: float) -> None:
        if o.broker_id is None:
            if age >= self.risk_cfg.order_ack_timeout_s * 3 and "order_unknown" not in self.risk.blocks:
                self.risk.block("order_unknown", f"{o.code} 委託送出結果不明")
                await self.notifier.urgent(f"{o.code} {o.purpose.label}委託送出後沒有回報，系統改為只出不進。"
                                           f"請到券商 App 確認是否有這筆委託")
            return
        try:
            snap = await self.call(self.broker.query_order, o.broker_id)
        except BrokerError as exc:
            log.warning("查詢委託失敗 %s：%s", o.local_id, exc)
            return
        if snap.filled_qty > o.filled_qty and snap.avg_price:
            missing = snap.filled_qty - o.filled_qty
            await self.on_fill(FillEvent(o.broker_id, o.code, o.action, missing, snap.avg_price, self.clock.now()))
        if snap.status in (OrderStatus.WORKING,) and o.status is OrderStatus.SENT:
            self._transition(o, OrderStatus.WORKING, "查詢確認委託中")
        elif snap.status in (OrderStatus.CANCELLED, OrderStatus.FAILED) and o.status.is_open:
            self._transition(o, snap.status, snap.message or "查詢結果")
        self._persist(o)
