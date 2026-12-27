from datetime import timedelta

from app.config import CostConfig, RiskConfig
from app.core.models import Action, BrokerPosition, Side, SystemState
from app.position.book import PositionBook
from app.risk.manager import EntryContext, RiskManager
from app.strategy.orb_vwap import OrbVwapStrategy

from .conftest import DAY, at, bar, spec


def ctx(**kw):
    base = dict(now=at(10, 0), phase_allows_entry=True, open_positions=0, has_position_in_code=False,
                slippage_ticks=0, best_level_qty=5, volume_5m=100, margin_usage_pct=10.0, code="AAAR1")
    base.update(kw)
    return EntryContext(**base)


def rm(**cfg):
    r = RiskManager(RiskConfig(**cfg), capital=1_000_000)
    r.reset_day(DAY)
    return r


# ---- 風控 ----
def test_entry_rules():
    r = rm()
    assert r.check_entry(ctx()).ok
    assert "時段" in r.check_entry(ctx(phase_allows_entry=False)).reason
    assert "滑價" in r.check_entry(ctx(slippage_ticks=3)).reason
    assert "掛單量" in r.check_entry(ctx(best_level_qty=1)).reason
    assert "成交量" in r.check_entry(ctx(volume_5m=5)).reason
    assert "同時持倉" in r.check_entry(ctx(open_positions=3)).reason
    assert "交易額度" in r.check_entry(ctx(margin_usage_pct=60)).reason
    assert "可用交易額度" in r.check_entry(ctx(order_value=600_000, available_funds=500_000)).reason
    assert "不可先賣" in r.check_entry(ctx(side_block="2330 只能先買後賣，不可先賣")).reason
    assert "同一標的" in r.check_entry(ctx(has_position_in_code=True)).reason


def test_daily_loss_halts_for_the_day():
    r = rm(max_daily_loss_pct=2.0)
    assert not r.update_pnl(-10_000, -9_000, at(10, 0))
    assert r.update_pnl(-15_000, -5_000, at(10, 1))            # 2% of 1,000,000
    assert r.state is SystemState.HALTED and r.halted_date == DAY
    r.reset_day(DAY, halted_date=DAY)                          # 當天重啟仍然是停止
    assert r.state is SystemState.HALTED
    r.reset_day(DAY + timedelta(days=1), halted_date=DAY)      # 隔天恢復
    assert r.state is SystemState.NORMAL


def test_consecutive_losses_pause_and_stops_per_code():
    r = rm(max_consecutive_losses=2, pause_minutes=30, max_stops_per_code=2)
    r.on_trade_closed("AAAR1", -100, True, at(10, 0))
    r.on_trade_closed("AAAR1", -100, True, at(10, 5))
    assert "暫停" in r.check_entry(ctx(now=at(10, 10))).reason
    assert "停損" in r.check_entry(ctx(now=at(10, 40))).reason      # 暫停結束，但這檔已停損 2 次
    assert r.check_entry(ctx(now=at(10, 40), code="BBBR1")).ok


def test_order_rate_limit_halts():
    r = rm(max_orders_per_minute=3)
    assert all(r.record_order(at(10, 0, i)) for i in range(3))
    assert not r.record_order(at(10, 0, 30))
    assert r.state is SystemState.HALTED


def test_blocks_make_exit_only():
    r = rm()
    r.block("stale", "報價中斷")
    assert r.effective_state is SystemState.EXIT_ONLY and not r.check_entry(ctx()).ok
    r.unblock("stale")
    assert r.check_entry(ctx()).ok


def test_intraday_params_only_stricter():
    r = rm()
    assert r.check_param_change("max_daily_loss_pct", 1.0, intraday=True) is None
    assert "保守" in r.check_param_change("max_daily_loss_pct", 3.0, intraday=True)
    assert r.check_param_change("max_daily_loss_pct", 3.0, intraday=False) is None
    assert "保守" in r.check_param_change("min_volume_5m", 1, intraday=True)
    assert "不認得" in r.check_param_change("nope", 1, intraday=False)


