import asyncio
from datetime import date, timedelta

from fastapi.testclient import TestClient

from app.api.auth import Auth
from app.api.server import create_app
from app.core.models import ContractSpec
from app.replay import replay_day, synthetic_ticks
from backtest.engine import BacktestEngine, split_result

from .conftest import DAY, at, bar


def make_day(code, day, trend_up=True, base=500.0):
    """09:00-09:14 盤整，09:15 帶量突破，之後一路走。base = 開盤價（隔天要接前一天收盤，才不會超過漲跌停）。"""
    bars = []
    for m in range(15):
        bars.append(bar(code, 9, m, base, base + 2, base - 2, base, 10, day=day))
    price = base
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
    d1 = make_day("AAAR1", DAY)
    days = {DAY: d1, DAY + timedelta(days=1): make_day("AAAR1", DAY + timedelta(days=1), False, base=d1[-1].close)}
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
    _write_bars(settings.data_path / "bars" / "AAAR1-test.csv", [d1 := make_day("AAAR1", DAY), make_day("AAAR1", day2, False, base=d1[-1].close)])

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


def test_bar_cache_refetches_file_written_before_close(tmp_path):
    import os
    from datetime import datetime
    from backtest.multi import BarCache
    f = tmp_path / "x.csv"
    f.write_text("")
    today = date(2026, 12, 24)

    def written(h, m):
        ts = datetime(2026, 12, 24, h, m).timestamp()
        os.utime(f, (ts, ts))

    late = datetime(2026, 12, 24, 20, 47)
    written(0, 38)                                              # 凌晨抓的，沒有今天的 K 棒
    assert not BarCache._fresh(f, True, today, need_today=True, now=late)
    assert BarCache._fresh(f, True, today, need_today=False, now=late)   # 只需要到昨天：可以用
    written(14, 0)                                              # 收盤後抓的
    assert BarCache._fresh(f, True, today, need_today=True, now=late)
    written(10, 0)                                              # 盤中 10 分鐘內抓過不重抓
    assert BarCache._fresh(f, True, today, need_today=True, now=datetime(2026, 12, 24, 10, 5))
    assert not BarCache._fresh(f, True, today, need_today=True, now=datetime(2026, 12, 24, 10, 30))
    assert BarCache._fresh(f, False, today, need_today=True, now=late)   # 過去的月份不重抓


def test_backtest_env_overrides_only_affect_copy(settings):
    import pytest
    from backtest import service
    cfg = service.apply_params(settings, {}, None, {"risk": {"max_open_positions": "20", "max_daily_loss_pct": "0"},
                                                    "costs": {"fee_discount": "0.6"},
                                                    "schedule": {"exit_only": "11:00", "flatten_1": "11:00"}})
    assert cfg.risk.max_open_positions == 20 and cfg.risk.max_daily_loss_pct == 0.0
    assert cfg.costs.fee_discount == 0.6 and cfg.schedule.flatten_1 == "11:00"
    assert settings.risk.max_open_positions == 3 and settings.schedule.flatten_1 == "13:15"   # 原設定沒被改
    for bad in ({"risk": {"max_open_positions": 0}}, {"risk": {"max_stops_per_code": -1}},
                {"risk": {"max_qty_per_order": 5}}, {"schedule": {"flatten_1": "13:40"}},
                {"schedule": {"exit_only": "13:20"}}, {"trading": {"capital_twd": 0}}, {"oops": {}}):
        with pytest.raises(service.BacktestError):
            service.apply_params(settings, {}, None, bad)


