import asyncio
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.api.auth import Auth
from app.api.server import create_app
from app.config import CostConfig
from app.journal.provider import ShioajiProvider
from app.journal.service import Info, JournalError, JournalService, Provider, QuoteNow, summarize
from app.replay import replay_day, synthetic_ticks
from app.scheduler.calendar import TradingCalendar

from .conftest import DAY, at


class Fake(Provider):
    def __init__(self):
        self.q = {}
        self.day_trade = "Yes"
        self.closes = {}
        self.fail = False
        self.calls = 0

    def set(self, code, bid, ask, ts):
        self.q[code] = QuoteNow(code, bid, ask, bid or ask, ts)

    def info(self, code):
        if code == "TMF":
            return Info("TMF", "微型臺指", "future", 10)
        if code == "9999":
            raise JournalError("找不到股票 9999")
        return Info(code, "甲", "stock", 1000, self.day_trade)

    def quotes(self, codes):
        self.calls += 1
        if self.fail:
            raise JournalError("斷線")
        return {c: self.q[c] for c in codes if c in self.q}

    def day_close(self, code, day):
        return self.closes.get((code, day))


@pytest.fixture
def j(store):
    clock = SimpleNamespace(t=at(9, 30))
    clock.now = lambda: clock.t
    p = Fake()
    p.set("2330", 99.0, 99.1, at(9, 30))
    p.set("TMF", 20000.0, 20002.0, at(9, 30))
    svc = JournalService(store, clock, TradingCalendar(), CostConfig(fee_discount=0.6), p)
    return SimpleNamespace(svc=svc, p=p, clock=clock, store=store)


def test_stock_short_uses_bid_then_ask_and_costs(j):
    t = j.svc.open("2330", "short", 1, "開高轉弱")
    assert t["entry_price"] == 99.0 and t["exit_ts"] is None            # 賣在買價
    j.clock.t = at(10, 0)
    j.p.set("2330", 97.0, 97.1, at(10, 0))
    c = j.svc.close(t["id"])
    assert c["exit_price"] == 97.1 and c["gross"] == 1900.0              # 買在賣價
    fee = (99.0 + 97.1) * 1000 * 0.001425 * 0.6
    assert c["costs"] == pytest.approx(fee + 99000 * 0.0015, abs=0.01)   # 證交稅只收賣出那邊
    assert c["net"] == pytest.approx(c["gross"] - c["costs"], abs=0.01)
    with pytest.raises(JournalError, match="已經平倉"):
        j.svc.close(t["id"])


def test_future_costs_and_editable_fees(j):
    t = j.svc.open("tmf", "long", 2, "大盤轉強")
    assert t["code"] == "TMF" and t["entry_price"] == 20002.0
    j.p.set("TMF", 20100.0, 20101.0, at(9, 40))
    j.svc.set_fees({"TMF": "10"})
    c = j.svc.close(t["id"])
    assert c["gross"] == 98 * 10 * 2
    assert c["costs"] == pytest.approx(2 * 10 * 2 + (20002 + 20100) * 10 * 2 * 0.00002, abs=0.01)
    for bad in ({"TMF": "x"}, {"TMF": -1}, {"XXX": 1}):
        with pytest.raises(JournalError):
            j.svc.set_fees(bad)


def test_entry_rules(j):
    def fails(match, *a, **kw):
        with pytest.raises(JournalError, match=match):
            j.svc.open(*a, **kw)
    fails("理由", "2330", "short", 1, "")
    fails("理由", "2330", "short", 1, "突破開盤區間")                    # 做多的理由不能用在做空
    fails("數量", "2330", "short", 0, "盤感")
    fails("方向", "2330", "x", 1, "盤感")
    fails("停損", "2330", "short", 1, "盤感", stop_pct=50)
    fails("找不到", "9999", "short", 1, "盤感")
    j.p.day_trade = "OnlyBuy"
    fails("不能放空", "2330", "short", 1, "盤感")
    j.p.day_trade = "No"
    fails("不能當沖", "2330", "long", 1, "盤感")
    j.p.day_trade = "Yes"
    j.p.set("2330", 110.0, 0.0, at(9, 30))                              # 鎖漲停：買不到，但可以賣
    fails("買不到", "2330", "long", 1, "盤感")
    assert j.svc.open("2330", "short", 1, "盤感")["entry_price"] == 110.0
    fails("還沒平倉", "2330", "short", 1, "盤感")


