import asyncio
from datetime import timedelta

from fastapi.testclient import TestClient

from app.api.auth import Auth
from app.api.server import create_app
from app.core.models import ContractSpec
from app.replay import replay_day, synthetic_ticks
from backtest.engine import BacktestEngine, split_result

from .conftest import DAY, at, bar


def make_day(code, day, trend_up=True):
    """09:00-09:14 盤整，09:15 帶量突破，之後一路走。"""
    bars = []
    for m in range(15):
        bars.append(bar(code, 9, m, 500, 502, 498, 500, 10, day=day))
    price = 500.0
    for m in range(15, 260):
        h, mm = 9 + (m // 60), m % 60
        step = 1.0 if trend_up else -1.0
        o, c = price, price + (4 * step if m == 15 else step)     # 09:15 帶量突破區間
        vol = 40 if m == 15 else 10
        bars.append(bar(code, h, mm, o, max(o, c), min(o, c), c, vol, day=day))
        price = c
    return bars


def test_backtest_trend_day_hits_target_and_costs_counted(settings):
    specs = {"AAAR1": ContractSpec("AAAR1", multiplier=100)}
    days = {DAY: make_day("AAAR1", DAY), DAY + timedelta(days=1): make_day("AAAR1", DAY + timedelta(days=1), False)}
    res = BacktestEngine(settings, specs).run(days)
    assert len(res.trades) == 2
    long, short = res.trades
    assert long.side == "long" and long.exit_reason == "停利" and long.net > 0
    assert short.side == "short" and short.costs > 0
    assert long.entry_ts == at(9, 16).isoformat()            # 訊號在 09:15 收棒，下一根開盤進場
    summary = split_result(res, DAY)
    assert summary["train"]["trades"] == 1 and summary["validation"]["trades"] == 1


def test_backtest_forced_exit_at_1315(settings):
    settings.strategies[0].params["reward_risk"] = 50            # 停利遠到碰不到
    settings.strategies[0].params["vwap_exit_buffer_pct"] = 50
    specs = {"AAAR1": ContractSpec("AAAR1", multiplier=100)}
    bars = make_day("AAAR1", DAY)
    bars = [b for b in bars if b.start < at(9, 30)]
    price = bars[-1].close
    t = at(9, 30)
    while t < at(13, 45):                                         # 之後橫盤
        bars.append(bar("AAAR1", t.hour, t.minute, price, price + 1, price - 1, price, 10))
        t += timedelta(minutes=1)
    res = BacktestEngine(settings, specs).run({DAY: bars})
    assert len(res.trades) == 1 and res.trades[0].exit_reason == "強制平倉"
    assert res.trades[0].exit_ts == at(13, 15).isoformat()


def _client(settings, store, totp=""):
    trader = asyncio.run(replay_day(settings, synthetic_ticks({"AAAR1": 500.0, "BBBR1": 1000.0}, DAY), store))
    return TestClient(create_app(trader, Auth("secret-token", totp))), trader


def test_api_requires_token(settings, store):
    client, _ = _client(settings, store)
    assert client.get("/api/status").status_code == 401
    assert client.get("/api/status", headers={"Authorization": "Bearer wrong"}).status_code == 401
    r = client.get("/api/status", headers={"Authorization": "Bearer secret-token"})
    assert r.status_code == 200 and r.json()["mode"] == "simulation"
    assert client.get("/api/health").status_code == 200


def test_api_settings_need_totp_and_only_stricter(settings, store):
    import pyotp
    secret = pyotp.random_base32()
    client, trader = _client(settings, store, totp=secret)
    h = {"Authorization": "Bearer secret-token"}
    body = {"key": "max_daily_loss_pct", "value": 1.0}
    assert client.post("/api/settings", json=body, headers=h).status_code == 403
    h2 = {**h, "X-TOTP": pyotp.TOTP(secret).now()}
    r = client.post("/api/settings", json=body, headers=h2)
    assert r.status_code == 200 and trader.risk.cfg.max_daily_loss_pct == 1.0
    assert store.get_setting("risk.max_daily_loss_pct") == 1.0
    # 回放結束時是盤後，可以放寬；改成盤中就只能更保守
    from app.scheduler.session import Phase
    trader.phase = Phase.TRADING
    r = client.post("/api/settings", json={"key": "max_daily_loss_pct", "value": 5.0}, headers=h2)
    assert r.status_code == 400 and "保守" in r.json()["detail"]


def test_api_dangerous_actions_need_confirm(settings, store):
    client, _ = _client(settings, store)
    h = {"Authorization": "Bearer secret-token"}
    assert client.post("/api/emergency-stop", json={}, headers=h).status_code == 400
    assert client.post("/api/positions/AAAR1/close", json={}, headers=h).status_code == 400
    r = client.get("/api/performance?days=30", headers=h)
    assert r.status_code == 200 and "summary" in r.json()
    r = client.get("/api/symbols/AAAR1", headers=h)
    assert r.status_code == 200 and r.json()["bars"]


def _write_bars(path, days):
    import csv
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["datetime", "code", "open", "high", "low", "close", "volume"])
        for bars in days:
            for b in bars:
                w.writerow([b.start.isoformat(), b.code, b.open, b.high, b.low, b.close, b.volume])