def test_backtest_page_remembers_last_values(settings, store):
    client, trader = _client(settings, store)
    h = {"Authorization": "Bearer secret-token"}
    _write_bars(settings.data_path / "bars" / "AAAR1-test.csv", [make_day("AAAR1", DAY)])
    opt = client.get("/api/backtest/options", headers=h).json()
    assert opt["env"]["risk"]["max_open_positions"] == 3 and opt["last"] == {}
    body = {"file": "AAAR1-test.csv", "params": {"orb_vwap": {"take_profit_pct": "5"}},
            "env": {"costs": {"fee_discount": "0.6"}}}
    assert client.post("/api/backtest/run", json=body, headers=h).status_code == 200
    last = client.get("/api/backtest/options", headers=h).json()["last"]
    assert last["params"]["orb_vwap"]["take_profit_pct"] == "5" and last["env"]["costs"]["fee_discount"] == "0.6"
    bad = {"file": "AAAR1-test.csv", "env": {"risk": {"max_open_positions": 0}}}
    assert client.post("/api/backtest/run", json=bad, headers=h).status_code == 400


def test_backtest_can_fetch_through_local_simulation():
    from app.broker.base import shioaji_data_broker

    class Shioaji:
        name = "shioaji"

    class LocalSim:
        name = "local-sim"
        market_data_broker = Shioaji()

    class Replay:
        name = "sim"

    s = Shioaji()
    assert shioaji_data_broker(s) is s
    assert shioaji_data_broker(LocalSim()) is LocalSim.market_data_broker     # 本機模擬委託：用它的行情連線
    assert shioaji_data_broker(Replay()) is None                             # 重播模式：不能下載


def _black_history(**kw):
    """1111 預設五項都符合：昨收 100、開 103、高 103、收 101.5（上影 1.48%）、量 3000 張（前一天的 1 倍）。"""
    from datetime import date as D
    from app.market.screener import DayBar
    x = {"o": 103.0, "h": 103.0, "l": 100.5, "c": 101.5, "v": 3e6, "ref": 100.0, "pv": 3e6, "pday": D(2026, 12, 23), **kw}
    return {"1111": [DayBar(x["pday"], 100, 101, 99, 100, x["pv"], 1e8),
                     DayBar(D(2026, 12, 24), x["o"], x["h"], x["l"], x["c"], x["v"], 1e8, reference=x["ref"])],
            "9999": [DayBar(D(2026, 12, d), 50, 51, 49, 50, 1e6, 1e7) for d in (23, 24)]}


def test_screener_black_kind_rules():
    from datetime import date as D
    from app.config import ScreenerConfig
    from app.market import screener as ss
    cfg = ScreenerConfig()

    def picks(conf=cfg, eligible=None, **kw):
        return [r.symbol for r in ss.rank(_black_history(**kw), {}, eligible, conf, "black", volume_filters=True)]
    assert picks() == ["1111"]
    assert picks(eligible={"9999"}) == []                      # 不能當沖
    assert picks(o=101.5) == [] and picks(o=101.0) == []       # 平盤 K、紅 K
    assert picks(ref=101.5) == []                              # 沒有比昨收高
    assert picks(ref=None) == ["1111"]                         # 沒有參考價就用前一天收盤 100
    assert picks(c=100.0, h=101.0, o=100.5, ref=99.0) == ["1111"]     # 上影剛好 1%
    assert picks(c=100.0, h=102.0, o=100.5, ref=99.0) == ["1111"]     # 剛好 2%
    assert picks(c=100.0, h=102.1, o=100.5, ref=99.0) == []
    assert picks(c=100.0, h=100.9, o=100.5, ref=99.0) == []
    assert picks(v=2.4e6) == ["1111"] and picks(v=3.9e6) == ["1111"]  # 量比 0.8、1.3
    assert picks(v=2.3e6) == [] and picks(v=4.0e6) == []
    assert picks(v=2e6, pv=2e6) == []                          # 要「大於」2,000 張
    assert picks(pday=D(2026, 12, 22)) == []                   # 前一個交易日沒交易，量比沒有意義
    assert picks(c=101.5, h=105.0) == [] and picks(ScreenerConfig(black_shadow_max_pct=0.04), h=105.0) == ["1111"]