@pytest.mark.parametrize("now", [at(8, 59), at(13, 15), at(15, 0), datetime(2027, 1, 9, 10, 0)])
def test_no_entry_outside_hours(j, now):
    j.clock.t = now
    j.p.set("2330", 99.0, 99.1, now)
    with pytest.raises(JournalError):
        j.svc.open("2330", "short", 1, "盤感")


def test_stale_quotes_rejected(j):
    j.p.set("2330", 99.0, 99.1, at(13, 30) - timedelta(days=1))
    with pytest.raises(JournalError, match="今天還沒有成交"):
        j.svc.open("2330", "short", 1, "盤感")
    j.p.set("TMF", 20000.0, 20002.0, at(4, 59))                         # 今天凌晨的夜盤
    with pytest.raises(JournalError, match="今天還沒有成交"):
        j.svc.open("TMF", "short", 1, "盤感")


def test_stop_and_forced_close(j):
    a = j.svc.open("2330", "short", 1, "盤感", stop_pct=1)
    b = j.svc.open("TMF", "long", 1, "盤感")
    assert a["stop"] == 100.0
    assert j.svc.tick() == 0
    j.clock.t = at(9, 50)
    j.p.set("2330", 100.0, 100.5, at(9, 50))
    assert j.svc.tick() == 1
    x = j.store.journal_get(a["id"])
    assert x["exit_reason"] == "停損" and x["exit_price"] == 100.5       # 用實際報價，不是停損價
    j.clock.t = at(13, 28)
    j.p.set("TMF", 19900.0, 19901.0, at(13, 27))
    assert j.svc.tick() == 1
    assert j.store.journal_get(b["id"])["exit_reason"] == "收盤前自動平倉"
    n = j.p.calls
    assert j.svc.tick() == 0 and j.p.calls == n                         # 沒有未平倉就不查行情


def test_locked_limit_up_short_settles_at_close(j):
    t = j.svc.open("2330", "short", 1, "開高轉弱")
    j.clock.t = at(13, 24)
    j.p.set("2330", 108.5, 0.0, at(13, 24))                             # 鎖漲停，沒有賣方
    with pytest.raises(JournalError):
        j.svc.close(t["id"])
    assert j.svc.tick() == 0
    j.clock.t = at(13, 55)
    assert j.svc.tick() == 0                                            # 還查不到收盤價
    j.p.closes[("2330", DAY)] = 108.5
    assert j.svc.tick() == 0                                            # 10 分鐘內不重查
    j.clock.t = at(14, 10)
    assert j.svc.tick() == 1
    x = j.store.journal_get(t["id"])
    assert x["exit_reason"] == "收盤價補結" and x["net"] < -9500


def test_system_down_settles_with_that_days_close(j):
    t = j.svc.open("TMF", "short", 1, "盤感")
    j.p.closes[("TMF", DAY)] = 19950.0
    j.clock.t = at(10, 0) + timedelta(days=1)
    j.p.set("TMF", 21000.0, 21001.0, j.clock.t)
    assert j.svc.tick() == 1
    assert j.store.journal_get(t["id"])["exit_price"] == 19950.0         # 不能用隔天的價格


def test_quote_failure_does_not_break_loop(j):
    j.svc.open("2330", "short", 1, "盤感")
    j.p.fail = True
    assert j.svc.tick() == 0
    assert j.svc.opened()[0]["net_now"] is None


