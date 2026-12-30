"""交易主程式：把行情、策略、風控、下單、對帳、排程、通知串在一起。

- 券商回呼（別的執行緒）只把事件丟進佇列，主迴圈依序處理，避免卡住報價。
- step() 每秒執行一次：切換時段、收 K 棒、檢查報價中斷、更新損益、逾時檢查、對帳、心跳。
- 回放模式用同一套程式，只是時鐘與券商換成模擬的。
"""
from __future__ import annotations

import asyncio
import logging
import threading
from datetime import date, datetime, time, timedelta
from typing import Any, Dict, List, Optional, Tuple

from .broker.base import Broker, BrokerError, BrokerListener, FillEvent, OrderUpdate
from .config import Settings
from .core.clock import Clock
from .core.events import EventBus
from .core.models import Bar, BrokerPosition, ContractSpec, MarginInfo, Quote, Side, Signal, SystemState, Tick
from .core.prices import limit_prices, ticks_between
from .db.store import Store
from .execution.executor import ExecutionService
from .execution.orders import Purpose
from .market.feed import MarketFeed
from .notify.notifier import Notifier, Sender
from .position.book import ClosedTrade, PositionBook
from .risk.manager import EntryContext, RiskManager
from .scheduler.calendar import TradingCalendar
from .scheduler.session import Phase, SessionSchedule, _t
from .strategy.base import StrategyContext
from .strategy.engine import StrategyEngine, build_strategies

log = logging.getLogger(__name__)

CLOSING_AUCTION = time(13, 25)          # 收盤集合競價開始
PHASE_ORDER = [Phase.CLOSED, Phase.PREOPEN, Phase.SUBSCRIBE, Phase.FUTURES_OPEN, Phase.STOCK_OPEN, Phase.TRADING,
               Phase.EXIT_ONLY, Phase.FLATTEN_1, Phase.FLATTEN_2, Phase.FLATTEN_3, Phase.VERIFY, Phase.POST]


class _Ctx(StrategyContext):
    def __init__(self, trader: "Trader"):
        self.t = trader

    def now(self) -> datetime:
        return self.t.clock.now()

    def bars(self, code: str) -> List[Bar]:
        return self.t.feed.bars(code)

    def vwap(self, code: str) -> Optional[float]:
        return self.t.feed.vwap(code)

    def spec(self, code: str) -> ContractSpec:
        return self.t.specs[code]