def test_screener_black_sorted_by_volume_and_limit():
    from app.config import ScreenerConfig
    from app.market import screener as ss
    hist = {str(1000 + i): _black_history(v=3e6 + i * 1e4)["1111"] for i in range(15)}
    got = [r.symbol for r in ss.rank(hist, {}, None, ScreenerConfig(), "black")]
    assert len(got) == 15 and got[0] == "1014"                 # 不受「每種最多 10 檔」限制，量大的在前
    assert len(ss.rank(hist, {}, None, ScreenerConfig(black_target_count=3), "black")) == 3


def test_twse_reference_price():
    from app.market.screener import _parse_quotes
    f = ["證券代號", "證券名稱", "成交股數", "成交筆數", "成交金額", "開盤價", "最高價", "最低價", "收盤價", "漲跌(+/-)", "漲跌價差"]

    def row(code, sign, diff):
        return [code, "x", "1,000", "1", "10,000", "100", "100", "100", "100.00", sign, diff]
    q = _parse_quotes({"tables": [{"title": "每日收盤行情", "fields": f, "data": [
        row("1111", "<p style= color:red>+</p>", "2.50"), row("2222", "<p style= color:green>-</p>", "1.00"),
        row("3333", "<p> </p>", "0.00"), row("4444", "<p>X</p>", "0.00")]}]})
    assert [q[c][1].reference for c in ("1111", "2222", "3333", "4444")] == [97.5, 101.0, 100.0, None]


def test_screener_black_config_and_kind_exposed(settings, store):
    client, _ = _client(settings, store)
    h = {"Authorization": "Bearer secret-token"}
    assert client.get("/api/backtest/options", headers=h).json()["screener_kinds"]["black"] == "收黑上漲型"
    put = lambda v: client.put("/api/screener/config", json={"values": v}, headers=h)
    assert put({"black_shadow_min_pct": 0.03}).status_code == 400      # 下限 3% > 上限 2%
    assert store.get_setting("screener") in (None, {})                 # 沒通過就不能存
    assert put({"black_shadow_min_pct": 0.03, "black_shadow_max_pct": 0.05}).status_code == 200


def test_watchlist_exposes_limit(settings, store):
    client, _ = _client(settings, store)
    h = {"Authorization": "Bearer secret-token"}
    assert client.get("/api/watchlist", headers=h).json()["max"] == 30
    items = [{"code": str(1000 + i)} for i in range(31)]
    assert client.put("/api/watchlist", json={"items": items}, headers=h).status_code == 400
    r = client.put("/api/watchlist", json={"items": items[:30]}, headers=h)
    assert r.status_code == 200 and len(r.json()["items"]) == 30 and r.json()["max"] == 30


def test_backtest_names_and_trade_chart(settings, store):
    import json
    client, trader = _client(settings, store)
    h = {"Authorization": "Bearer secret-token"}
    picker = settings.data_path / "picker"
    picker.mkdir(parents=True, exist_ok=True)
    (picker / "twse_day_all_2027-01-05.json").write_text(json.dumps([{"Code": "AAAR1", "Name": "甲公司"}]), encoding="utf-8")
    _write_bars(settings.data_path / "bars" / "AAAR1-test.csv", [make_day("AAAR1", DAY)])
    res = client.post("/api/backtest/run", json={"file": "AAAR1-test.csv"}, headers=h).json()
    assert res["names"] == {"AAAR1": "甲公司"} and res["trades"]
    name = res["meta"]["report"]
    assert client.get(f"/api/backtest/reports/{name}", headers=h).json()["names"] == {"AAAR1": "甲公司"}
    q = {"code": "AAAR1", "day": DAY.isoformat(), "report": name}
    c = client.get("/api/backtest/chart", params=q, headers=h).json()
    assert len(c["bars"]) == 260 and (c["or_high"], c["or_low"]) == (502.0, 498.0)
    # 系統選股／監控清單的回測讀月份快取；沒有資料回空的，不報錯
    _write_bars(settings.data_path / "bars" / "cache" / "2330" / f"{DAY:%Y-%m}.csv", [make_day("2330", DAY)])
    assert len(client.get("/api/backtest/chart", params={"code": "2330", "day": DAY.isoformat()}, headers=h).json()["bars"]) == 260
    assert client.get("/api/backtest/chart", params={"code": "2331", "day": DAY.isoformat()}, headers=h).json()["bars"] == []
    for bad in ({"code": "../x", "day": "2027-01-05"}, {"code": "2330", "day": "x"},
                {"code": "2330", "day": "2027-01-05", "report": "../../x"}):
        assert client.get("/api/backtest/chart", params=bad, headers=h).status_code == 400
    assert client.get("/api/backtest/chart", params=q).status_code == 401


