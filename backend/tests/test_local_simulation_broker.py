from datetime import datetime

from app.broker.base import Broker, BrokerRejected, OrderRequest
from app.broker.local_simulation import LocalSimulationBroker
from app.broker.shioaji_broker import ShioajiBroker
from app.config import Secrets
from app.core.clock import ManualClock
from app.core.models import Action, ContractSpec, OrderStatus, PriceType, Quote


class DataOnlyBroker(Broker):
    """Fake market data provider whose order and account APIs must never be used."""

    name = "fake-data"

    def __init__(self):
        super().__init__()
        self.order_calls = []

    def connect(self):
        pass

    def close(self):
        pass

    def contract(self, code):
        return ContractSpec(code, multiplier=1000)

    def subscribe(self, codes, underlyings):
        pass

    def place_order(self, req):
        self.order_calls.append("place_order")
        raise AssertionError("Shioaji order API must not be called")

    def cancel_order(self, broker_id):
        self.order_calls.append("cancel_order")
        raise AssertionError("Shioaji order API must not be called")

    def update_price(self, broker_id, price):
        self.order_calls.append("update_price")
        raise AssertionError("Shioaji order API must not be called")

    def query_order(self, broker_id):
        self.order_calls.append("query_order")
        raise AssertionError("Shioaji order API must not be called")

    def positions(self):
        self.order_calls.append("positions")
        raise AssertionError("Shioaji account API must not be called")

    def margin(self):
        self.order_calls.append("margin")
        raise AssertionError("Shioaji account API must not be called")


def test_all_orders_and_account_state_are_local():
    clock = ManualClock(datetime(2026, 12, 24, 10, 0, 0))
    data = DataOnlyBroker()
    broker = LocalSimulationBroker(data, clock, specs={"2330": ContractSpec("2330")})
    broker.contract("2330")
    broker.on_quote(Quote("2330", clock.now(), bid=100, ask=100, bid_volume=10, ask_volume=10))

    request = OrderRequest("L1", "2330", Action.BUY, 1, 99, PriceType.LMT)
    broker_id = broker.place_order(request)
    assert broker.query_order(broker_id).status is OrderStatus.WORKING
    broker.update_price(broker_id, 100)
    assert broker.query_order(broker_id).status is OrderStatus.FILLED
    assert broker.positions()[0].qty == 1
    assert broker.margin().initial_margin > 0

    resting = broker.place_order(OrderRequest("L2", "2330", Action.BUY, 1, 90, PriceType.LMT))
    broker.cancel_order(resting)
    assert broker.query_order(resting).status is OrderStatus.CANCELLED
    assert data.order_calls == []


def test_market_only_shioaji_connection_rejects_order_and_account_apis():
    broker = ShioajiBroker(Secrets(simulation=True), subscribe_trade=False)
    calls = [
        lambda: broker.place_order(OrderRequest("L1", "2330", Action.BUY, 1, 100)),
        lambda: broker.cancel_order("S000001"),
        lambda: broker.update_price("S000001", 100),
        lambda: broker.query_order("S000001"),
        broker.positions,
        broker.margin,
    ]
    for call in calls:
        try:
            call()
        except BrokerRejected as exc:
            assert "僅供行情" in str(exc)
        else:
            raise AssertionError("market-only Shioaji connection must reject trade APIs")


def test_local_simulation_restores_fills_and_advances_order_ids():
    clock = ManualClock(datetime(2026, 12, 24, 10, 0, 0))
    broker = LocalSimulationBroker(DataOnlyBroker(), clock, specs={"2330": ContractSpec("2330")})
    broker.restore_history(
        fills=[
            {"code": "2330", "action": "sell", "qty": 1, "price": 110, "external": 0},
            {"code": "2330", "action": "buy", "qty": 2, "price": 100, "external": 0},
        ],
        orders=[{"broker_id": "S000005"}],
    )

    position = broker.positions()[0]
    assert position.qty == 1
    assert position.avg_price == 100
    assert broker.local.realized == 10_000
    assert broker.place_order(OrderRequest("L3", "2330", Action.BUY, 1, 90, PriceType.LMT)) == "S000006"


def test_simulation_restart_marks_unrestored_working_orders_cancelled(store):
    from datetime import date

    day = date(2026, 12, 24)
    now = datetime(2026, 12, 24, 10, 0, 0)
    store.upsert_order({
        "local_id": "L1", "broker_id": "S000001", "trade_date": day.isoformat(), "code": "2330",
        "action": "buy", "qty": 1, "price": 100, "price_type": "LMT", "purpose": "entry",
        "status": "working", "filled_qty": 0, "created_at": now.isoformat(), "updated_at": now.isoformat(),
        "history": [{"ts": now.isoformat(), "from": "sent", "to": "working"}],
    })
    store.upsert_order({
        "local_id": "L2", "broker_id": "S000002", "trade_date": day.isoformat(), "code": "2330",
        "action": "buy", "qty": 1, "price": 100, "price_type": "LMT", "purpose": "entry",
        "status": "filled", "filled_qty": 1, "created_at": now.isoformat(), "updated_at": now.isoformat(),
        "history": [],
    })

    assert store.cancel_open_orders_on_restart(day, now) == 1
    orders = {order["local_id"]: order for order in store.orders(day)}
    assert orders["L1"]["status"] == "cancelled"
    assert orders["L1"]["history"][-1]["to"] == "cancelled"
    assert orders["L2"]["status"] == "filled"
