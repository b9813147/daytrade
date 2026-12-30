"""REST + WebSocket API，給手機前端使用。前端 build 後的檔案也由這裡提供。"""
from __future__ import annotations

import asyncio
from datetime import date, timedelta
from typing import Any, Dict, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from ..config import ROOT
from ..core.metrics import summarize
from ..scheduler.session import Phase
from ..trader import Trader
from . import backtest_routes, journal_routes, watchlist_routes
from .auth import Auth

FRONTEND_DIST = ROOT / "frontend" / "dist"


class Confirm(BaseModel):
    confirm: bool = False


class SettingChange(BaseModel):
    key: str
    value: Any


class StrategyToggle(BaseModel):
    enabled: bool


def _day(value: Optional[str], trader: Trader) -> date:
    if value:
        try:
            return date.fromisoformat(value)
        except ValueError as exc:
            raise HTTPException(400, "日期格式要是 YYYY-MM-DD") from exc
    return trader.trade_date or trader.clock.now().date()


def performance(trader: Trader, days: int) -> Dict[str, Any]:
    since = trader.clock.now().date() - timedelta(days=days)
    trades = trader.store.trades(since=since)
    names = trader.store.contract_names()
    return {"daily": trader.store.daily_pnl(since), "summary": summarize(trades), "trades": trades,
            "names": {c: names[c] for c in {t["code"] for t in trades} if c in names},
            "mode": "simulation" if trader.broker.is_simulation else "live"}