def _rows(nets, reason="盤感", per_day=2):
    out = []
    for i, n in enumerate(nets):
        d = date(2027, 1, 4) + timedelta(days=i // per_day)
        out.append({"trade_date": d.isoformat(), "net": n, "gross": n + 100, "costs": 100, "entry_price": 100.0,
                    "multiplier": 1000, "qty": 1, "reason": reason, "side": "short", "kind": "stock", "name": "甲",
                    "entry_ts": f"{d}T09:30:00", "exit_reason": "手動平倉"})
    return out


def test_verdicts():
    assert summarize([])["verdict"] == "start"
    assert summarize(_rows([500] * 99))["verdict"] == "collecting"
    assert summarize(_rows([500, -100] * 60))["verdict"] == "promising"
    assert summarize(_rows([-100] * 110 + [60000]))["verdict"] == "unclear"      # 只靠一筆大賺
    s = summarize(_rows([-500, 100] * 60))
    assert s["verdict"] == "losing" and s["by_reason"][0]["trades"] == 120 and s["range90"][1] < 0


def test_shioaji_provider_maps_snapshots():
    calls = []
    fut = [SimpleNamespace(code="TMFA7"), SimpleNamespace(code="TMFR1")]
    ts = int((datetime(2027, 1, 5, 9, 30) - datetime(1970, 1, 1)).total_seconds() * 1e9)

    def snapshots(cs, timeout=0):
        calls.append([c.code for c in cs])
        return [SimpleNamespace(code=c.code, buy_price=10.0, sell_price=None, close=10.0, ts=ts) for c in cs]
    api = SimpleNamespace(Contracts=SimpleNamespace(Futures=SimpleNamespace(TMF=fut)), snapshots=snapshots)
    b = SimpleNamespace(name="shioaji", api=api, _resolve=lambda c: SimpleNamespace(code=c),
                        _query_rl=SimpleNamespace(acquire=lambda: None))
    p = ShioajiProvider(SimpleNamespace(broker=SimpleNamespace(name="local-sim", market_data_broker=b)))
    q = p.quotes(["2330", "TMF"])
    assert calls == [["2330", "TMFR1"]] and set(q) == {"2330", "TMF"}
    assert q["TMF"].ts == datetime(2027, 1, 5, 9, 30) and q["TMF"].ask == 0


def test_provider_uses_own_connection_when_trader_is_not_connected():
    main = SimpleNamespace(name="shioaji", api=None, secrets="s")
    clock = SimpleNamespace(t=at(9, 30))
    trader = SimpleNamespace(broker=SimpleNamespace(name="local-sim", market_data_broker=main),
                             clock=SimpleNamespace(now=lambda: clock.t), calendar=TradingCalendar())
    p = ShioajiProvider(trader)
    made, ok = [], [False]

    class Own:
        def __init__(self):
            self.api, self.closed = object(), False
            made.append(self)

        def connect(self):
            if not ok[0]:
                raise RuntimeError("x")

        def close(self):
            self.closed = True
    p._new_broker = lambda m: Own()
    for _ in range(3):                                          # 登入失敗：一分鐘內不重登
        with pytest.raises(JournalError, match="一分鐘後"):
            p._broker()
    assert len(made) == 1
    ok[0], clock.t = True, at(9, 32)
    own = p._broker()
    assert p._broker() is own and len(made) == 2                # 重複使用同一條
    main.api = object()
    assert p._broker() is main and own.closed                   # 系統連上後改用系統的
    main.api, clock.t = None, at(20, 0)
    with pytest.raises(JournalError, match="沒有開盤"):
        p._broker()
    assert p._broker(any_time=True) is made[-1]                 # 補結收盤價不限時段


def test_api_and_isolated_from_trading(settings, store):
    trader = asyncio.run(replay_day(settings, synthetic_ticks({"AAAR1": 500.0, "BBBR1": 1000.0}, DAY), store))
    before = (len(store.orders(DAY)), len(store.trades(day=DAY)))
    app = create_app(trader, Auth("t"))
    client, h = TestClient(app), {"Authorization": "Bearer t"}
    assert client.get("/api/journal").status_code == 401
    trader.clock = SimpleNamespace(now=lambda: at(9, 30))
    svc, fake = app.state.journal, Fake()
    svc.clock, svc.provider = trader.clock, fake
    fake.set("2330", 99.0, 99.1, at(9, 30))
    assert "盤感" in client.get("/api/journal/options", headers=h).json()["reasons"]["short"]
    assert client.get("/api/journal/quote/2330", headers=h).json()["can_enter"] is True
    r = client.post("/api/journal", headers=h, json={"code": "2330", "side": "short", "reason": "盤感"})
    assert r.status_code == 200
    assert client.get("/api/journal", headers=h).json()["open"][0]["net_now"] < 0       # 一進場就先付價差和成本
    assert client.post("/api/journal", headers=h, json={"code": "2330", "side": "short", "reason": "x"}).status_code == 400
    assert client.post(f"/api/journal/{r.json()['id']}/close", headers=h).status_code == 200
    body = client.get("/api/journal", headers=h).json()
    assert body["open"] == [] and body["stats"]["trades"] == 1
    assert client.delete(f"/api/journal/{r.json()['id']}", headers=h).status_code in (404, 405)
    assert (len(store.orders(DAY)), len(store.trades(day=DAY))) == before               # 自動交易的紀錄沒被動到