def test_backtest_page_api(settings, store):
    client, _ = _client(settings, store)
    h = {"Authorization": "Bearer secret-token"}
    assert client.get("/api/backtest/options").status_code == 401
    day2 = DAY + timedelta(days=1)
    _write_bars(settings.data_path / "bars" / "AAAR1-test.csv", [make_day("AAAR1", DAY), make_day("AAAR1", day2, False)])

    opt = client.get("/api/backtest/options", headers=h).json()
    assert opt["files"][0]["name"] == "AAAR1-test.csv" and opt["files"][0]["trading_days"] == 2
    assert opt["strategies"][0]["name"] == "orb_vwap" and opt["can_fetch"] is False

    body = {"file": "AAAR1-test.csv", "split": DAY.isoformat(), "params": {"orb_vwap": {"reward_risk": "2"}}}
    r = client.post("/api/backtest/run", json=body, headers=h)
    assert r.status_code == 200, r.text
    res = r.json()
    assert len(res["trades"]) == 2 and res["summary"]["train"]["trades"] == 1
    assert [d["trade_date"] for d in res["daily"]] == [DAY.isoformat(), day2.isoformat()]
    assert res["meta"]["multipliers"] == {"AAAR1": 100}                 # 監控清單有填就用清單的

    # 過去的報表看得到，內容一致
    opt = client.get("/api/backtest/options", headers=h).json()
    name = res["meta"]["report"]
    assert opt["reports"][0]["name"] == name
    again = client.get(f"/api/backtest/reports/{name}", headers=h).json()
    assert again["summary"] == res["summary"] and again["trades"][0]["net"] == res["trades"][0]["net"]

    # 參數與檔名檢查
    bad = client.post("/api/backtest/run", json={**body, "params": {"orb_vwap": {"nope": 1}}}, headers=h)
    assert bad.status_code == 400 and "nope" in bad.json()["detail"]
    assert client.post("/api/backtest/run", json={"file": "../t.db"}, headers=h).status_code == 400
    assert client.get("/api/backtest/reports/backtest-nope", headers=h).status_code == 404
    r = client.post("/api/backtest/fetch", json={"code": "2330", "start": "2027-01-01", "end": "2027-01-31"}, headers=h)
    assert r.status_code == 400 and "Shioaji" in r.json()["detail"]


def test_write_kbars_keeps_regular_session_only(tmp_path):
    from datetime import datetime
    from backtest.service import write_kbars

    def ns(h, m):            # Shioaji：台北時間當 UTC，K 棒結束時間
        return int((datetime(2027, 1, 5, h, m) - datetime(1970, 1, 1)).total_seconds() * 1e9)

    data = {"ts": [ns(9, 1), ns(13, 30), ns(13, 31)], "Open": [1, 2, 3], "High": [1, 2, 3], "Low": [1, 2, 3],
            "Close": [1, 2, 3], "Volume": [5, 5, 5]}
    out = tmp_path / "k.csv"
    assert write_kbars(data, "2330", out) == 2                 # 13:30 之後（盤後定價）不要
    assert "2027-01-05T09:00:00" in out.read_text() and "13:30:00" not in out.read_text()


def test_watchlist_edit_and_picker(settings, store, tmp_path):
    from app.market.picker import Candidate, rank
    client, trader = _client(settings, store)
    h = {"Authorization": "Bearer secret-token"}
    w = client.get("/api/watchlist", headers=h).json()
    assert [i["code"] for i in w["items"]] == ["AAAR1", "BBBR1"] and w["source"] == "settings.yaml"
    r = client.put("/api/watchlist", json={"items": [{"code": "2330"}, {"code": "2330"}, {"code": "2317", "note": "鴻海"}]},
                   headers=h)
    assert r.status_code == 200
    body = r.json()
    assert [i["code"] for i in body["items"]] == ["2330", "2317"]          # 重複的只留一個
    assert body["applied"] is False and body["pending"] is True            # 重播結束時已訂閱過 → 下一個交易日生效
    assert store.get_setting("watchlist")[1] == {"code": "2317", "note": "鴻海"}
    assert client.put("/api/watchlist", json={"items": [{"code": "abc!"}]}, headers=h).status_code == 400
    # 新的一天載入網頁上存的清單
    assert [w.code for w in trader._load_watch()] == ["2330", "2317"]

    def c(code, value, amp, chg, ok=True, close=100.0):
        return Candidate(code, code, "上市", "2026-12-22", close, chg, amp, value, 1000, close * 1000, ok)
    cands = [c("1111", 1e9, 5, -6), c("2222", 2e9, 1, 0.5), c("3333", 1e7, 9, 9), c("4444", 3e9, 6, 7, ok=False),
             c("5555", 1e9, 4, 3, close=3000)]
    out = rank(cands, min_value=5e7, eligible_only=True)
    codes = [x["code"] for x in out]
    assert "3333" not in codes and "4444" not in codes                     # 成交值太低、不可當沖
    assert codes[0] == "1111"                                              # 大跌也算有表現
    assert "5555" not in [x["code"] for x in rank(cands, max_lot_value=1_000_000)]