def create_app(trader: Trader, auth: Auth, cors_origins=()) -> FastAPI:
    app = FastAPI(title="現股當沖系統", docs_url=None, redoc_url=None)
    if cors_origins:
        app.add_middleware(CORSMiddleware, allow_origins=list(cors_origins), allow_methods=["*"],
                           allow_headers=["*"])
    guard = Depends(auth.require)

    def intraday() -> bool:
        return bool(trader.phase and trader.phase not in (Phase.CLOSED, Phase.POST, Phase.PREOPEN))

    # ---- 不用登入 ----
    @app.get("/api/health")
    def health():
        hb = trader.last_heartbeat
        age = (trader.clock.now() - hb).total_seconds() if hb else None
        market = bool(trader.phase and trader.phase.is_market_hours)
        ok = (not market) or (age is not None and age <= trader.settings.notify.heartbeat_alert_seconds)
        return {"ok": ok, "heartbeat_age_s": age, "phase": trader.phase.value if trader.phase else None}

    # ---- 查詢 ----
    @app.get("/api/status", dependencies=[guard])
    def status():
        return trader.snapshot()

    @app.get("/api/events", dependencies=[guard])
    def events(limit: int = Query(50, le=300)):
        return trader.bus.recent(limit)

    @app.get("/api/positions", dependencies=[guard])
    def positions():
        return trader.positions()

    @app.get("/api/orders", dependencies=[guard])
    def orders(day: Optional[str] = None):
        return trader.store.orders(_day(day, trader))

    @app.get("/api/fills", dependencies=[guard])
    def fills(day: Optional[str] = None):
        return trader.store.fills(_day(day, trader))

    @app.get("/api/trades", dependencies=[guard])
    def trades(day: Optional[str] = None):
        return trader.store.trades(day=_day(day, trader))

    @app.get("/api/signals", dependencies=[guard])
    def signals(day: Optional[str] = None):
        return trader.store.signals(_day(day, trader))

    @app.get("/api/risk-events", dependencies=[guard])
    def risk_events(day: Optional[str] = None):
        return trader.store.risk_events(_day(day, trader))

    @app.get("/api/strategies", dependencies=[guard])
    def strategies():
        today = trader.store.signals(_day(None, trader))
        out = []
        for s in trader.engine.strategies:
            d = s.describe()
            d["signals_today"] = [x for x in today if x["strategy"] == s.name]
            out.append(d)
        return out

    @app.get("/api/symbols", dependencies=[guard])
    def symbols():
        return [{"code": w.code, "underlying": w.underlying, "note": w.note,
                 "last": trader.feed.last_price(w.code), "vwap": trader.feed.vwap(w.code)} for w in trader.watch]

    @app.get("/api/symbols/{code}", dependencies=[guard])
    def symbol(code: str):
        if code not in trader.codes:
            raise HTTPException(404, "不在監控清單")
        return trader.symbol_detail(code)

    @app.get("/api/performance", dependencies=[guard])
    def perf(days: int = Query(30, ge=1, le=3650)):
        return performance(trader, days)

    @app.get("/api/settings", dependencies=[guard])
    def settings():
        s = trader.settings
        return {
            "risk": dict(trader.risk.cfg.__dict__), "trading": dict(s.trading.__dict__),
            "schedule": dict(s.schedule.__dict__), "costs": dict(s.costs.__dict__),
            "notify": dict(s.notify.__dict__), "mode": "simulation" if trader.broker.is_simulation else "live",
            "broker": trader.broker.name, "orders_enabled": trader.exec.orders_enabled,
            "totp_enabled": bool(auth.totp_secret),
            "intraday": intraday(), "history": trader.store.settings_history(30),
        }

    # ---- 操作 ----
    @app.post("/api/settings", dependencies=[guard])
    def change_setting(body: SettingChange, x_totp: Optional[str] = Header(None)):
        auth.require_totp(x_totp)
        err = trader.risk.check_param_change(body.key, body.value, intraday())
        if err:
            raise HTTPException(400, err)
        trader.risk.apply_param(body.key, body.value)
        trader.store.set_setting(f"risk.{body.key}", getattr(trader.risk.cfg, body.key), trader.clock.now())
        trader.bus.publish("settings", {"key": body.key, "value": body.value},
                           message=f"風控參數 {body.key} 改為 {body.value}")
        return {"ok": True, "risk": dict(trader.risk.cfg.__dict__)}

    @app.post("/api/strategies/{name}/enabled", dependencies=[guard])
    def toggle_strategy(name: str, body: StrategyToggle, x_totp: Optional[str] = Header(None)):
        s = trader.engine.get(name)
        if s is None:
            raise HTTPException(404, "找不到策略")
        if body.enabled and not s.enabled:          # 重新啟用比較不保守，要二次驗證
            auth.require_totp(x_totp)
        s.enabled = body.enabled
        trader.store.set_setting(f"strategy.{name}.enabled", body.enabled, trader.clock.now())
        trader.bus.publish("settings", {"strategy": name, "enabled": body.enabled},
                           message=f"策略 {s.label} {'啟用' if body.enabled else '停用'}")
        return s.describe()

    @app.post("/api/risk/unblock/{key}", dependencies=[guard])
    def unblock(key: str, x_totp: Optional[str] = Header(None)):
        auth.require_totp(x_totp)
        if key not in trader.risk.blocks:
            raise HTTPException(404, "沒有這個只出不進原因")
        trader.risk.unblock(key)
        return trader.risk.snapshot()

    @app.post("/api/emergency-stop", dependencies=[guard])
    async def emergency(body: Confirm):
        if not body.confirm:
            raise HTTPException(400, "請再確認一次")
        await trader.emergency_stop()
        return {"ok": True}

    @app.post("/api/risk/rearm", dependencies=[guard])
    async def rearm(body: Confirm, x_totp: Optional[str] = Header(None)):
        if not body.confirm:
            raise HTTPException(400, "請再確認一次")
        auth.require_totp(x_totp)
        try:
            await trader.safe_rearm()
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"ok": True, "risk": trader.risk.snapshot()}

    @app.post("/api/positions/{code}/close", dependencies=[guard])
    async def close(code: str, body: Confirm):
        if not body.confirm:
            raise HTTPException(400, "請再確認一次")
        if not await trader.close_position(code):
            raise HTTPException(404, "沒有這檔持倉")
        return {"ok": True}

    @app.post("/api/alerts/{alert_id}/ack", dependencies=[guard])
    def ack(alert_id: int):
        if not trader.notifier.ack(alert_id):
            raise HTTPException(404, "找不到這則通知")
        return {"ok": True}

    backtest_routes.register(app, trader, guard)
    watchlist_routes.register(app, trader, guard)
    journal_routes.register(app, trader, guard)

    # ---- 即時推播 ----
    @app.websocket("/ws")
    async def ws(websocket: WebSocket, token: str = ""):
        if not auth.check_token(token):
            await websocket.close(code=4401)
            return
        await websocket.accept()
        q = trader.bus.subscribe()
        try:
            await websocket.send_json({"kind": "status", "data": trader.snapshot()})
            while True:
                try:
                    event = await asyncio.wait_for(q.get(), timeout=25)
                    await websocket.send_json(event)
                except asyncio.TimeoutError:
                    await websocket.send_json({"kind": "ping"})
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            trader.bus.unsubscribe(q)

    # ---- 前端 ----
    if FRONTEND_DIST.exists():
        app.mount("/assets", StaticFiles(directory=FRONTEND_DIST / "assets"), name="assets")

        @app.get("/{path:path}", include_in_schema=False)
        def spa(path: str):
            # 檔名沒有雜湊值的檔案（index.html、sw.js、manifest）不能被快取，否則手機會一直停在舊版
            no_cache = {"Cache-Control": "no-cache"}
            f = FRONTEND_DIST / path
            if path and f.is_file() and FRONTEND_DIST in f.resolve().parents:
                return FileResponse(f, headers=no_cache)
            return FileResponse(FRONTEND_DIST / "index.html", headers=no_cache)

    return app
