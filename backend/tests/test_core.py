from datetime import date

import pytest

from app.config import ScheduleConfig
from app.core.models import Action, OrderStatus, PriceType, Tick
from app.core.prices import add_ticks, limit_prices, round_to_tick, tick_size, ticks_between
from app.execution.orders import InvalidTransition, Order, Purpose
from app.market.bars import BarBuilder
from app.market.feed import MarketFeed
from app.scheduler.calendar import TradingCalendar
from app.scheduler.session import Phase, SessionSchedule

from .conftest import DAY, at


# ---- 價格跳動 ----
def test_tick_sizes_and_boundaries():
    assert tick_size(9.99) == 0.01
    assert tick_size(10) == 0.05
    assert tick_size(499.5) == 0.5
    assert tick_size(500) == 1.0
    assert add_ticks(49.95, 1) == 50.0
    assert add_ticks(50.0, 1) == 50.1
    assert add_ticks(50.0, -1) == 49.95
    assert add_ticks(1000.0, -1) == 999.0
    assert add_ticks(1000.0, 1) == 1005.0
    assert ticks_between(49.9, 50.2) == 4
    assert ticks_between(50.2, 49.9) == -4
    assert round_to_tick(503.3) == 503.0
    up, down = limit_prices(600.0)
    assert (up, down) == (660.0, 540.0)


# ---- 委託狀態機 ----
def test_order_state_machine():
    o = Order("L1", "AAAR1", Action.BUY, 2, 500.0, PriceType.LMT, Purpose.ENTRY, at(9, 10))
    o.transition(OrderStatus.SENT, at(9, 10))
    o.transition(OrderStatus.WORKING, at(9, 10))
    assert o.apply_fill(1, 500.0, at(9, 11)) == 1
    assert o.status is OrderStatus.PARTIAL
    assert o.apply_fill(5, 502.0, at(9, 11)) == 1          # 超過剩餘量的部分不計
    assert o.status is OrderStatus.FILLED
    assert o.avg_fill_price == 501.0
    with pytest.raises(InvalidTransition):
        o.transition(OrderStatus.WORKING, at(9, 12))


def test_order_cannot_skip_sent():
    o = Order("L2", "AAAR1", Action.SELL, 1, 500.0, PriceType.LMT, Purpose.STOP, at(9, 10))
    with pytest.raises(InvalidTransition):
        o.transition(OrderStatus.WORKING, at(9, 10))


# ---- 交易日曆與時段 ----
def test_calendar(tmp_path):
    p = tmp_path / "h.csv"
    p.write_text("# 註解\ndate,name\n2027-01-06,測試假日\n", encoding="utf-8")
    cal = TradingCalendar.from_csv(p)
    assert cal.is_trading_day(DAY)
    assert not cal.is_trading_day(date(2027, 1, 6))
    assert not cal.is_trading_day(date(2027, 1, 9))          # 週六
    assert cal.next_trading_day(DAY) == date(2027, 1, 7)
    assert cal.covers_year(2027) and not cal.covers_year(2028)


def test_phases():
    s = SessionSchedule(ScheduleConfig())
    assert s.phase_at(at(7, 0)) is Phase.CLOSED
    assert s.phase_at(at(8, 50)) is Phase.FUTURES_OPEN
    assert s.phase_at(at(9, 4, 59)) is Phase.STOCK_OPEN
    assert s.phase_at(at(9, 5)) is Phase.TRADING and Phase.TRADING.allows_entry
    assert s.phase_at(at(13, 0)) is Phase.EXIT_ONLY and not Phase.EXIT_ONLY.allows_entry
    assert s.phase_at(at(13, 19)) is Phase.FLATTEN_2
    assert s.phase_at(at(13, 22)) is Phase.FLATTEN_3          # 13:25 收盤集合競價前就要平完
    assert s.phase_at(at(13, 36)) is Phase.VERIFY
    assert s.phase_at(at(19, 0)) is Phase.CLOSED


def test_schedule_must_be_ordered():
    with pytest.raises(ValueError):
        SessionSchedule(ScheduleConfig(exit_only="13:30", flatten_1="13:20"))


# ---- K 棒與 VWAP ----
def test_bar_builder_and_flush():
    b = BarBuilder("A")
    assert b.on_tick(Tick("A", at(9, 0, 1), 100, 2)) == []
    b.on_tick(Tick("A", at(9, 0, 30), 102, 1))
    done = b.on_tick(Tick("A", at(9, 1, 5), 101, 1))
    assert len(done) == 1 and (done[0].open, done[0].high, done[0].close, done[0].volume) == (100, 102, 102, 3)
    assert b.flush(at(9, 1, 59)) is None
    assert b.flush(at(9, 2)).close == 101


def test_feed_vwap_starts_at_stock_open_and_skips_simtrade():
    f = MarketFeed()
    f.on_tick(Tick("A", at(8, 50), 90, 100))                 # 09:00 前不算 VWAP
    f.on_tick(Tick("A", at(9, 0, 1), 100, 1, simtrade=True))  # 試撮不算
    f.on_tick(Tick("A", at(9, 0, 2), 100, 1))
    f.on_tick(Tick("A", at(9, 0, 3), 110, 1))
    assert f.vwap("A") == 105
    assert f.seconds_since_tick(at(9, 0, 13)) == 10


def test_old_futures_settings_still_load(tmp_path):
    from app.config import load_settings
    p = tmp_path / "s.yaml"
    p.write_text("trading: {octype: Auto}\ncosts: {fee_per_contract: 20}\nwatchlist:\n  - {code: 2330}\n",
                 encoding="utf-8")
    s = load_settings(p)
    assert s.watchlist[0].code == "2330"                      # 沒加引號的數字也會轉成字串
    assert s.costs.fee_rate == 0.001425