def test_watchlist_backtest_first_day_has_prev_close():
    from datetime import date as D
    from backtest import multi

    prev, d1 = D(2027, 1, 4), D(2027, 1, 5)

    class FakeCache:
        fetched = 0

        def get(self, code, a, b):
            data = {prev: [bar(code, 9, 0, 10, 10, 10, 9.5, 1, day=prev)], d1: [bar(code, 9, 0, 10, 10, 10, 10, 1, day=d1)]}
            return {d: v for d, v in data.items() if a <= d <= b}

    bars, prevs, _ = multi.prepare("watchlist", d1, d1, FakeCache(), codes=["1111"])
    assert list(bars) == [d1]                                  # 前一天只拿來算漲跌停，不會被回測
    assert prevs == {d1: {"1111": 9.5}}


def _funds_run(settings, capital, codes=("AAAR1",)):
    """一張 50 萬左右（500 元 × 1000 股）的股票，每檔同時突破。"""
    from backtest import service
    settings.risk.max_margin_usage_pct = 100
    cfg = service.apply_params(settings, {}, None, {"trading": {"capital_twd": str(capital)}})
    specs = {c: ContractSpec(c, multiplier=1000) for c in codes}
    bars = sorted((b for c in codes for b in make_day(c, DAY)), key=lambda b: (b.start, b.code))
    res = BacktestEngine(cfg, specs).run({DAY: bars})
    trades = [vars(t) for t in res.trades]
    return res, service._payload({}, trades, res.days, res.rejected, {}, res.signals)


def test_backtest_skips_stock_over_capital(settings):
    res, out = _funds_run(settings, 400_000)
    assert not res.trades
    short = out["short_of_funds"]
    assert [(x["code"], x["days"], x["over_capital"]) for x in short] == [("AAAR1", 1, True)] and short[0]["value"] > 400_000
    assert out["rejected_reasons"][0]["reason"] == "資金不足"
    res, out = _funds_run(settings, 600_000)
    assert len(res.trades) == 1 and not out["short_of_funds"]


def test_backtest_funds_shared_by_simultaneous_signals(settings):
    res, out = _funds_run(settings, 800_000, ("AAAR1", "BBBR1"))        # 夠買一檔，不夠兩檔
    first = res.trades[0]
    assert first.code == "AAAR1"
    blocked = [r for r in res.rejected if r.get("funds")]
    assert blocked and blocked[0]["code"] == "BBBR1" and not blocked[0]["over_capital"]
    assert all(t.entry_ts >= first.exit_ts for t in res.trades if t.code == "BBBR1")
    res, _ = _funds_run(settings, 1_200_000, ("AAAR1", "BBBR1"))
    assert {t.code for t in res.trades} == {"AAAR1", "BBBR1"}


