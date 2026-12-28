"""整套流程的情境測試：用模擬券商重播一整天，包含故障演練。"""
import asyncio
from datetime import datetime, time, timedelta

from app.core.models import Action, ContractSpec, SystemState, Tick
from app.core.prices import limit_prices
from app.replay import replay_day, synthetic_ticks

from .conftest import DAY, at


def run(settings, store, ticks, hooks=None):
    return asyncio.run(replay_day(settings, ticks, store, hooks=hooks))


def flat_ticks(code="AAAR1", price=500.0, start=time(8, 45), end=time(13, 45), every=3):
    t = datetime.combine(DAY, start)
    out = []
    i = 0
    while t.time() < end:
        out.append(Tick(code, t, price + (1 if i % 2 else 0), 2))
        t += timedelta(seconds=every)
        i += 1
    return out


def test_full_day_ends_flat_with_report(settings, store):
    ticks = synthetic_ticks({"AAAR1": 500.0, "BBBR1": 1000.0}, DAY)
    trader = run(settings, store, ticks)
    assert trader.book.open_positions() == []
    assert store.signals(DAY), "合成資料應該會產生訊號"
    daily = store.daily_pnl()
    assert daily and daily[0]["trade_date"] == DAY.isoformat()
    assert all(o["status"] in ("filled", "cancelled", "failed") for o in store.orders(DAY))
    assert any("盤後結算" in m for m in trader.notifier.sent_log)


async def open_position(trader, broker, code, action, qty, price, stop=None):
    """直接建立一筆「本系統」的部位（券商與本地帳都記上），用來測試出場流程。"""
    from app.execution.executor import OrderMeta
    from app.execution.orders import Purpose
    broker._apply_position(code, action, qty, price)
    await trader.exec._book_fill(code, action, qty, price, trader.clock.now(), None,
                                 OrderMeta("test", stop=stop), Purpose.ENTRY)


def test_system_position_is_flattened_before_close(settings, store):
    async def setup(trader, broker):
        await open_position(trader, broker, "AAAR1", Action.BUY, 1, 500.0)

    trader = run(settings, store, flat_ticks(), hooks={at(10, 0, 1): setup})
    trades = store.trades(day=DAY)
    assert len(trades) == 1
    assert at(13, 15).isoformat() <= trades[0]["exit_ts"] < at(13, 25).isoformat()   # 收盤集合競價前平掉
    assert trader.book.open_positions() == []
    assert trader.broker.net.get("AAAR1", 0) == 0


def test_external_trade_is_not_adopted(settings, store):
    """手動或其他程式（例如 stocksell）的買賣：當成庫存變動，不接管、不平倉。"""
    async def manual_trade(trader, broker):
        broker.inject_external_fill("AAAR1", Action.BUY, 1, 500.0)

    trader = run(settings, store, flat_ticks(), hooks={at(10, 0, 1): manual_trade})
    assert store.trades(day=DAY) == []
    assert trader.book.open_positions() == []
    assert trader.broker.net.get("AAAR1", 0) == 1                     # 券商那邊的庫存原封不動
    assert any("非本系統" in m for m in trader.notifier.sent_log)
    assert not any("對帳不一致" in m for m in trader.notifier.sent_log)


def test_manual_close_of_system_position(settings, store):
    async def setup(trader, broker):
        await open_position(trader, broker, "AAAR1", Action.BUY, 1, 500.0)

    async def manual_close(trader, broker):
        broker.inject_external_fill("AAAR1", Action.SELL, 1, 501.0)

    trader = run(settings, store, flat_ticks(), hooks={at(10, 0, 1): setup, at(10, 5): manual_close})
    trades = store.trades(day=DAY)
    assert len(trades) == 1 and trades[0]["exit_price"] == 501.0
    assert any("手動平倉" in m for m in trader.notifier.sent_log)
    assert trader.broker.net.get("AAAR1", 0) == 0


def test_stop_is_executed(settings, store):
    async def setup(trader, broker):
        await open_position(trader, broker, "AAAR1", Action.BUY, 1, 500.0, stop=492.5)

    ticks = flat_ticks(end=time(10, 30))
    t = at(10, 30)
    while t < at(13, 45):                                   # 10:30 後一路下跌，穿過停損
        ticks.append(Tick("AAAR1", t, 490.0, 3))
        t += timedelta(seconds=3)
    run(settings, store, ticks, hooks={at(10, 0, 1): setup})
    trades = store.trades(day=DAY)
    assert len(trades) == 1 and trades[0]["exit_ts"] < at(10, 31).isoformat()
    assert trades[0]["net"] < 0


