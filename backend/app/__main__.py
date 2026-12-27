"""命令列入口：cd daytrade/backend 後執行 python -m app <指令>。

  check         登入券商，檢查股票、庫存、交易額度、憑證、流量、休市日
  run           Shioaji 模擬行情＋本機模擬委託＋ API 與前端（不送 Shioaji 委託）
  replay        用 tick 檔（或 --demo 假資料）重播一整天，--serve 可在結束後開前端看結果
  demo-ticks    產生一天的假 tick 檔
  backtest      用 1 分 K CSV 回測
  fetch-kbars   從 Shioaji 下載 1 分 K 存成 CSV（給回測用）
  totp-setup    產生二次驗證金鑰
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sqlite3
import sys
from dataclasses import replace
from datetime import date, datetime, timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path

from .config import ROOT, Secrets, Settings, load_env, load_settings

log = logging.getLogger("app")


def setup_logging(settings: Settings, verbose: bool = False) -> None:
    logs = settings.data_path / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    fh = RotatingFileHandler(logs / "trader.log", maxBytes=20_000_000, backupCount=30, encoding="utf-8")
    fh.setFormatter(fmt)
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    root.handlers[:] = [fh, sh]
    logging.getLogger("shioaji").setLevel(logging.WARNING)
    # httpx 的 INFO 日誌會印出完整網址，Telegram 的網址裡有 bot token，不能寫進日誌
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def _calendar():
    from .scheduler.calendar import TradingCalendar
    return TradingCalendar.from_csv(ROOT / "config" / "holidays.csv")


def _shioaji_broker(settings: Settings, secrets: Secrets, subscribe_trade: bool = True):
    from .broker.shioaji_broker import ShioajiBroker
    return ShioajiBroker(
        secrets,
        multipliers={w.code: w.multiplier for w in settings.watchlist if w.multiplier},
        subscribe_trade=subscribe_trade,
    )


def _sender(secrets: Secrets):
    from .notify.notifier import telegram_sender
    if secrets.telegram_bot_token and secrets.telegram_chat_id:
        return telegram_sender(secrets.telegram_bot_token, secrets.telegram_chat_id)
    log.warning("沒有設定 TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID，通知只會出現在 App 與日誌")
    return None


def _local_simulation_store(settings: Settings, clock, Store):
    """使用獨立資料庫，避免舊券商委託、庫存基準或風控鎖混入本機模擬。"""
    local_path = settings.data_path / "local-simulation.db"
    store = Store(local_path)
    marker = "system.local_simulation_initialized"
    if store.get_setting(marker):
        return store

    source_path = settings.data_path / "trader.db"
    if source_path.is_file():
        uri = source_path.resolve().as_uri() + "?mode=ro"
        with sqlite3.connect(uri, uri=True) as source:
            has_settings = source.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='settings'"
            ).fetchone()
            if has_settings:
                for key, raw_value in source.execute("SELECT key, value FROM settings"):
                    if key == "watchlist" or key.startswith(("risk.", "strategy.")):
                        store.set_setting(key, json.loads(raw_value), clock.now(), record=False)
    store.set_setting(marker, True, clock.now(), record=False)
    log.info("本機模擬使用獨立資料庫：%s", local_path)
    return store


class SingleInstance:
    """同一時間只允許一個交易程序，避免雙倍下單。"""

    def __init__(self, path: Path):
        self.path = path
        self.fh = None

    def __enter__(self):
        import fcntl
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.fh = self.path.open("w")
        try:
            fcntl.flock(self.fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise SystemExit(f"已經有另一個交易程序在執行（{self.path}），不能同時開兩個")
        self.fh.write(str(datetime.now()))
        self.fh.flush()
        return self

    def __exit__(self, *exc):
        if self.fh:
            self.fh.close()


async def _serve(trader, settings: Settings, secrets: Secrets, run_trader: bool) -> None:
    import uvicorn
    from .api.auth import Auth
    from .api.server import create_app

    auth = Auth(secrets.dashboard_token, secrets.dashboard_totp_secret)
    if auth.generated:
        log.warning("沒有設定 DASHBOARD_TOKEN，本次啟動的臨時登入碼：%s", auth.token)
    app = create_app(trader, auth, settings.api.cors_origins)
    server = uvicorn.Server(uvicorn.Config(app, host=settings.api.host, port=settings.api.port, log_level="warning"))
    tasks = []
    if run_trader:
        async def ticker():
            while True:
                try:
                    await trader.step()
                except Exception:  # noqa: BLE001
                    log.exception("排程執行失敗")
                await asyncio.sleep(1.01 - datetime.now().microsecond / 1e6)  # 對齊整秒

        async def journal_loop():                    # 模擬當沖日誌：停損、收盤前平倉。在執行緒跑，不卡住交易主迴圈
            while True:
                try:
                    await asyncio.to_thread(app.state.journal.tick)
                except Exception as exc:  # noqa: BLE001
                    log.warning("日誌檢查失敗，稍後再試：%s", exc)
                await asyncio.sleep(5)
        tasks = [asyncio.create_task(trader.consume_forever()), asyncio.create_task(ticker()),
                 asyncio.create_task(journal_loop())]
    log.info("API 與前端：http://%s:%s", settings.api.host, settings.api.port)
    try:
        await server.serve()
    finally:
        for t in tasks:
            t.cancel()
        if trader.book.open_positions():
            log.warning("程式關閉時仍有持倉：%s", trader.positions())


def cmd_run(args, settings: Settings, secrets: Secrets) -> None:
    from .core.clock import SystemClock
    from .core.models import ContractSpec
    from .db.store import Store
    from .broker.local_simulation import LocalSimulationBroker
    from .trader import Trader

    clock = SystemClock()
    market_secrets = replace(secrets, simulation=True)
    market_data = _shioaji_broker(settings, market_secrets, subscribe_trade=False)
    specs = {w.code: ContractSpec(w.code, multiplier=w.multiplier or 1000)
             for w in settings.watchlist if w.enabled}
    broker = LocalSimulationBroker(market_data, clock, capital=settings.trading.capital_twd, specs=specs)
    log.warning("本機模擬委託已啟用：Shioaji 僅提供模擬行情；下單、刪單、改價與查單都在本機處理")
    with SingleInstance(settings.data_path / "trader.lock"):
        store = _local_simulation_store(settings, clock, Store)
        today = clock.now().date()
        broker.restore_history(store.fills(today), store.orders(today))
        cancelled = store.cancel_open_orders_on_restart(today, clock.now())
        if cancelled:
            log.warning("重啟時已將 %d 筆未結束的本機模擬委託標記為取消", cancelled)
        trader = Trader(settings, broker, clock, store, _calendar(), _sender(secrets))

        async def main():
            trader.attach_loop()
            await _serve(trader, settings, secrets, run_trader=True)

        try:
            asyncio.run(main())
        finally:
            trader.feed.close()
            broker.close()
            store.close()


def cmd_replay(args, settings: Settings, secrets: Secrets) -> None:
    from .db.store import Store
    from .replay import load_ticks, replay_day, synthetic_ticks

    if args.demo:
        codes = {w.code: 600.0 + 400 * i for i, w in enumerate(settings.watchlist) if w.enabled}
        ticks = synthetic_ticks(codes, date.fromisoformat(args.date) if args.date else _last_weekday())
    else:
        if not args.ticks:
            raise SystemExit("請用 --ticks 指定 tick 檔，或用 --demo 產生假資料")
        ticks = load_ticks(Path(args.ticks))
    db = settings.data_path / "replay.db"
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(db) + suffix)
        if p.exists():
            p.unlink()
    store = Store(db)

    async def main():
        trader = await replay_day(settings, ticks, store, _calendar() if not args.demo else None)
        print_day(store, trader.trade_date)
        if args.serve:
            settings.api.port = args.port or settings.api.port
            await _serve(trader, settings, secrets, run_trader=False)

    asyncio.run(main())


def _last_weekday() -> date:
    d = date.today() - timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def print_day(store, day: date) -> None:
    print(f"\n==== {day} 重播結果 ====")
    for s in reversed(store.signals(day)):
        print(f"訊號 {s['ts'][11:16]} {s['code']} {s['side']} @ {s['price']}：{s['risk_reason']}")
    for t in store.trades(day=day)[::-1]:
        print(f"交易 {t['code']} {t['side']} {t['entry_price']} → {t['exit_price']} 淨 {t['net']:,.0f}（{t['exit_reason']}）")
    for d in store.daily_pnl():
        if d["trade_date"] == day.isoformat():
            print(f"合計 {d['trades']} 筆，淨損益 {d['realized']:,.0f} 元，成本 {d['costs']:,.0f} 元")


def cmd_demo_ticks(args, settings: Settings, secrets: Secrets) -> None:
    from .replay import synthetic_ticks, write_ticks
    day = date.fromisoformat(args.date) if args.date else _last_weekday()
    codes = {w.code: 600.0 + 400 * i for i, w in enumerate(settings.watchlist) if w.enabled}
    out = Path(args.out or settings.data_path / "ticks" / f"demo-{day}.csv")
    write_ticks(synthetic_ticks(codes, day), out)
    print(f"已產生假 tick：{out}")


def cmd_backtest(args, settings: Settings, secrets: Secrets) -> None:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from backtest import service

    bars = Path(args.bars)
    try:
        res = service.run_backtest(settings, bars.name, args.start, args.end, args.split, args.multiplier,
                                   bars_path=bars, out_dir=Path(args.out) if args.out else None)
    except service.BacktestError as exc:
        raise SystemExit(str(exc)) from exc
    print(json.dumps(res["summary"], ensure_ascii=False, indent=2))
    print(f"共 {res['days']} 天，{len(res['trades'])} 筆交易，{res['rejected']} 個訊號被風控擋下。"
          f"報表：{service.reports_dir(settings) / res['meta']['report'] if not args.out else args.out}")


def cmd_fetch_kbars(args, settings: Settings, secrets: Secrets) -> None:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from backtest import service

    try:
        code, start, end = service.validate_fetch(args.code, args.start, args.end)
    except service.BacktestError as exc:
        raise SystemExit(str(exc)) from exc
    broker = _shioaji_broker(settings, secrets)
    broker.connect()
    try:
        out = Path(args.out) if args.out else service.bars_dir(settings) / f"{code}-{start}-{end}.csv"
        n = service.fetch_kbars(broker, code, start, end, out)
        print(f"已存 {n} 根 K 棒到 {out}（只留 09:00–13:30 一般交易時段）")
    finally:
        broker.close()


def cmd_check(args, settings: Settings, secrets: Secrets) -> None:
    cal = _calendar()
    today = date.today()
    print(f"模式：{'模擬' if secrets.simulation else '正式'}環境；自動下單：{settings.trading.live_orders_enabled or secrets.simulation}")
    print(f"今天 {today} {'是' if cal.is_trading_day(today) else '不是'}交易日；"
          f"holidays.csv {'有' if cal.covers_year(today.year) else '沒有'} {today.year} 年資料")
    print(f"Telegram：{'已設定' if secrets.telegram_bot_token and secrets.telegram_chat_id else '未設定'}；"
          f"二次驗證：{'已設定' if secrets.dashboard_totp_secret else '未設定'}")
    broker = _shioaji_broker(settings, secrets)
    broker.connect()
    try:
        dt = {"Yes": "可當沖（可先賣）", "OnlyBuy": "只能先買後賣", "No": "不可當沖"}
        for w in settings.watchlist:
            spec = broker.contract(w.code)
            print(f"股票 {w.code} {spec.name}：每張 {spec.multiplier} 股，參考價 {spec.reference}，"
                  f"漲停 {spec.limit_up} 跌停 {spec.limit_down}，{dt.get(spec.day_trade, spec.day_trade)}")
        try:
            print("帳上庫存：", broker.positions() or "無")
        except Exception as exc:  # noqa: BLE001 -- 一項失敗也要繼續檢查其他項目
            print(f"帳上庫存：查詢失敗（{exc}）→ 請確認 API Key 有勾「帳務」權限")
        m = broker.margin()
        if m.equity:
            print(f"交易額度 {m.equity:,.0f}，已用 {m.initial_margin:,.0f}，可用 {m.available:,.0f}")
        else:
            print("交易額度：查不到 → 請確認 API Key 有勾「帳務」權限")
        mb = broker.usage_remaining_mb()
        print(f"今日剩餘流量：{mb:.0f} MB" if mb is not None else "今日剩餘流量：查不到")
        exp = broker.cert_expiry()
        print(f"憑證到期：{exp:%Y-%m-%d}" if exp else "憑證到期：查不到（請自行確認）")
    finally:
        broker.close()


def cmd_totp_setup(args, settings: Settings, secrets: Secrets) -> None:
    import pyotp
    secret = pyotp.random_base32()
    uri = pyotp.TOTP(secret).provisioning_uri(name="daytrade", issuer_name="DayTrade")
    print("把下面這行加到 .env：")
    print(f"DASHBOARD_TOTP_SECRET={secret}")
    print("\n再用 Google Authenticator 之類的 App 加入這個金鑰（或把下面的網址轉成 QR code 掃描）：")
    print(uri)


def main(argv=None) -> None:
    p = argparse.ArgumentParser(prog="python -m app", description="現股當沖自動交易系統")
    p.add_argument("--settings", help="設定檔路徑（預設 config/settings.yaml）")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check")
    sub.add_parser("run")
    r = sub.add_parser("replay")
    r.add_argument("--ticks")
    r.add_argument("--demo", action="store_true")
    r.add_argument("--date")
    r.add_argument("--serve", action="store_true")
    r.add_argument("--port", type=int)
    d = sub.add_parser("demo-ticks")
    d.add_argument("--date")
    d.add_argument("--out")
    b = sub.add_parser("backtest")
    b.add_argument("--bars", required=True)
    b.add_argument("--start")
    b.add_argument("--end")
    b.add_argument("--split", help="這天（含）以前調參數、之後只驗證，例如 2026-09-30")
    b.add_argument("--multiplier", type=int, default=1000, help="每張股數（預設 1000）")
    b.add_argument("--out")
    f = sub.add_parser("fetch-kbars")
    f.add_argument("--code", required=True)
    f.add_argument("--start", required=True)
    f.add_argument("--end", required=True)
    f.add_argument("--out")
    sub.add_parser("totp-setup")
    args = p.parse_args(argv)

    load_env()
    settings = load_settings(Path(args.settings) if args.settings else None)
    settings.api.host = os.environ.get("API_HOST", settings.api.host)
    secrets = Secrets.from_env()
    setup_logging(settings, args.verbose)
    {
        "check": cmd_check, "run": cmd_run, "replay": cmd_replay, "demo-ticks": cmd_demo_ticks,
        "backtest": cmd_backtest, "fetch-kbars": cmd_fetch_kbars, "totp-setup": cmd_totp_setup,
    }[args.cmd](args, settings, secrets)


if __name__ == "__main__":
    main()