# ---- 持倉簿 ----
def test_book_pnl_with_costs_and_reconcile():
    book = PositionBook(CostConfig(fee_rate=0.001425, fee_discount=0.5, fee_min=20, tax_rate=0.0015))
    book.specs["AAAR1"] = spec(mult=1000)
    book.apply_fill("AAAR1", Action.BUY, 1, 500.0, at(9, 30), stop=495.0, target=510.0)
    assert book.get("AAAR1").side is Side.LONG
    closed = book.apply_fill("AAAR1", Action.SELL, 1, 510.0, at(10, 0))
    t = closed[0]
    assert t.gross == 10000.0
    # 買：手續費 500,000 × 0.1425% × 0.5；賣：手續費 + 證交稅 0.15%（只有賣出收）
    buy_fee, sell_fee, tax = 500000 * 0.001425 * 0.5, 510000 * 0.001425 * 0.5, 510000 * 0.0015
    assert round(t.costs, 2) == round(buy_fee + sell_fee + tax, 2)
    small = PositionBook(CostConfig(fee_rate=0.001425, fee_discount=0.28, fee_min=20, tax_rate=0.0015))
    small.specs["CHEAP"] = spec("CHEAP", mult=1000)
    small.apply_fill("CHEAP", Action.BUY, 1, 10.0, at(9, 30))
    assert small.total_costs == 20                                  # 手續費不到 20 元以 20 元計
    assert round(book.realized_net, 2) == round(t.net, 2)
    assert book.get("AAAR1") is None
    # 券商有、本地沒有 → 接管
    mism = book.reconcile([BrokerPosition("BBBR1", Side.SHORT, 1, 800.0)])
    assert mism[0].local == 0 and mism[0].broker == -1
    adopted = book.adopt_broker([BrokerPosition("BBBR1", Side.SHORT, 1, 800.0)], at(10, 5), 1.5)
    assert adopted == ["BBBR1"] and book.get("BBBR1").stop == 812.0


# ---- 策略 ----
class Ctx:
    def __init__(self, vwap):
        self._vwap = vwap

    def vwap(self, code):
        return self._vwap


def test_orb_vwap_long_signal_and_levels():
    s = OrbVwapStrategy({"or_minutes": 3, "vol_lookback": 3, "vol_mult": 1.5, "stop_pct": 1.0, "reward_risk": 2.0})
    c = Ctx(vwap=502.0)
    assert s.on_bar(bar("A", 8, 59, 500, 510, 490, 505, 50), c, False) is None   # 09:00 前不算
    for m, (hi, lo) in enumerate([(503, 500), (505, 499), (504, 501)]):
        assert s.on_bar(bar("A", 9, m, 501, hi, lo, 502, 10), c, False) is None
    assert s.on_bar(bar("A", 9, 3, 502, 504, 502, 504, 10), c, False) is None     # 沒突破
    sig = s.on_bar(bar("A", 9, 4, 504, 507, 504, 506, 30), c, False)
    assert sig is not None and sig.side is Side.LONG
    assert sig.stop == 501.0                    # max(區間低點 499, 506×0.99=500.94→501)
    assert sig.target == 516.0                  # 506 + 2 × 5
    assert s.on_bar(bar("A", 9, 5, 506, 509, 506, 508, 40), c, False) is None     # 每檔一天一次
    s.on_signal_result(sig, accepted=False)     # 被風控擋下，還回進場次數
    assert s.on_bar(bar("A", 9, 6, 508, 510, 508, 509, 60), c, False) is not None


def test_orb_vwap_short_needs_below_vwap():
    s = OrbVwapStrategy({"or_minutes": 2, "vol_lookback": 2})
    for m in range(2):
        s.on_bar(bar("A", 9, m, 500, 502, 498, 500, 10), Ctx(500), False)
    assert s.on_bar(bar("A", 9, 2, 498, 498, 495, 496, 40), Ctx(495.0), False) is None   # 收在 VWAP 之上
    sig = s.on_bar(bar("A", 9, 3, 496, 496, 493, 494, 40), Ctx(497.0), False)
    assert sig.side is Side.SHORT and sig.stop > sig.price > sig.target


