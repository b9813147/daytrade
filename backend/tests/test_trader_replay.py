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
    assert any("強制平倉時會再試一次" in m for m in trader.notifier.sent_log)
    assert trader.book.open_positions() == []                         # 被拒後鎖住，到收盤前強制平倉才再試
    trades = store.trades(day=DAY)
    assert len(trades) == 1 and trades[0]["exit_ts"] >= at(13, 15).isoformat()
    assert trader.broker.place_calls == 2


def _always_rejected(settings, store, monkeypatch, first_at=None):
    """從 first_at 開始，平倉委託一律被拒。first_at 有給就先手動平倉一次。"""
    from app.broker.base import BrokerRejected
    from app.broker.sim_broker import SimBroker
    calls = []

    def reject(self, req):
        calls.append(self.clock.now())
        raise BrokerRejected("測試拒單")

    monkeypatch.setattr(SimBroker, "place_order", reject)

    async def setup(trader, broker):
        await open_position(trader, broker, "AAAR1", Action.SELL, 1, 500.0)

    async def close(trader, broker):
        await trader.close_position("AAAR1")

    hooks = {at(10, 0, 1): setup}
    if first_at:
        hooks[first_at] = close
    trader = run(settings, store, flat_ticks(), hooks=hooks)
    assert len(trader.book.open_positions()) == 1
    return calls, trader.notifier


def test_flatten_retries_only_once_then_asks_for_help(settings, store, monkeypatch):
    calls, notifier = _always_rejected(settings, store, monkeypatch, at(10, 0, 3))
    assert [c.strftime("%H:%M") for c in calls] == ["10:00", "13:15"]           # 原本一次＋強制平倉再試一次
    assert any("[緊急]" in m and "請立刻手動平倉" in m for m in notifier.sent_log)


def test_first_rejection_during_flatten_is_retried_next_stage(settings, store, monkeypatch):
    calls, notifier = _always_rejected(settings, store, monkeypatch)
    assert [c.strftime("%H:%M") for c in calls] == ["13:15", settings.schedule.flatten_2]
    assert any("[緊急]" in m and "請立刻手動平倉" in m for m in notifier.sent_log)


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


def test_after_close_no_leftover_warnings(settings, store):
    """13:25 起沒有逐筆成交是正常的；收盤後不留警示、不算接近條件，盤後交易也不會出錯。"""
    seen = {}

    async def snap(trader, _):
        s = trader.snapshot()
        seen[trader.clock.now().strftime("%H:%M")] = (s["risk"]["state"], dict(s["risk"]["blocks"]), s["quotes_expected"],
                                                      s["funnel"]["near"])
    ticks = [t for t in flat_ticks(end=time(13, 25))] + [Tick("AAAR1", at(13, 30), 500.0, 5)]
    trader = run(settings, store, ticks, hooks={at(h, m): snap for h, m in ((13, 24), (13, 27), (13, 33), (13, 45))})
    assert not any(e["rule"] == "stale" for e in store.risk_events(DAY))
    assert seen["13:24"][2] is True and seen["13:27"][2] is False
    assert all(not v[1] and v[3] == 0 for v in seen.values())
    assert seen["13:45"][0] == "normal"
    n = len(store.bars("AAAR1", DAY))
    asyncio.run(trader._handle("tick", Tick("AAAR1", at(14, 31), 500.0, 9)))        # 盤後定價交易
    assert len(store.bars("AAAR1", DAY)) == n and trader.feed.last_tick_at == at(13, 30)


def test_real_outage_warning_is_cleared_after_close(settings, store):
    trader = run(settings, store, flat_ticks(end=time(13, 10)) + [Tick("AAAR1", at(13, 44), 500.0, 1)])
    assert any(e["rule"] == "stale" for e in store.risk_events(DAY))    # 盤中真的斷線仍然要警示
    assert "stale" not in trader.risk.blocks


def test_late_signal_notifies_without_order(settings, store):
    """過了最後進場時間：要存、要通知、要出現在總覽，但不能有任何委託。"""
    settings.strategies[0].params["last_entry"] = "09:16"
    ticks = []
    for m in range(0, 90):
        price, vol = (497.0, 40) if m in (40, 41) else (500.0, 10)
        if m < 15:
            price = 500.0 + (2 if m % 2 else -2)
        ticks += [Tick("AAAR1", at(9, 0) + timedelta(minutes=m, seconds=s), price, vol) for s in (1, 20, 40)]
    trader = run(settings, store, ticks)
    rows = store.signals(DAY)
    assert len(rows) == 1 and rows[0]["risk_ok"] in (0, False) and "只通知不下單" in rows[0]["risk_reason"]
    assert not store.orders(DAY) and not store.trades(DAY)
    assert sum("只通知，不下單" in t for t in trader.notifier.sent_log) == 1
    assert trader.snapshot()["signals"][0]["code"] == "AAAR1"


def _two_breakouts(settings, store, capital):
    """兩檔（一筆各約 5 萬）在同一分鐘帶量突破，中間來不及等 60 秒一次的對帳。"""
    settings.trading.capital_twd = capital
    settings.risk.max_margin_usage_pct = 100
    ticks = []
    for m in range(0, 60):
        price, vol = (506.0, 40) if m >= 20 else (500.0 + (2 if m % 2 else -2), 10)
        for s in range(1, 60, 5):
            ticks += [Tick(c, at(9, 0) + timedelta(minutes=m, seconds=s), price, vol) for c in ("AAAR1", "BBBR1")]
    run(settings, store, ticks)
    return sorted((r["code"], bool(r["risk_ok"]), r["risk_reason"]) for r in store.signals(DAY) if r["ts"][11:16] == "09:21")


def test_simultaneous_signals_cannot_exceed_funds(settings, store):
    rows = _two_breakouts(settings, store, 80_000)
    assert len(rows) == 2 and [r[1] for r in rows].count(True) == 1
    assert "可用交易額度" in next(r[2] for r in rows if not r[1])


def test_simultaneous_signals_both_enter_with_enough_funds(settings, store):
    # 兩筆合計約 10.1 萬，剛好夠；第一筆如果被重複計算，第二筆就會被誤擋
    assert [r[1] for r in _two_breakouts(settings, store, 105_000)] == [True, True]


def test_holiday_file_covers_2027():
    from datetime import date
    from app.config import ROOT
    from app.scheduler.calendar import TradingCalendar
    cal = TradingCalendar.from_csv(ROOT / "config" / "holidays.csv")
    assert cal.covers_year(2027) and cal.next_trading_day(date(2026, 12, 31)) == date(2027, 1, 4)
    assert cal.next_trading_day(date(2027, 2, 1)) == date(2027, 2, 11)       # 農曆年前兩天只辦交割，沒有交易