def test_rejected_order_is_not_resent(settings, store):
    async def setup(trader, broker):
        await open_position(trader, broker, "AAAR1", Action.BUY, 1, 500.0)

    async def close_rejected(trader, broker):
        broker.reject_next = "可用額度不足"
        await trader.close_position("AAAR1")

    trader = run(settings, store, flat_ticks(),
                 hooks={at(10, 0, 1): setup, at(10, 0, 3): close_rejected})
    failed = [o for o in store.orders(DAY) if o["status"] == "failed"]
    assert len(failed) == 1 and "可用額度不足" in failed[0]["note"]
    assert any("委託被拒" in m for m in trader.notifier.sent_log)
    assert trader.book.open_positions() == []                         # 之後的時段仍會平倉


def test_missing_ack_is_queried_not_resent(settings, store):
    async def setup(trader, broker):
        await open_position(trader, broker, "AAAR1", Action.BUY, 1, 500.0)

    async def close(trader, broker):
        broker.drop_ack_next = True
        await trader.close_position("AAAR1")

    trader = run(settings, store, flat_ticks(), hooks={at(10, 0, 1): setup, at(10, 0, 3): close})
    exits = [o for o in store.orders(DAY) if o["purpose"] == "manual"]
    assert len(exits) == 1 and exits[0]["status"] == "filled"         # 查詢後補上成交，沒有重送
    assert trader.broker.place_calls == 1


def test_emergency_stop_flattens_and_halts(settings, store):
    async def setup(trader, broker):
        await open_position(trader, broker, "AAAR1", Action.SELL, 1, 500.0)     # 先賣後買

    async def stop(trader, broker):
        await trader.emergency_stop()

    trader = run(settings, store, flat_ticks(), hooks={at(10, 0, 1): setup, at(10, 5): stop})
    assert trader.risk.state is SystemState.HALTED
    assert store.get_setting("halted_date") == DAY.isoformat()
    trades = store.trades(day=DAY)
    assert len(trades) == 1 and trades[0]["exit_ts"] < at(10, 6).isoformat()


def test_daily_loss_limit_flattens(settings, store):
    settings.risk.max_daily_loss_pct = 0.5                  # 5,000 元

    async def setup(trader, broker):
        await open_position(trader, broker, "AAAR1", Action.BUY, 2, 500.0)

    ticks = flat_ticks(end=time(10, 30))
    t = at(10, 30)
    while t < at(13, 45):
        ticks.append(Tick("AAAR1", t, 470.0, 3))           # 2 張 × 30 元 × 100 股 = 6,000 元虧損
        t += timedelta(seconds=3)
    trader = run(settings, store, ticks, hooks={at(10, 0, 1): setup})
    assert trader.risk.state is SystemState.HALTED
    assert "單日虧損" in trader.risk.state_reason
    assert trader.book.open_positions() == []


def _trader_at(settings, store, when, inventory=None):
    from app.broker.sim_broker import SimBroker
    from app.core.clock import ManualClock
    from app.scheduler.calendar import TradingCalendar
    from app.trader import Trader

    async def go():
        clock = ManualClock(when - timedelta(minutes=1))
        up, down = limit_prices(500.0)
        specs = {"AAAR1": ContractSpec("AAAR1", "A", 100, 500.0, up, down),
                 "BBBR1": ContractSpec("BBBR1", "B", 100, 900.0, 990.0, 810.0)}
        broker = SimBroker(specs, clock)
        for code, qty in (inventory or {}).items():
            broker.net[code], broker.avg[code] = qty, 500.0
        trader = Trader(settings, broker, clock, store, TradingCalendar(), threaded_broker=False)
        trader.attach_loop()
        clock.set(when)
        await trader.step()
        await trader.drain()
        return trader

    return asyncio.run(go())


