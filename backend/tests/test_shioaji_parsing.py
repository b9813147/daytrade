"""Shioaji 回呼解析（不連線，用假的回報資料）。實際欄位以你帳號上的回報為準，上線前請用 check 與模擬環境確認。"""
from types import SimpleNamespace

from app.broker.base import BrokerListener
from app.broker.shioaji_broker import ShioajiBroker, merge_positions
from app.config import Secrets
from app.core.models import Action, OrderStatus, Side


class Rec(BrokerListener):
    def __init__(self):
        self.fills, self.updates, self.ticks, self.quotes = [], [], [], []

    def on_fill(self, f):
        self.fills.append(f)

    def on_order_update(self, u):
        self.updates.append(u)

    def on_tick(self, t):
        self.ticks.append(t)

    def on_quote(self, q):
        self.quotes.append(q)


def broker():
    b = ShioajiBroker(Secrets())
    b.set_listener(Rec())
    return b


def test_order_and_deal_callbacks():
    b = broker()
    stat_order = SimpleNamespace(name="StockOrder")
    stat_deal = SimpleNamespace(name="StockDeal")
    b._on_order(stat_order, {"operation": {"op_type": "New", "op_code": "00", "op_msg": ""}, "order": {"id": "abc123"}})
    b._on_order(stat_order, {"operation": {"op_type": "New", "op_code": "88", "op_msg": "無當沖資格"},
                             "order": {"id": "zzz"}})
    b._on_order(stat_order, {"operation": {"op_type": "Cancel", "op_code": "00", "op_msg": ""}, "order": {"id": "abc123"}})
    b._on_order(stat_deal, {"trade_id": "abc123", "action": "Buy", "code": "2330", "order_lot": "Common",
                            "price": 1050.0, "quantity": 1, "ts": 1798074000})
    b._on_order(stat_deal, {"trade_id": "manual1", "action": SimpleNamespace(name="Sell"), "code": "2330",
                            "price": 1049.0, "quantity": 2, "ts": 1798074001})
    b._on_order(stat_deal, {"trade_id": "odd", "action": "Buy", "code": "2330", "order_lot": "IntradayOdd",
                            "price": 1049.0, "quantity": 5, "ts": 1798074002})          # 零股不算
    rec = b.listener
    assert [u.status for u in rec.updates] == [OrderStatus.WORKING, OrderStatus.FAILED, OrderStatus.CANCELLED]
    assert rec.updates[1].message == "無當沖資格"
    assert len(rec.fills) == 2
    assert rec.fills[0].code == "2330" and rec.fills[0].action is Action.BUY and rec.fills[0].broker_id == "abc123"
    assert rec.fills[1].action is Action.SELL and rec.fills[1].qty == 2
    assert rec.fills[0].ts.year == 2026


def test_tick_filters_odd_lot_and_bidask_simtrade():
    b = broker()
    b._on_tick(None, {"code": "2330", "datetime": None, "close": 1000.0, "volume": 3, "intraday_odd": False})
    b._on_tick(None, {"code": "2330", "datetime": None, "close": 1000.0, "volume": 30, "intraday_odd": True})
    b._on_bidask(None, {"code": "2330", "datetime": None, "bid_price": [999.0], "ask_price": [1000.0],
                        "bid_volume": [5], "ask_volume": [7]})
    b._on_bidask(None, {"code": "2330", "datetime": None, "bid_price": [1.0], "ask_price": [2.0],
                        "bid_volume": [1], "ask_volume": [1], "simtrade": True})
    rec = b.listener
    assert len(rec.ticks) == 1 and rec.ticks[0].volume == 3
    assert len(rec.quotes) == 1 and rec.quotes[0].ask == 1000.0


def test_merge_positions_nets_long_and_short():
    out = merge_positions([("2330", Side.LONG, 3, 1000.0, 1010.0, 0), ("2330", Side.SHORT, 1, 1005.0, 1010.0, 0),
                           ("2317", Side.SHORT, 2, 200.0, 199.0, 0), ("2303", Side.LONG, 1, 50.0, 50.0, 0),
                           ("2303", Side.SHORT, 1, 51.0, 50.0, 0)])
    by = {p.code: p for p in out}
    assert by["2330"].side is Side.LONG and by["2330"].qty == 2 and by["2330"].avg_price == 1000.0
    assert by["2317"].side is Side.SHORT and by["2317"].qty == 2
    assert "2303" not in by


def test_bad_callback_never_raises():
    b = broker()
    b._on_order(SimpleNamespace(name="StockDeal"), None)
    b._on_tick(None, None)