def test_short_of_funds_counts_each_day_once():
    from backtest.service import _short_of_funds
    r = lambda c, ts, v=600: {"code": c, "ts": ts, "reason": "", "funds": True, "value": v, "over_capital": False}  # noqa: E731
    rows = [r("A", "2027-01-05T09:12"), r("A", "2027-01-05T09:13", 610), r("A", "2027-01-06T09:12"),
            r("B", "2027-01-05T09:12"), {"code": "C", "ts": "2027-01-05T09:12", "reason": "時段"}]
    out = _short_of_funds(rows, [{"code": "B", "trade_date": "2027-01-05"}])
    assert [(x["code"], x["days"]) for x in out] == [("A", 2)]


def _late_day():
    """09:00-09:14 區間 498-502；09:40 帶量跌破、回到區間、10:10 再帶量跌破。"""
    bars, price = [], 500.0
    for m in range(0, 120):
        c = 497.0 if 40 <= m < 50 or m >= 70 else 500.0
        bars.append(bar("AAAR1", 9 + m // 60, m % 60, price, max(price, c) + (2 if m < 15 else 0),
                        min(price, c) - (2 if m < 15 else 0), c, 40 if m in (40, 42, 70) else 10))
        price = c
    return bars


def test_signals_after_last_entry_are_listed_not_traded(settings):
    from backtest import service
    p = settings.strategies[0].params
    p.update(last_entry="09:21", vol_mult=1.5)
    specs = {"AAAR1": ContractSpec("AAAR1", multiplier=100)}
    res = BacktestEngine(settings, specs).run({DAY: _late_day()})
    assert not res.trades and not res.rejected
    assert [(s["ts"][11:16], s["kind"], s["side"]) for s in res.signals] == [("09:41", "late", "short"), ("10:11", "late", "short")]
    out = service._payload({}, [], res.days, res.rejected, {}, res.signals)
    assert len(out["signals"]) == 2
    p["alert_until"] = "10:00"
    assert len(BacktestEngine(settings, specs).run({DAY: _late_day()}).signals) == 1
    p["alert_until"] = "09:00"
    assert not BacktestEngine(settings, specs).run({DAY: _late_day()}).signals


def test_signal_list_marks_entered_and_merges_blocked(settings):
    res, out = _funds_run(settings, 600_000)
    assert [s["kind"] for s in out["signals"] if s["kind"] != "late"] == ["entered"]
    from backtest.service import _merge_signals
    r = {"code": "A", "ts": "2027-01-05T09:12", "kind": "blocked", "status": "沒進場：資金不足"}
    m = _merge_signals([r, {**r, "ts": "2027-01-05T09:13"}, {**r, "ts": "2027-01-06T09:12"}])
    assert [x["times"] for x in m] == [2, 1]


def test_late_signals_simulated_with_same_rules_but_kept_apart(settings):
    from backtest import service
    settings.risk.max_margin_usage_pct = 100
    bars = make_day("AAAR1", DAY)                                       # 09:15 突破 → 09:16 進場
    spec = {"AAAR1": ContractSpec("AAAR1", multiplier=100)}
    real = BacktestEngine(settings, spec).run({DAY: bars}).trades[0]
    settings.strategies[0].params["last_entry"] = "09:10"               # 同一個訊號改成「過了進場時間」
    res = BacktestEngine(settings, spec).run({DAY: bars})
    assert not res.trades
    sim = res.signals[0]["sim"]
    assert [sim[k] for k in ("entry_ts", "entry_price", "exit_ts", "exit_price", "net", "exit_reason")] == \
        [getattr(real, k) for k in ("entry_ts", "entry_price", "exit_ts", "exit_price", "net", "exit_reason")]
    out = service._payload({}, [], res.days, res.rejected, {}, res.signals)
    assert out["late"]["net"] == round(sum(s["sim"]["net"] for s in res.signals if s.get("sim"))) and out["daily"][0]["net"] == 0
    settings.trading.capital_twd = 40_000                               # 一筆約 5 萬，買不起就不模擬
    res = BacktestEngine(settings, spec).run({DAY: bars})
    assert not any(s.get("sim") for s in res.signals) and res.signals[0]["sim_note"] == "資金不足"