class Trader(BrokerListener):
    def __init__(self, settings: Settings, broker: Broker, clock: Clock, store: Store, calendar: TradingCalendar,
                 sender: Optional[Sender] = None, threaded_broker: bool = True):
        self.settings = settings
        self.broker = broker
        self.clock = clock
        self.store = store
        self.calendar = calendar
        self.threaded = threaded_broker
        self.bus = EventBus(clock)
        self.notifier = Notifier(clock, self.bus, settings.notify, sender,
                                 tag="[模擬] " if broker.is_simulation else "")
        self.schedule = SessionSchedule(settings.schedule)
        self.feed = MarketFeed(stats_start=_t(settings.schedule.stock_open))
        if settings.market.record_ticks:
            self.feed.enable_recording(settings.data_path / "ticks")
        self.risk = RiskManager(settings.risk, settings.trading.capital_twd, on_event=self._risk_event)
        self.book = PositionBook(settings.costs)
        self.engine = StrategyEngine(build_strategies(settings.strategies), settings.market.near_threshold)
        self.specs: Dict[str, ContractSpec] = {}
        self.book.specs = self.specs
        self.exec = ExecutionService(broker, clock, self.risk, self.book, store, self.bus, self.notifier,
                                     settings.trading, settings.risk, settings.costs, self._call,
                                     self.feed.best_prices, self.specs)
        self.exec.on_closed = self._on_trade_closed
        self.exec.orders_enabled = broker.is_simulation or settings.trading.live_orders_enabled
        self.ctx = _Ctx(self)
        self.watch = self._load_watch()
        self.codes = [w.code for w in self.watch]
        self._apply_saved_settings()
        broker.set_listener(self)

        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self._loop_thread: Optional[int] = None
        self.inbox: "asyncio.Queue[Tuple[str, Any]]" = None  # type: ignore[assignment]
        self.trade_date: Optional[date] = None
        self.phase: Optional[Phase] = None
        self.connected = False
        self.ready = False
        self.subscribed = False
        self.margin = MarginInfo()
        self.last_heartbeat: Optional[datetime] = None
        self.last_reconcile: Optional[datetime] = None
        self.last_status_push: Optional[datetime] = None
        self._notes: List[Tuple[str, str]] = []
        self._stale_alerted = False
        self._risk_flatten_at: Optional[datetime] = None
        self._risk_flatten_stage = 0
        self._reconnect_needed = False
        self._last_reconnect: Optional[datetime] = None
        self._risk_purpose = Purpose.RISK
        self._last_preflight: Optional[datetime] = None
        self._history_restore_attempted_date: Optional[date] = None
        self._contracts_day: Optional[date] = None          # 哪一天的商品檔已經確認是當天的
        self._contracts_try: Optional[datetime] = None
        self._contracts_warned = False

    # ================= 監控清單 =================
    # 網頁上編輯的清單存在資料庫（key = watchlist），有存過就以它為準，否則用 settings.yaml。
    def _load_watch(self) -> List["WatchItem"]:
        from .config import WatchItem
        saved = self.store.get_setting("watchlist")
        if saved is None:
            return [w for w in self.settings.watchlist if w.enabled]
        yaml_mult = {w.code: w.multiplier for w in self.settings.watchlist}
        return [WatchItem(str(i["code"]), multiplier=yaml_mult.get(str(i["code"])), note=i.get("note", ""))
                for i in saved]

    def watchlist_state(self) -> Dict[str, Any]:
        saved = self.store.get_setting("watchlist")
        items = saved if saved is not None else [{"code": w.code, "note": w.note} for w in self.watch]
        active = [w.code for w in self.watch]
        return {"items": items, "active": active, "pending": [i["code"] for i in items] != active,
                "source": "app" if saved is not None else "settings.yaml",
                "capital": self.settings.trading.capital_twd}

    def set_watchlist(self, items: List[Dict[str, str]]) -> bool:
        """存下新的監控清單。還沒開始當天的準備（啟動檢查、訂閱）就馬上套用，否則下一個交易日生效。
        回傳是否已經套用。"""
        self.store.set_setting("watchlist", items, self.clock.now())
        idle = (self.phase is Phase.CLOSED or self.phase is None and not self.subscribed) \
            and not self.book.open_positions()
        if idle:
            self.watch = self._load_watch()
            self.codes = [w.code for w in self.watch]
        self.bus.publish("settings", {"watchlist": [i["code"] for i in items]},
                         message="監控清單已更新" + ("" if idle else "，下一個交易日生效"))
        return idle

    # ================= 設定 =================
    def _apply_saved_settings(self) -> None:
        saved = self.store.all_settings()
        for key, value in saved.items():
            if key.startswith("risk."):
                name = key[5:]
                if hasattr(self.settings.risk, name):
                    self.risk.apply_param(name, value)
            elif key.startswith("strategy.") and key.endswith(".enabled"):
                s = self.engine.get(key.split(".")[1])
                if s is not None:
                    s.enabled = bool(value)

    # ================= 券商回呼（任何執行緒）=================
    def _post(self, kind: str, payload: Any) -> None:
        if self.loop is None:
            return
        item = (kind, payload)
        if threading.get_ident() == self._loop_thread:
            self.inbox.put_nowait(item)
        else:
            self.loop.call_soon_threadsafe(self.inbox.put_nowait, item)

    def on_tick(self, tick: Tick) -> None:
        self._post("tick", tick)

    def on_quote(self, quote: Quote) -> None:
        self._post("quote", quote)

    def on_underlying_tick(self, code: str, ts: datetime, price: float) -> None:
        self._post("underlying", (code, ts, price))

    def on_order_update(self, update: OrderUpdate) -> None:
        self._post("order", update)

    def on_fill(self, fill: FillEvent) -> None:
        self._post("fill", fill)

    def on_disconnect(self, reason: str) -> None:
        self._post("disconnect", reason)

    async def _call(self, fn, *args):
        if self.threaded:
            return await asyncio.to_thread(fn, *args)
        return fn(*args)

    # ================= 事件處理 =================
    def attach_loop(self) -> None:
        self.loop = asyncio.get_running_loop()
        self._loop_thread = threading.get_ident()
        self.inbox = asyncio.Queue()

    async def drain(self) -> None:
        """處理完佇列裡所有事件（回放與測試用）。"""
        while not self.inbox.empty():
            kind, payload = self.inbox.get_nowait()
            await self._handle(kind, payload)
        await self._flush_notes()

    async def consume_forever(self) -> None:
        while True:
            kind, payload = await self.inbox.get()
            try:
                await self._handle(kind, payload)
            except Exception:  # noqa: BLE001 -- 單一事件出錯不能讓主迴圈停掉
                log.exception("處理事件 %s 失敗", kind)
                self.store.log(self.clock.now(), "error", "trader", f"處理事件 {kind} 失敗")

    async def _handle(self, kind: str, payload: Any) -> None:
        if kind == "tick":
            tick: Tick = payload
            if tick.code not in self.specs or self.phase in (Phase.POST, Phase.CLOSED):
                return                                   # 結算後還會收到盤後定價交易的成交，不屬於當沖
            bars = self.feed.on_tick(tick)
            if tick.simtrade:
                return
            self.book.mark(tick.code, tick.price)
            for bar in bars:
                await self._on_bar(bar)
            await self._check_stops(tick.code, tick.price)
        elif kind == "quote":
            self.feed.on_quote(payload)
        elif kind == "underlying":
            self.feed.on_underlying_tick(*payload)
        elif kind == "order":
            await self.exec.on_order_update(payload)
        elif kind == "fill":
            await self.exec.on_fill(payload)
            self._publish_positions()
        elif kind == "disconnect":
            self.risk.block("disconnect", f"券商連線中斷：{payload}")
            self._reconnect_needed = True
            await self.notifier.urgent(f"券商連線中斷（{payload}），系統改為只出不進，正在重新連線")

    async def _on_bar(self, bar: Bar) -> None:
        self.store.insert_bar(bar)
        self.bus.publish("bar", bar.to_dict(), keep=False)
        pos = self.book.get(bar.code)
        res = self.engine.on_bar(bar, self.ctx, pos)
        for code, reason in res.exits:
            p = self.book.get(code)
            if p is not None and self.exec.working_exit(code) is None:
                await self.exec.exit_position(p, Purpose.SIGNAL_EXIT, reason)
        for code, new_stop in res.stop_moves:
            p = self.book.get(code)
            if p is not None and p.stop != new_stop:
                p.stop = new_stop
                self._publish_positions()
                await self.notifier.info(f"{code} 停損移到成本價 {new_stop}（保本）")
        for sig in res.signals:
            await self._handle_signal(sig)

    def _side_block(self, spec: Optional[ContractSpec], side: Side) -> str:
        """這檔股票這個方向能不能當沖。回傳不行的原因，可以就回傳空字串。"""
        if spec is None:
            return ""
        if spec.day_trade == "No":
            return f"{spec.code} 不可現股當沖"
        if side is Side.SHORT:
            if not self.settings.trading.allow_short:
                return "設定不做空（trading.allow_short = false）"
            if spec.day_trade != "Yes":
                return f"{spec.code} 只能先買後賣，不可先賣"
        return ""

    async def _check_stops(self, code: str, price: float) -> None:
        pos = self.book.get(code)
        if pos is None or self.exec.working_exit(code) is not None:
            return
        long = pos.side is Side.LONG
        if pos.stop is not None and ((long and price <= pos.stop) or (not long and price >= pos.stop)):
            await self.exec.exit_position(pos, Purpose.STOP, f"觸及停損 {pos.stop}", extra_ticks=1)
        elif pos.target is not None and ((long and price >= pos.target) or (not long and price <= pos.target)):
            await self.exec.exit_position(pos, Purpose.TARGET, f"觸及停利 {pos.target}")

    async def _handle_signal(self, sig: Signal) -> None:
        now = self.clock.now()
        bid, ask = self.feed.best_prices(sig.code)
        counter = ask if sig.side is Side.LONG else bid
        q = self.feed.quotes.get(sig.code)
        best_qty = (q.ask_volume if sig.side is Side.LONG else q.bid_volume) if q else None
        slip = None
        if counter is not None:
            slip = ticks_between(sig.price, counter) * sig.side.sign
        underlying = next((w.underlying for w in self.watch if w.code == sig.code), "")
        opened = self.feed.underlying_opened.get(underlying, False) if underlying in self.feed.underlying_last else True
        spec = self.specs.get(sig.code)
        side_block = self._side_block(spec, sig.side)
        if sig.alert_only:
            await self._notify_late_signal(sig, now, side_block)
            return
        qty = self.settings.risk.max_qty_per_order
        order_value = counter * spec.multiplier * qty if counter is not None and spec is not None else None
        # 先賣後買：額度通常也會占用，兩個方向都檢查
        margin, reserved = await self._funds_now()
        available = margin.available - reserved if margin.equity > 0 else None
        open_count = len(self.book.open_positions()) + len(
            [o for o in self.exec.working(entry=True) if self.book.get(o.code) is None])
        ctx = EntryContext(
            now=now, phase_allows_entry=bool(self.phase and self.phase.allows_entry), open_positions=open_count,
            has_position_in_code=self.book.get(sig.code) is not None,
            has_working_entry=self.exec.has_working_entry(sig.code), slippage_ticks=slip, best_level_qty=best_qty,
            volume_5m=self.feed.volume_5m(sig.code, now),
            margin_usage_pct=100.0 * (margin.initial_margin + reserved) / margin.equity if margin.equity > 0 else None,
            underlying_open=opened, code=sig.code, side_block=side_block, order_value=order_value,
            available_funds=available,
        )
        decision = self.risk.check_entry(ctx)
        sig.risk_ok, sig.risk_reason = decision.ok, decision.reason
        self.store.insert_signal(sig, now.date())
        self.engine.signal_result(sig, decision.ok)
        self.bus.publish("signal", sig.to_dict(),
                         message=f"訊號 {sig.code} {sig.side.label} {sig.price}：{decision.reason}")
        text = (f"新訊號：{self._label(sig.code)} {sig.side.label}單 @ {sig.price}（停損 {sig.stop}／停利 {sig.target}）\n"
                f"{sig.reason}\n"
                f"風控：{'通過' if decision.ok else '擋下，未送委託：' + decision.reason}")
        if not decision.ok:
            await self.notifier.info(text)
            return
        if self.exec.orders_enabled:
            await self.exec.enter(sig, decision.qty)
            await self.notifier.info(text)
        else:
            await self.notifier.info(text + "\n自動下單：關閉，只發訊號")

    async def _funds_now(self) -> Tuple[MarginInfo, float]:
        """下單前的資金與在途進場委託占用的金額。對帳每 60 秒才更新一次額度，連續兩個訊號會用到舊數字；
        本機撮合查額度不用連線，直接查最新的。"""
        filled = set()
        if self.broker.margin_is_local:
            self.margin = await self._call(self.broker.margin)
            # 已成交但回報還在排隊的委託，額度已經扣過了，不能再算一次
            filled = {p.code for p in await self._call(self.broker.positions)}
        reserved = 0.0
        for o in self.exec.working(entry=True):
            if o.code in filled:
                continue
            price = o.price or self.feed.last_price(o.code) or 0.0
            spec = self.specs.get(o.code)
            reserved += price * o.remaining * (spec.multiplier if spec else 1000)
        return self.margin, reserved

    def _label(self, code: str) -> str:
        name = getattr(self.specs.get(code), "name", "")
        return f"{name} {code}" if name and name != code else code

    async def _notify_late_signal(self, sig: Signal, now: datetime, side_block: str) -> None:
        """過了最後進場時間的訊號：存起來、顯示、送 Telegram，絕不下單。"""
        sig.risk_ok, sig.risk_reason = False, "已過進場時間，只通知不下單" + (f"（{side_block}）" if side_block else "")
        self.store.insert_signal(sig, now.date())
        self.bus.publish("signal", sig.to_dict(),
                         message=f"訊號 {self._label(sig.code)} {sig.side.label} {sig.price}：{sig.risk_reason}")
        ratio = sig.indicators.get("vol_ratio")
        await self.notifier.info(
            f"訊號（只通知，不下單）：{self._label(sig.code)} {sig.side.label} @ {sig.price}\n"
            f"{sig.reason}{f'（{ratio} 倍）' if ratio else ''}\n參考停損 {sig.stop}／停利 {sig.target}"
            + (f"\n注意：{side_block}" if side_block else ""))

    async def _on_trade_closed(self, t: ClosedTrade, purpose: Purpose) -> None:
        now = self.clock.now()
        self.risk.on_trade_closed(t.code, t.net, purpose is Purpose.STOP, now)
        self.bus.publish("trade", t.to_dict(now.date()),
                         message=f"平倉 {t.code} {t.side.label} 淨損益 {t.net:,.0f} 元（{t.exit_reason or purpose.label}）")
        await self.notifier.info(f"平倉 {t.code} {t.side.label}單 {t.qty} 張 {t.entry_price} → {t.exit_price}，"
                                 f"淨損益 {t.net:,.0f} 元（{t.exit_reason or purpose.label}）")

    def _risk_event(self, rule: str, value: str, action: str) -> None:
        now = self.clock.now()
        self.store.insert_risk_event(now, rule, value, action)
        self.bus.publish("risk", {"rule": rule, "value": value, "action": action}, level="warning",
                         message=f"風控：{value} → {action}")
        if rule == "halt" and self.risk.halted_date:
            self.store.set_setting("halted_date", self.risk.halted_date.isoformat(), now)
        level = "urgent" if action in ("停止交易", "全部平倉") else "warning"
        self._notes.append((level, f"風控觸發：{value} → {action}"))

    async def _flush_notes(self) -> None:
        notes, self._notes = self._notes, []
        for level, text in notes:
            await self.notifier.send(level, text)

    def _publish_positions(self) -> None:
        self.bus.publish("positions", {"positions": self.positions()}, keep=False)

    # ================= 每秒排程 =================
    async def step(self) -> None:
        now = self.clock.now()
        if self.trade_date != now.date():
            await self._new_day(now.date())
        if not self.calendar.is_trading_day(now.date()):
            self.phase = Phase.CLOSED
            return
        phase = self.schedule.phase_at(now)
        if phase is not self.phase:
            await self._advance_to(phase)
        if not self.ready and self.phase not in (Phase.CLOSED, Phase.POST) and (
                self._last_preflight is None or (now - self._last_preflight).total_seconds() >= 60):
            await self._preflight(self.phase)                     # 啟動檢查失敗時每分鐘重試
            if self.ready and not self.subscribed and PHASE_ORDER.index(self.phase) >= PHASE_ORDER.index(Phase.SUBSCRIBE):
                await self._subscribe()
        if self.ready:
            await self._refresh_contracts(now)
            await self._restore_intraday_history()
        if self.phase in (Phase.CLOSED, Phase.POST) or not self.ready:
            await self.notifier.tick()
            await self._flush_notes()
            return
        if self._reconnect_needed:
            await self._try_reconnect(now)
        for bar in self.feed.flush(now):
            await self._on_bar(bar)
        self._check_stale(now)
        await self._check_pnl(now)
        await self.exec.watchdog()
        if self.phase.is_market_hours and (self.last_reconcile is None
                                           or (now - self.last_reconcile).total_seconds() >= 60):
            await self.reconcile()
        if self.last_heartbeat is None or (now - self.last_heartbeat).total_seconds() >= 30:
            self.last_heartbeat = now
            self.bus.publish("heartbeat", {"ts": now.isoformat(timespec="seconds")}, keep=False)
        if self.last_status_push is None or (now - self.last_status_push).total_seconds() >= 2:
            self.last_status_push = now
            self.bus.publish("status", self.snapshot(), keep=False)
        await self.notifier.tick()
        await self._flush_notes()

    async def _new_day(self, day: date) -> None:
        self.trade_date = day
        self.watch = self._load_watch()                 # 網頁上改的監控清單，從新的一天開始生效
        self.codes = [w.code for w in self.watch]
        self.feed.reset_day()
        self.engine.reset_day()
        self.book.reset_day()
        saved = self.store.get_setting("halted_date")
        self.risk.reset_day(day, date.fromisoformat(saved) if saved else None)
        # 券商明確拒單後暫停進場；同一天重啟不能忘記這個安全鎖。
        persisted_rejections: Dict[str, Dict[str, Any]] = {}
        for event in self.store.risk_events(day):  # 由新到舊，只取每種拒單原因的最後狀態
            key = event["rule"]
            if key in ("broker_authorization", "broker_rejected") and key not in persisted_rejections:
                persisted_rejections[key] = event
        for key, event in persisted_rejections.items():
            if event["action"] == "只出不進":
                self.risk.blocks[key] = event["value"]
        clear = getattr(self.broker, "clear_cache", None)
        if callable(clear):
            clear()
        self.exec.orders.clear()
        self.exec.meta.clear()
        self.exec.by_broker.clear()
        self.exec.flatten_stage = 0
        self.phase = None
        self.ready = False
        self.subscribed = False
        self._stale_alerted = False
        self._risk_flatten_at = None
        self._risk_flatten_stage = 0
        self._history_restore_attempted_date = None
        self._contracts_day = self._contracts_try = None
        self._contracts_warned = False
        # 重啟時把今天已實現的損益與進場次數接回來，單日虧損上限才不會被重啟洗掉
        today = self.store.trades(day=day)
        if today:
            self.book.realized_net = sum(t["net"] for t in today)
            self.book.total_costs = sum(t["costs"] for t in today)
            self.risk.entries_today = len(today)
        if self.calendar.is_trading_day(day) and not self.calendar.covers_year(day.year):
            self._notes.append(("warning", f"config/holidays.csv 沒有 {day.year} 年的休市日，請依證交所公告更新"))

    async def _advance_to(self, target: Phase) -> None:
        """依序進入每個時段（中途啟動時會補做前面必要的準備）。"""
        if target is Phase.CLOSED:
            self.phase = Phase.CLOSED
            return
        if not self.ready and target is not Phase.POST:
            await self._preflight(target)
        if not self.subscribed and PHASE_ORDER.index(target) >= PHASE_ORDER.index(Phase.SUBSCRIBE) \
                and target is not Phase.POST and self.ready:
            await self._subscribe()
        prev = self.phase
        self.phase = target
        self.bus.publish("phase", {"phase": target.value, "label": target.label}, message=f"進入「{target.label}」")
        await self._on_phase(target, prev)

    async def _on_phase(self, phase: Phase, prev: Optional[Phase]) -> None:
        if phase is Phase.TRADING:
            await self.notifier.info(f"開始交易：監控 {len(self.codes)} 檔，風控狀態 {self.risk.effective_state.value}")
        elif phase is Phase.EXIT_ONLY:
            await self.exec.cancel_entries()
            await self.notifier.info("13:00 只出不進：停止開新倉")
        elif phase in (Phase.FLATTEN_1, Phase.FLATTEN_2, Phase.FLATTEN_3):
            stage = {Phase.FLATTEN_1: 1, Phase.FLATTEN_2: 2, Phase.FLATTEN_3: 3}[phase]
            if self.risk.state is SystemState.NORMAL:
                self.risk.state = SystemState.FLATTEN
                self.risk.state_reason = "收盤前強制平倉"
            remaining = await self.exec.flatten(stage)
            if stage == 3 and remaining:
                await self.notifier.urgent(f"強制平倉第三段：仍有 {remaining} 檔持倉，已改送市價，請準備手動處理")
        elif phase is Phase.VERIFY:
            await self.reconcile(force=True)
            left = self.book.open_positions()
            if left:
                await self.notifier.urgent(
                    "收盤時當沖部位沒有平完：" + "、".join(f"{p.code} {p.side.label}{p.qty} 張" for p in left)
                    + "。今天 14:00–14:30 可以用券商 App 的「盤後定價交易」以收盤價了結；"
                    + "不處理的話，多單要準備交割款，先賣的會被標借或違約交割")
            else:
                await self.notifier.info("收盤確認：今天的當沖部位已全部平倉")
        elif phase is Phase.POST:
            self.risk.blocks.pop("stale", None)
            if self.risk.state is SystemState.FLATTEN and not self.book.open_positions():
                self.risk.state, self.risk.state_reason = SystemState.NORMAL, "今日已收盤"
            await self._end_of_day()

    async def _preflight(self, target: Phase) -> None:
        now = self.clock.now()
        self._last_preflight = now
        try:
            if not self.connected:
                await self._call(self.broker.connect)
                self.connected = True
            skipped = []
            for w in list(self.watch):
                try:
                    spec = await self._call(self.broker.contract, w.code)
                except Exception as exc:  # noqa: BLE001 -- 單一合約找不到就略過，不要讓整個系統停擺
                    skipped.append(f"{w.code}（{exc}）")
                    self.watch.remove(w)
                    self.codes.remove(w.code)
                    continue
                if w.multiplier:
                    spec.multiplier = int(w.multiplier)
                if w.underlying:
                    spec.underlying = w.underlying
                if spec.reference and not spec.limit_up:
                    spec.limit_up, spec.limit_down = limit_prices(spec.reference)
                self.specs[w.code] = spec
                self.store.upsert_contract(spec.to_dict(), now)
            if skipped:
                self._notes.append(("warning", "找不到這些股票，今天不監控：" + "、".join(skipped)))
            if not self.watch:
                raise BrokerError("監控清單裡沒有任何可用的股票")
            self.store.save_watchlist(now.date(), [{"code": w.code, "reason": w.note} for w in self.watch])
            raw_positions = await self._call(self.broker.positions)
            self.margin = await self._call(self.broker.margin)
        except Exception as exc:  # noqa: BLE001
            log.exception("啟動檢查失敗")
            first = "preflight" not in self.risk.blocks
            self.risk.block("preflight", f"啟動檢查失敗：{exc}")
            if first:
                await self.notifier.urgent(f"啟動檢查失敗：{exc}（每分鐘重試）")
            self.ready = False
            return
        self.risk.unblock("preflight")
        before_open = PHASE_ORDER.index(target) < PHASE_ORDER.index(Phase.FUTURES_OPEN)
        positions = await self._positions_today(raw_positions, now, before_open)
        if positions:
            text = "、".join(f"{p.code} {p.side.label}{p.qty} 張" for p in positions)
            self.book.adopt_broker(positions, now, self.settings.trading.adopt_stop_pct)
            await self.notifier.warning(f"重啟：已依券商資料接管今天的當沖部位 {text}，並套用預設停損")
        self.ready = True
        if self.broker.name == "local-sim":
            mode, orders = "模擬行情", "本機模擬撮合，不送 Shioaji 委託"
        else:
            mode = "模擬環境" if self.broker.is_simulation else "正式環境"
            orders = "自動下單" if self.exec.orders_enabled else "只發訊號、不下單"
        await self.notifier.info(f"啟動檢查完成（{mode}，{orders}）：股票 {len(self.specs)} 檔，"
                                 f"可用交易額度 {self.margin.available:,.0f} 元")

    async def _restore_intraday_history(self) -> None:
        """盤中缺少開盤狀態時，少量回補一次歷史 K 棒並恢復策略與 VWAP。"""
        now = self.clock.now()
        day = now.date()
        if self._history_restore_attempted_date == day or not self.engine.history_warmup_due(now):
            return
        missing = self.engine.missing_history_codes(self.codes)
        if not missing:
            self._history_restore_attempted_date = day
            return
        self._history_restore_attempted_date = day
        window = self.engine.history_window(day)
        if window is None:
            return
        opening_start, opening_end = window
        session_start = datetime.combine(day, _t(self.settings.schedule.stock_open))
        cutoff = now.replace(second=0, microsecond=0)
        history_by_code: Dict[str, List[Bar]] = {}
        history_ready_codes = set()
        failed: List[str] = []
        requested = 0

        for code in missing:
            rows = self.store.bars(code, day)
            local = self._bars_from_rows(rows, session_start, cutoff)
            opening = [b for b in local if opening_start <= b.start < opening_end]
            local_complete = self._opening_history_complete(opening, opening_start, opening_end)
            amount_missing = any(b.amount is None and b.volume > 0 for b in local)
            cache_key = f"intraday_kbars:{day.isoformat()}:{code}"
            cached = bool(self.store.get_setting(cache_key, False))
            fetch = getattr(self.broker, "historical_bars", None)
            if not cached and (not local_complete or amount_missing) and callable(fetch):
                requested += 1
                try:
                    fetched = await self._call(fetch, code, day)
                except Exception as exc:  # noqa: BLE001 -- 其他股票仍可恢復
                    failed.append(code)
                    log.warning("回補 %s 開盤 K 棒失敗：%s", code, exc)
                else:
                    usable = [b for b in fetched if b.start.date() == day and session_start <= b.start < cutoff]
                    for bar in usable:
                        self.store.insert_bar(bar)
                    fetched_opening = [b for b in usable if opening_start <= b.start < opening_end]
                    if self._opening_history_complete(fetched_opening, opening_start, opening_end):
                        history_ready_codes.add(code)
                    # 即使該股當日沒有成交資料，也記錄查詢結果，避免每次重啟重複查詢。
                    self.store.set_setting(cache_key, True, now, record=False)
            if local_complete or (cached and self._opening_history_complete(opening, opening_start, opening_end)):
                history_ready_codes.add(code)
            rows = self.store.bars(code, day)
            bars = self._bars_from_rows(rows, session_start, cutoff)
            history_by_code[code] = bars
            self.feed.restore_history(code, bars)

        signals = self.store.signals(day)
        if not self.engine.signals_today and signals:
            restored_signals = [
                Signal(
                    id=row["id"], ts=datetime.fromisoformat(row["ts"]), strategy=row["strategy"], code=row["code"],
                    side=Side(row["side"]), price=float(row["price"]), stop=float(row["stop"]),
                    target=float(row["target"]), reason=row["reason"], indicators=row.get("indicators") or {},
                    risk_ok=bool(row["risk_ok"]) if row["risk_ok"] is not None else None,
                    risk_reason=row.get("risk_reason", ""),
                ) for row in signals
            ]
            self.engine.restore_signals(restored_signals)
        accepted: Dict[str, Dict[str, int]] = {}
        for row in signals:
            if row["risk_ok"]:
                by_code = accepted.setdefault(row["strategy"], {})
                by_code[row["code"]] = by_code.get(row["code"], 0) + 1
        self.engine.restore_history(history_by_code, accepted, history_ready_codes)

        still_missing = self.engine.missing_history_codes(missing)
        failed = [code for code in failed if code not in history_ready_codes]
        restored = len(missing) - len(still_missing)
        message = f"盤中歷史資料恢復：{restored}/{len(missing)} 檔已恢復開盤區間與 VWAP"
        if still_missing or failed:
            self.bus.publish("history", {"restored": restored, "requested": requested,
                                         "missing": still_missing, "failed": failed},
                             level="warning", message=message + "；部分股票缺少歷史 K 棒，這些股票不會觸發訊號")
        else:
            self.bus.publish("history", {"restored": restored, "requested": requested}, message=message)

    @staticmethod
    def _bars_from_rows(rows: List[Dict[str, Any]], start: datetime, cutoff: datetime) -> List[Bar]:
        bars = []
        for row in rows:
            ts = datetime.fromisoformat(row["start"])
            if not start <= ts < cutoff:
                continue
            bars.append(Bar(str(row["code"]), ts, float(row["open"]), float(row["high"]), float(row["low"]),
                            float(row["close"]), int(row["volume"]),
                            float(row["amount"]) if row.get("amount") is not None else None))
        return bars

    @staticmethod
    def _opening_history_complete(bars: List[Bar], start: datetime, end: datetime) -> bool:
        if not bars:
            return False
        ordered = sorted(bar.start for bar in bars)
        return ordered[0] <= start + timedelta(minutes=1) and ordered[-1] >= end - timedelta(minutes=1)

    async def _refresh_contracts(self, now: datetime) -> None:
        """08:30 起重新下載商品檔，直到確認是當天的。

        07:30 啟動檢查時券商還沒更新，參考價和漲跌停是前一個交易日的；拿來算停利上限與報酬風險比，
        會把該進場的訊號擋掉，也會把委託價夾在錯的範圍。過期的漲跌停寧可當成不知道，也不要用。"""
        refresh = getattr(self.broker, "refresh_contracts", None)
        if self._contracts_day == now.date() or not callable(refresh) or self.phase is None:
            return
        if not PHASE_ORDER.index(Phase.SUBSCRIBE) <= PHASE_ORDER.index(self.phase) < PHASE_ORDER.index(Phase.EXIT_ONLY):
            return
        if self._contracts_try is not None and (now - self._contracts_try).total_seconds() < 60:
            return
        self._contracts_try = now
        error = ""
        try:
            await self._call(refresh)
        except Exception as exc:  # noqa: BLE001 -- 下載失敗就用現有的資料核對日期，之後再試
            error = str(exc)
        stale = []
        for w in self.watch:
            old = self.specs.get(w.code)
            try:
                spec = await self._call(self.broker.contract, w.code)
            except Exception as exc:  # noqa: BLE001
                error = error or str(exc)
                spec = old
            if spec is None:
                continue
            if old is not None:
                spec.multiplier, spec.underlying = old.multiplier, old.underlying
            if spec.update_date and spec.update_date != now.date().isoformat():
                stale.append(w.code)
                spec.limit_up = spec.limit_down = 0.0
            elif spec.reference and not spec.limit_up:
                spec.limit_up, spec.limit_down = limit_prices(spec.reference)
            self.specs[w.code] = spec
            self.store.upsert_contract(spec.to_dict(), now)
        if not stale and not error:
            self._contracts_day = now.date()
            self.bus.publish("contracts", {"codes": self.codes}, message="參考價與漲跌停已更新為今天的資料")
        elif not self._contracts_warned:
            self._contracts_warned = True
            why = error or f"{len(stale)} 檔還是舊資料：" + "、".join(stale[:5])
            self._notes.append(("warning", f"今天的漲跌停資料還沒更新（{why}），每分鐘重試；更新前不使用漲跌停"))

    async def _subscribe(self) -> None:
        unders = [w.underlying for w in self.watch if w.underlying]
        try:
            await self._call(self.broker.subscribe, self.codes, unders)
            self.subscribed = True
            self.bus.publish("subscribed", {"codes": self.codes}, message=f"已訂閱 {len(self.codes)} 檔報價")
        except Exception as exc:  # noqa: BLE001
            log.exception("訂閱失敗")
            self.risk.block("subscribe", f"訂閱報價失敗：{exc}")
            await self.notifier.urgent(f"訂閱報價失敗：{exc}")

    def _quotes_expected(self, now: datetime) -> bool:
        """現在應該要有逐筆成交。13:25 起是收盤集合競價，只在 13:30 撮合一次，沒有報價是正常的。"""
        return (self.phase in (Phase.TRADING, Phase.EXIT_ONLY, Phase.FLATTEN_1, Phase.FLATTEN_2, Phase.FLATTEN_3)
                and now.time() < CLOSING_AUCTION)

    def _check_stale(self, now: datetime) -> None:
        if not self._quotes_expected(now):
            self.risk.blocks.pop("stale", None)          # 盤中留下的中斷警示，收盤後不再有意義
            return
        if not self.subscribed:
            return
        limit = self.settings.risk.stale_quote_seconds
        age = self.feed.seconds_since_tick(now)
        if age is None:
            started = datetime.combine(now.date(), _t(self.settings.schedule.trading_start))
            age = (now - started).total_seconds()
        if age > limit:
            if "stale" not in self.risk.blocks:
                self.risk.block("stale", f"報價中斷 {age:.0f} 秒")
        elif "stale" in self.risk.blocks:
            self.risk.unblock("stale")

    async def _check_pnl(self, now: datetime) -> None:
        hit = self.risk.update_pnl(self.book.realized_net, self.book.unrealized_total(), now)
        if hit and self._risk_flatten_at is None:
            await self.force_flatten(Purpose.RISK, "單日虧損達上限")
        if self._risk_flatten_at is not None and self.book.open_positions():
            elapsed = (now - self._risk_flatten_at).total_seconds()
            if elapsed >= 5 and self._risk_flatten_stage < 3:
                self._risk_flatten_stage = 3
                await self.exec.flatten(3, self._risk_purpose, "改送市價平倉")

    async def force_flatten(self, purpose: Purpose, reason: str) -> None:
        """風控或緊急停止：先用對手價平倉，5 秒後還沒平完就改市價。"""
        self._risk_purpose = purpose
        self._risk_flatten_at = self.clock.now()
        self._risk_flatten_stage = 1
        await self.exec.flatten(1, purpose, reason)

    async def _try_reconnect(self, now: datetime) -> None:
        if self._last_reconnect and (now - self._last_reconnect).total_seconds() < 30:
            return
        self._last_reconnect = now
        try:
            await self._call(self.broker.close)
            await self._call(self.broker.connect)
            if self.subscribed:
                await self._call(self.broker.subscribe, self.codes, [w.underlying for w in self.watch if w.underlying])
            self._reconnect_needed = False
            await self.reconcile(force=True)
            self.risk.unblock("disconnect")
            await self.notifier.info("券商已重新連線，對帳完成")
        except Exception as exc:  # noqa: BLE001
            log.warning("重新連線失敗：%s", exc)

    # ================= 開盤前庫存 =================
    # 股票帳戶裡可能本來就有庫存（例如長期持有、或其他程式買的）。系統只管理「今天當沖」的部分：
    # 每天第一次啟動時記下各股的庫存當基準，券商庫存減掉基準才是本系統的部位。
    def _baseline_key(self, now: datetime) -> str:
        return f"baseline.{(self.trade_date or now.date()).isoformat()}"

    def _net_by_code(self, raw: List[BrokerPosition]) -> Dict[str, int]:
        return {p.code: p.qty * p.side.sign for p in raw if p.qty}

    def _intraday(self, raw: List[BrokerPosition], base: Dict[str, int]) -> List[BrokerPosition]:
        nets = self._net_by_code(raw)
        info = {p.code: p for p in raw}
        out = []
        for code in self.codes:
            delta = nets.get(code, 0) - int(base.get(code, 0))
            if delta == 0:
                continue
            side = Side.LONG if delta > 0 else Side.SHORT
            p = info.get(code)
            last = (p.last_price if p else 0) or self.feed.last_price(code) or 0.0
            avg = p.avg_price if p and p.side is side and p.qty == abs(delta) else last
            out.append(BrokerPosition(code, side, abs(delta), avg, last))
        return out

    async def _positions_today(self, raw: List[BrokerPosition], now: datetime, before_open: bool) -> List[BrokerPosition]:
        key = self._baseline_key(now)
        base = self.store.get_setting(key)
        if base is None:
            base = self._net_by_code(raw)
            self.store.set_setting(key, base, now, record=False)
            held = [f"{c} {abs(n)} 張" for c, n in base.items() if c in self.codes and n]
            if not before_open and held:
                self._notes.append(("warning", "今天第一次啟動已經在盤中：帳上的 " + "、".join(held)
                                    + " 一律視為原有庫存，系統不會接管或平倉"))
            elif held:
                self._notes.append(("info", "開盤前庫存 " + "、".join(held) + "：系統只管理今天當沖的部分，不會動到庫存"))
        return self._intraday(raw, base)

    async def _absorb_external(self, codes_qty: Dict[str, int], now: datetime) -> None:
        """不是本系統造成的庫存變化（手動買賣、其他程式）併入基準，不接管。"""
        key = self._baseline_key(now)
        base = dict(self.store.get_setting(key) or {})
        for code, qty in codes_qty.items():
            base[code] = int(base.get(code, 0)) + qty
        self.store.set_setting(key, base, now, record=False)

    # ================= 對帳 =================
    async def reconcile(self, force: bool = False) -> None:
        now = self.clock.now()
        self.last_reconcile = now
        if not self.connected:
            return
        try:
            raw_positions = await self._call(self.broker.positions)
            self.margin = await self._call(self.broker.margin)
        except BrokerError as exc:
            log.warning("對帳查詢失敗：%s", exc)
            return
        positions = await self._positions_today(raw_positions, now, before_open=False)
        mismatches = self.book.reconcile(positions)
        in_flight = {o.code for o in self.exec.working()}          # 有委託在途的先不比，成交回報可能晚到
        mismatches = [m for m in mismatches if force or m.code not in in_flight]
        if mismatches:
            external = [m for m in mismatches if m.local == 0]
            internal = [m for m in mismatches if m.local != 0]
            if external:                                            # 手動或其他程式的買賣：當成庫存變動
                await self._absorb_external({m.code: m.broker for m in external}, now)
                positions = await self._positions_today(raw_positions, now, before_open=False)
                await self.notifier.warning("偵測到非本系統的買賣，視為庫存變動、不接管："
                                            + "、".join(f"{m.code} {m.broker:+d} 張" for m in external))
            self.book.adopt_broker(positions, now, self.settings.trading.adopt_stop_pct)
            if internal:
                text = "、".join(f"{m.code} 本地 {m.local:+d}／券商 {m.broker:+d}" for m in internal)
                self.risk.block("reconcile", f"對帳不一致：{text}")
                await self.notifier.urgent(f"對帳不一致（{text}），已以券商資料為準並改為只出不進")
            self._publish_positions()
        for p in self.book.open_positions():
            self.store.insert_position_snapshot(now, {**p.to_dict(self.book.multiplier(p.code))})

    # ================= 手動操作（API）=================
    async def emergency_stop(self) -> None:
        now = self.clock.now()
        self.risk.halt("緊急停止（手動）", now)
        await self.force_flatten(Purpose.EMERGENCY, "緊急停止")
        await self.notifier.urgent("已按下緊急停止：全部平倉並停止策略，今天不會再開新倉")

    def safe_rearm_status(self) -> Dict[str, Any]:
        """只有模擬環境在空倉、無委託且未觸及虧損上限時才允許當日復歸。"""
        now = self.clock.now()
        if self.risk.state is not SystemState.HALTED:
            return {"allowed": False, "reason": "系統目前沒有停止狀態"}
        if not self.broker.is_simulation:
            return {"allowed": False, "reason": "正式環境的停止狀態只能於下一個交易日解除"}
        if self.trade_date != now.date() or self.risk.halted_date != now.date():
            return {"allowed": False, "reason": "停止日期不是今天，請等下一個交易日自動恢復"}
        if not self.calendar.is_trading_day(now.date()):
            return {"allowed": False, "reason": "今天不是交易日，無法復歸"}
        if self.book.open_positions():
            return {"allowed": False, "reason": "仍有持倉，請先確認並平倉"}
        if self.exec.working():
            return {"allowed": False, "reason": "仍有未完成委託，請先確認委託狀態"}
        total_pnl = self.book.realized_net + self.book.unrealized_total()
        if total_pnl <= -self.risk.daily_loss_limit:
            return {"allowed": False, "reason": "今日損失仍達風控上限，停止狀態不能解除"}
        return {"allowed": True, "reason": "模擬環境、空倉且無未完成委託；今日風控計數會保留"}

    async def safe_rearm(self) -> None:
        status = self.safe_rearm_status()
        if not status["allowed"]:
            raise ValueError(status["reason"])
        now = self.clock.now()
        reason = "使用者安全復歸（模擬環境）"
        self.risk.resume_after_safe_rearm(reason)
        self._risk_flatten_at = None
        self._risk_flatten_stage = 0
        self._risk_purpose = Purpose.RISK
        self.store.set_setting("halted_date", None, now)

    async def close_position(self, code: str) -> bool:
        pos = self.book.get(code)
        if pos is None:
            return False
        existing = self.exec.working_exit(code)
        await self.exec.exit_position(pos, Purpose.MANUAL, "手動平倉", market=existing is not None)
        return True

    # ================= 盤後 =================
    async def _end_of_day(self) -> None:
        if self.trade_date is None:
            return
        trades = self.store.trades(day=self.trade_date)
        nets = [t["net"] for t in trades]
        wins = sum(1 for n in nets if n > 0)
        peak = cum = dd = 0.0
        for n in sorted(trades, key=lambda t: t["exit_ts"]):
            cum += n["net"]
            peak = max(peak, cum)
            dd = min(dd, cum - peak)
        realized = sum(nets)
        summary = {
            "trade_date": self.trade_date.isoformat(), "realized": round(realized, 2),
            "costs": round(sum(t["costs"] for t in trades), 2), "trades": len(trades), "wins": wins,
            "win_rate": round(wins / len(trades), 4) if trades else 0.0, "max_drawdown": round(dd, 2),
            "note": self.risk.state_reason,
        }
        self.store.upsert_daily_pnl(summary)
        try:
            backup_dir = self.settings.data_path / "backups"
            if self.broker.name == "local-sim":
                backup_dir = backup_dir / "local-simulation"
            self.store.backup(backup_dir, self.trade_date.isoformat())
        except Exception:  # noqa: BLE001
            log.exception("備份資料庫失敗")
        self.feed.close()
        await self.notifier.info(
            f"{self.trade_date} 盤後結算：{len(trades)} 筆，勝率 {summary['win_rate'] * 100:.0f}%，"
            f"淨損益 {realized:,.0f} 元（成本 {summary['costs']:,.0f} 元），最大回撤 {dd:,.0f} 元")

    # ================= 給 API 的快照 =================
    def positions(self) -> List[Dict]:
        return [p.to_dict(self.book.multiplier(p.code)) for p in self.book.open_positions()]

    def snapshot(self) -> Dict:
        now = self.clock.now()
        prices = {c: self.feed.last_price(c) for c in self.codes}
        age = self.feed.seconds_since_tick(now)
        realized, unrealized = self.book.realized_net, self.book.unrealized_total()
        risk = self.risk.snapshot()
        risk["rearm"] = self.safe_rearm_status()
        funnel = self.engine.funnel(self.codes, prices, self.ctx, len(self.book.open_positions()))
        if not (self.phase and self.phase.allows_entry):      # 不能進場的時段，沒有「接近條件」可言
            funnel["near"], funnel["near_codes"] = 0, []
        return {
            "now": now.isoformat(timespec="seconds"),
            "trade_date": self.trade_date.isoformat() if self.trade_date else None,
            "mode": "simulation" if self.broker.is_simulation else "live",
            "broker": self.broker.name, "connected": self.connected,
            "ready": self.ready, "subscribed": self.subscribed,
            "orders_enabled": self.exec.orders_enabled,
            "phase": self.phase.value if self.phase else None,
            "phase_label": self.phase.label if self.phase else "",
            "risk": risk,
            "pnl": {"realized": round(realized), "unrealized": round(unrealized),
                    "total": round(realized + unrealized), "costs": round(self.book.total_costs)},
            "funnel": funnel,
            "signals": [{"id": x.id, "ts": x.ts.isoformat(), "code": x.code, "name": getattr(self.specs.get(x.code), "name", ""),
                         "side": x.side.value, "price": x.price, "risk_ok": x.risk_ok, "risk_reason": x.risk_reason}
                        for x in sorted(self.engine.signals_today, key=lambda x: x.ts, reverse=True)[:50]],
            "positions": self.positions(),
            "working_orders": [o.to_dict() for o in self.exec.working()],
            "alerts": self.notifier.pending(),
            "quote_age_s": round(age, 1) if age is not None else None,
            "quotes_expected": self._quotes_expected(now),
            "quote_stale_after_s": self.settings.risk.stale_quote_seconds,
            "heartbeat": self.last_heartbeat.isoformat(timespec="seconds") if self.last_heartbeat else None,
            "margin": {"equity": self.margin.equity, "available": self.margin.available,
                       "usage_pct": round(self.margin.usage_pct, 1)},
        }

    def symbol_detail(self, code: str) -> Dict:
        bars = [b.to_dict() for b in self.feed.bars(code)]
        if not bars and self.trade_date:
            bars = self.store.bars(code, self.trade_date)
        return {
            "code": code, "spec": self.specs[code].to_dict() if code in self.specs else None,
            "last": self.feed.last_price(code), "vwap": self.feed.vwap(code), "bars": bars,
            "strategies": {s.name: s.state(code) for s in self.engine.strategies},
            "position": next((p for p in self.positions() if p["code"] == code), None),
            "signals": [s for s in self.store.signals(self.trade_date) if s["code"] == code] if self.trade_date else [],
        }