def test_inventory_before_open_is_left_alone(settings, store):
    """開盤前帳上有庫存（例如長期持有的股票）：照常交易，只管今天當沖的部分。"""
    trader = _trader_at(settings, store, at(7, 30), inventory={"AAAR1": 3})
    assert trader.risk.state is SystemState.NORMAL
    assert trader.book.open_positions() == []
    assert store.get_setting(f"baseline.{DAY}") == {"AAAR1": 3}
    assert any("開盤前庫存" in m for m in trader.notifier.sent_log)


def test_restart_midday_adopts_todays_position(settings, store):
    """盤中重啟：今天的基準已存在，多出來的部分是本系統的當沖部位，要接管。"""
    store.set_setting(f"baseline.{DAY}", {"AAAR1": 3}, at(7, 30), record=False)
    trader = _trader_at(settings, store, at(10, 0), inventory={"AAAR1": 4})
    pos = trader.book.get("AAAR1")
    assert pos is not None and pos.qty == 1 and pos.side.value == "long" and pos.stop is not None


def test_side_block_rules(settings, store):
    trader = _trader_at(settings, store, at(7, 30))
    from app.core.models import Side
    spec = ContractSpec("AAAR1", day_trade="OnlyBuy")
    assert trader._side_block(spec, Side.LONG) == ""
    assert "不可先賣" in trader._side_block(spec, Side.SHORT)
    assert "不可現股當沖" in trader._side_block(ContractSpec("X", day_trade="No"), Side.LONG)
    settings.trading.allow_short = False
    assert "不做空" in trader._side_block(ContractSpec("Y", day_trade="Yes"), Side.SHORT)


def test_stale_quotes_block_entries(settings, store):
    ticks = flat_ticks(end=time(9, 30))                     # 09:30 之後沒有報價
    run(settings, store, ticks + [Tick("AAAR1", at(13, 44), 500.0, 1)])
    events = store.risk_events(DAY)
    assert any(e["rule"] == "stale" for e in events)


def _stale_broker(monkeypatch, ready_at):
    """07:30 拿到前一個交易日的商品檔（參考價 600），ready_at 之後重新下載才是今天的（500）。"""
    import app.replay as replay
    from app.broker.sim_broker import SimBroker

    class Stale(SimBroker):
        refreshed = []

        def refresh_contracts(self):
            self.refreshed.append(self.clock.now())

        def contract(self, code):
            fresh = bool(self.refreshed) and self.refreshed[-1] >= ready_at
            ref = 500.0 if fresh else 600.0
            up, down = limit_prices(ref)
            spec = ContractSpec(code, code, 100, ref, up, down,
                                update_date=(DAY if fresh else DAY - timedelta(days=1)).isoformat())
            self.specs[code] = spec
            return spec
    Stale.refreshed = []
    monkeypatch.setattr(replay, "SimBroker", Stale)
    return Stale


def test_stale_contracts_are_refreshed_before_open(settings, store, monkeypatch):
    broker = _stale_broker(monkeypatch, at(8, 32))
    seen = {}

    async def snap(trader, _):
        spec = trader.specs["AAAR1"]
        seen[trader.clock.now().strftime("%H:%M")] = (spec.reference, spec.limit_down)
    trader = run(settings, store, flat_ticks(), hooks={at(8, 0): snap, at(8, 31, 30): snap, at(8, 35): snap})
    assert seen["08:00"] == (600.0, 540.0)
    assert seen["08:31"] == (600.0, 0.0)                       # 確認是舊資料：漲跌停不拿來用
    assert seen["08:35"] == (500.0, 450.0)
    assert trader.specs["AAAR1"].multiplier == 100
    assert broker.refreshed[0] == at(8, 30) and len(broker.refreshed) == 3    # 每分鐘一次，成功就停
    assert sum("漲跌停資料還沒更新" in m for m in trader.notifier.sent_log) == 1


def test_failed_contract_refresh_retries_without_blocking(settings, store, monkeypatch):
    broker = _stale_broker(monkeypatch, at(8, 0))
    calls = []

    def boom(self):
        calls.append(self.clock.now())
        if len(calls) < 3:
            raise RuntimeError("下載逾時")
        self.refreshed.append(self.clock.now())
    monkeypatch.setattr(broker, "refresh_contracts", boom)
    trader = run(settings, store, flat_ticks())
    assert len(calls) == 3 and trader.specs["AAAR1"].reference == 500.0