def test_closing_stats_from_kbars():
    from datetime import date, datetime
    from app.market.screener import closing_stats_from_kbars

    def ns(h, m):
        return int((datetime(2026, 12, 22, h, m) - datetime(1970, 1, 1)).total_seconds() * 1e9)
    kb = {"ts": [ns(9, 1), ns(13, 25), ns(13, 30)], "Close": [100.0, 101.0, 103.0], "Volume": [900, 50, 50]}
    s = closing_stats_from_kbars(kb, date(2026, 12, 22))
    assert s.ratio == 0.05 and round(s.move, 4) == round(103 / 101 - 1, 4)


def test_screener_config_edit(settings, store):
    client, trader = _client(settings, store)
    h = {"Authorization": "Bearer secret-token"}
    d = client.get("/api/screener/config", headers=h).json()
    f = {x["key"]: x for x in d["fields"]}
    assert f["min_avg_amplitude_pct"]["value"] == 0.04 and f["min_avg_amplitude_pct"]["unit"] == "pct"
    r = client.put("/api/screener/config", json={"values": {"min_avg_amplitude_pct": "0.03", "target_count": 5,
                                                            "close_require_trust_buy": False}}, headers=h)
    assert r.status_code == 200 and sorted(r.json()["changed"]) == ["close_require_trust_buy", "min_avg_amplitude_pct",
                                                                    "target_count"]
    from app.market import screener_settings
    eff = screener_settings.effective(trader.settings.screener, store.get_setting("screener"))
    assert eff.min_avg_amplitude_pct == 0.03 and eff.target_count == 5 and eff.close_require_trust_buy is False
    assert client.put("/api/screener/config", json={"values": {"target_count": 1.5}}, headers=h).status_code == 400
    assert client.put("/api/screener/config", json={"values": {"nope": 1}}, headers=h).status_code == 400
    assert client.put("/api/screener/config", json={"values": {"recent_days": -1}}, headers=h).status_code == 400
    r = client.put("/api/screener/config", json={"reset": True}, headers=h)
    assert r.json()["changed"] == [] and store.get_setting("screener") == {}


def test_screened_picks_use_only_prior_days(monkeypatch, settings):
    from datetime import date as D
    from app.market import screener as ss
    from backtest import multi

    days = [D(2026, 12, 1) + timedelta(days=i) for i in range(10)]
    hist = {"1111": [ss.DayBar(d, 10, 11, 9, 10, 1e6, 1e7) for d in days]}
    monkeypatch.setattr(ss, "load_history", lambda **kw: (hist, {"1111": "甲"}))
    seen = []

    def fake_rank(sliced, names, eligible, cfg, kind, closing_stats=None, volume_filters=False):
        seen.append(max(b.day for bars in sliced.values() for b in bars))
        return [ss.ScreenResult("1111", "甲", 3, {}, {}, 10, 1e7)]
    monkeypatch.setattr(ss, "rank", fake_rank)
    picks, close_of, _ = multi.screened_picks(settings.screener, ["weak"], days[3], days[5], None)
    assert sorted(picks) == days[3:6]
    assert seen == days[2:5]                                   # 每天只看到前一天為止的資料
    assert close_of[("1111", days[4])] == 10


def test_prepare_screened_builds_daily_bars(tmp_path):
    from datetime import date as D
    from backtest import multi

    d1, d2 = D(2027, 1, 5), D(2027, 1, 6)

    class FakeCache:
        fetched = 0

        def get(self, code, a, b):
            return {d: [bar(code, 9, m, 10, 10, 10, 10, 1, day=d) for m in range(3)] for d in (d1, d2) if a <= d <= b}

    picks = {d1: {"weak": ["1111"], "top": ["2222"]}, d2: {"weak": ["2222"], "top": []}}
    close_of = {("1111", D(2027, 1, 4)): 9.5, ("2222", D(2027, 1, 4)): 20.0, ("2222", d1): 21.0}
    bars, prev, notes = multi.prepare("screened", d1, d2, FakeCache(), picks=picks, close_of=close_of)
    assert {b.code for b in bars[d1]} == {"1111", "2222"} and {b.code for b in bars[d2]} == {"2222"}
    assert prev[d1] == {"1111": 9.5, "2222": 20.0} and prev[d2] == {"2222": 21.0}
    import pytest as _pt
    with _pt.raises(Exception):
        multi.prepare("watchlist", d1, d1 + timedelta(days=400), FakeCache(), codes=["1111"])