def test_zero_turns_off_daily_loss_and_consecutive_pause():
    r = rm(max_daily_loss_pct=0, max_consecutive_losses=0)
    assert not r.update_pnl(0, 0, at(9, 30))                   # 0 不會一開盤就停止
    assert not r.update_pnl(-900_000, 0, at(10, 0))
    for m in range(5):
        r.on_trade_closed(f"C{m}", -100, False, at(10, m))
    assert r.check_entry(ctx(now=at(10, 10))).ok               # 不會因連虧暫停
    # 0 = 關閉：盤後可以設，盤中不行（等於放寬）
    r2 = rm()
    assert r2.check_param_change("max_daily_loss_pct", 0, intraday=False) is None
    assert "保守" in r2.check_param_change("max_daily_loss_pct", 0, intraday=True)
    assert "保守" in r2.check_param_change("max_consecutive_losses", 0, intraday=True)
    assert "大於 0" in r2.check_param_change("max_trades_per_day", 0, intraday=False)
    r3 = rm(max_daily_loss_pct=0)
    assert r3.check_param_change("max_daily_loss_pct", 2.0, intraday=True) is None   # 從關閉改成有上限 = 更保守


class SpecCtx(Ctx):
    def __init__(self, vwap, limit_up=0.0, limit_down=0.0):
        super().__init__(vwap)
        self._spec = spec("A")
        self._spec.limit_up, self._spec.limit_down = limit_up, limit_down

    def spec(self, code):
        return self._spec


def _short_signal(params, c):
    s = OrbVwapStrategy({"or_minutes": 2, "vol_lookback": 2, **params})
    for m in range(2):
        s.on_bar(bar("A", 9, m, 100, 102, 99, 100, 10), c, False)
    return s, s.on_bar(bar("A", 9, 2, 99, 99, 97, 98, 40), c, False)


def test_orb_vwap_stocksell_style_stop_and_fixed_target():
    # 結構停損 = 區間高點 102 × 1.03 = 105.06；百分比停損 98 × 1.03 = 100.94 → 取近的 100.94
    _, sig = _short_signal({"stop_pct": 3, "stop_buffer_pct": 3, "take_profit_pct": 5}, SpecCtx(99.0))
    assert sig.stop == 100.5 or sig.stop == 101.0              # 對齊跳動（100 以上 0.5 一檔）
    assert sig.target == 93.1                                  # 98 × 0.95
    # 沒有緩衝時是原本的行為：停損 = min(100.94, 102)
    _, sig0 = _short_signal({"stop_pct": 3}, SpecCtx(99.0))
    assert sig0.stop == round(sig0.stop, 2) and sig0.stop <= 101.0


def test_orb_vwap_target_capped_at_limit_and_rr_filter():
    c = SpecCtx(99.0, limit_up=110.0, limit_down=95.0)
    _, sig = _short_signal({"stop_pct": 3, "take_profit_pct": 5}, c)
    assert sig.target == 95.1                                  # 跌停 95 再上一檔
    _, none = _short_signal({"stop_pct": 3, "take_profit_pct": 5, "min_reward_risk": 1.5}, c)
    assert none is None                                        # (98-95.1)/(~2.9) < 1.5，不進場
    _, flat = _short_signal({}, SpecCtx(99.0, limit_up=110.0, limit_down=98.0))
    assert flat is None                                        # 停利上限在進場價之上，沒有獲利空間


class _P:
    def __init__(self, side, avg_price, stop):
        self.side, self.avg_price, self.stop = side, avg_price, stop


def test_orb_vwap_breakeven_stop():
    s = OrbVwapStrategy({"breakeven_trigger_pct": 3})
    p = _P(Side.SHORT, 100.0, 103.0)
    assert s.adjust_stop(p, bar("A", 9, 30, 98, 98, 97.5, 97.5, 10), Ctx(99)) is None   # 賺 2.5%
    assert s.adjust_stop(p, bar("A", 9, 31, 97.5, 97.5, 96.9, 97.0, 10), Ctx(99)) == 100.0
    p.stop = 100.0
    assert s.adjust_stop(p, bar("A", 9, 32, 97, 97, 95, 95.0, 10), Ctx(99)) is None     # 已經保本，不再動
    assert OrbVwapStrategy().adjust_stop(_P(Side.LONG, 100.0, 99.0),
                                         bar("A", 9, 33, 110, 110, 110, 110, 10), Ctx(99)) is None  # 預設關閉
