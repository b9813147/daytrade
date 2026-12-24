import asyncio
from datetime import date, datetime
from types import SimpleNamespace

import pytest

from app.broker.base import BrokerAuthorizationError, BrokerError, BrokerRejected, OrderRequest
from app.broker.shioaji_broker import ShioajiBroker
from app.config import CostConfig, RiskConfig, Secrets, TradingConfig
from app.core.models import Action, PriceType
from app.execution.executor import ExecutionService
from app.execution.orders import Order, Purpose


def _broker_with_place_error(error):
    broker = ShioajiBroker(Secrets())
    broker._contracts["2330"] = object()
    broker._sj = SimpleNamespace(constant=SimpleNamespace(
        Action=SimpleNamespace(Buy="Buy", Sell="Sell"),
        StockPriceType=SimpleNamespace(MKT="MKT", LMT="LMT"),
        OrderType=SimpleNamespace(IOC="IOC", ROD="ROD"),
        StockOrderLot=SimpleNamespace(Common="Common"),
        StockOrderCond=SimpleNamespace(Cash="Cash"),
    ))

    def place_order(*args, **kwargs):
        raise error

    broker.api = SimpleNamespace(stock_account=object(), Order=lambda **kwargs: kwargs, place_order=place_order)
    return broker


def _request():
    return OrderRequest("local-1", "2330", Action.BUY, 1, 100.0, PriceType.LMT)


def test_explicit_shioaji_signature_rejection_is_not_unknown():
    broker = _broker_with_place_error(
        RuntimeError("request code: 406, detail: Please sign TEST-DOCUMENT first.")
    )

    with pytest.raises(BrokerAuthorizationError, match="API 要求先完成下單文件簽署"):
        broker.place_order(_request())


def test_transport_error_stays_unknown_and_is_not_rejected():
    broker = _broker_with_place_error(TimeoutError("request timed out"))

    with pytest.raises(BrokerError, match="request timed out") as exc:
        broker.place_order(_request())

    assert not isinstance(exc.value, BrokerRejected)


def test_orders_displays_known_406_rejections_as_failed(store):
    now = datetime(2026, 12, 24, 10, 54)
    store.upsert_order({
        "local_id": "local-406", "trade_date": "2026-12-24", "code": "2330", "action": "buy",
        "qty": 1, "price": 100.0, "price_type": "LMT", "purpose": "entry", "status": "sent",
        "filled_qty": 0, "created_at": now, "updated_at": now,
        "note": "送出結果不明：place_order code: 406, detail: Please sign TEST-DOCUMENT first.",
    })

    order = store.orders(date(2026, 12, 24))[0]

    assert order["status"] == "failed"
    assert order["note"] == "券商拒絕委託：API 下單文件尚未簽署。"


def test_executor_marks_authorization_rejection_failed_and_blocks_entries(store):
    now = datetime(2026, 12, 24, 10, 54)

    class Clock:
        def now(self):
            return now

    class Risk:
        def __init__(self):
            self.blocks = {}

        def record_order(self, ts):
            return True

        def block(self, key, reason):
            self.blocks[key] = reason

    class Bus:
        def publish(self, *args, **kwargs):
            pass

    class Notifier:
        def __init__(self):
            self.messages = []

        async def urgent(self, message):
            self.messages.append(message)

    class Broker:
        def place_order(self, request):
            raise BrokerAuthorizationError("永豐 API 要求先完成下單文件簽署")

    async def call(fn, *args):
        return fn(*args)

    risk = Risk()
    notifier = Notifier()
    service = ExecutionService(
        Broker(), Clock(), risk, object(), store, Bus(), notifier, TradingConfig(), RiskConfig(), CostConfig(),
        call, lambda code: (100.0, 100.0), {},
    )
    order = Order("local-auth", "2330", Action.BUY, 1, 100.0, PriceType.LMT, Purpose.ENTRY, now)

    result = asyncio.run(service.submit(order))

    assert result.status.value == "failed"
    assert "broker_authorization" in risk.blocks
    assert "暫停新進場" in notifier.messages[0]
    assert store.orders(date(2026, 12, 24))[0]["status"] == "failed"
