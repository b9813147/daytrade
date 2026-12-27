"""監控清單編輯與選股建議。"""
from __future__ import annotations

import asyncio
import re
import threading
import uuid
from datetime import date, datetime
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel

from ..broker.base import shioaji_data_broker
from ..market import screener, screener_settings
from ..market.picker import TWSE_DAYTRADE, Picker, rank
from ..trader import Trader

CODE_RE = re.compile(r"^[0-9A-Z]{4,6}$")
MAX_ITEMS = 30


class WatchEntry(BaseModel):
    code: str
    note: str = ""


class WatchBody(BaseModel):
    items: List[WatchEntry]


class ScreenerConfigBody(BaseModel):
    values: Dict[str, Any] = {}
    reset: bool = False                 # true = 全部還原成 settings.yaml 的值


class ScreenBody(BaseModel):
    kinds: List[str] = ["weak"]
    volume_filters: bool = False
    mode: str = "trade"               # trade = 我要做空的交易日；data = 資料日
    day: Optional[str] = None         # YYYY-MM-DD；空白 = 最新


def register(app: FastAPI, trader: Trader, guard) -> None:
    picker = Picker(trader.settings.data_path / "picker")
    busy = {"picker": False}

    @app.get("/api/watchlist", dependencies=[guard])
    def get_watchlist():
        return {**trader.watchlist_state(), "max": MAX_ITEMS}

    @app.put("/api/watchlist", dependencies=[guard])
    def put_watchlist(body: WatchBody):
        if len(body.items) > MAX_ITEMS:
            raise HTTPException(400, f"監控清單最多 {MAX_ITEMS} 檔")
        names = picker.names()
        items, seen = [], set()
        for e in body.items:
            code = e.code.strip().upper()
            if not CODE_RE.match(code):
                raise HTTPException(400, f"股票代號 {e.code} 格式不對，例如 2330")
            if code in seen:
                continue
            seen.add(code)
            items.append({"code": code, "note": (e.note or names.get(code, "")).strip()[:40]})
        applied = trader.set_watchlist(items)
        return {**trader.watchlist_state(), "max": MAX_ITEMS, "applied": applied}

    # ---- 做空選股（stocksell 的三種類型＋收黑上漲型，背景執行）----
    screener.set_cache_dir(trader.settings.data_path / "screener")
    jobs: Dict[str, Dict[str, Any]] = {}
    lock = threading.Lock()

    def cfg():
        return screener_settings.effective(trader.settings.screener, trader.store.get_setting(screener_settings.KEY))

    @app.get("/api/screener/config", dependencies=[guard])
    def get_screener_config():
        return screener_settings.describe(trader.settings.screener, trader.store.get_setting(screener_settings.KEY))

    @app.put("/api/screener/config", dependencies=[guard])
    def put_screener_config(body: ScreenerConfigBody):
        saved = {} if body.reset else dict(trader.store.get_setting(screener_settings.KEY) or {})
        try:
            saved.update(screener_settings.validate(body.values))
            screener_settings.check_ranges(screener_settings.effective(trader.settings.screener, saved))
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        trader.store.set_setting(screener_settings.KEY, saved, trader.clock.now())
        return screener_settings.describe(trader.settings.screener, saved)

    def eligible(today: date):
        rows = picker._get("twse_daytrade", TWSE_DAYTRADE, today, False)
        return {r.get("Code", "").strip() for r in rows if r.get("Suspension") != "Y"}

    def run_job(job: Dict[str, Any], body: ScreenBody) -> None:
        temp = []

        def get_broker():                       # 尾盤爆量要查 1 分 K：用主程式的連線，沒有就臨時登入
            b = shioaji_data_broker(trader.broker)
            if b is None:
                raise RuntimeError("目前沒有連 Shioaji，查不到收盤量")
            if b.api is not None:
                return b
            from ..broker.shioaji_broker import ShioajiBroker
            tb = ShioajiBroker(b.secrets)
            tb.connect()
            temp.append(tb)
            return tb

        day = date.fromisoformat(body.day) if body.day else None
        conf = cfg()
        try:
            for kind in body.kinds:
                try:
                    out = screener.screen(conf,
                                          as_of=day if body.mode == "data" else None,
                                          trade_date=day if body.mode == "trade" else None,
                                          kind=kind, volume_filters=body.volume_filters,
                                          eligible_fn=eligible, get_broker=get_broker)
                    res = out.to_jsonable()
                    res["labels"] = screener.condition_labels(kind)
                    for p in res["picks"]:
                        p["lot_value"] = round(p["close"] * 1000)
                    job["results"].append(res)
                except Exception as exc:  # noqa: BLE001 -- 一種失敗不影響其他種
                    job["errors"][kind] = str(exc)
        finally:
            for tb in temp:
                tb.close()
            job["status"] = "done"
            job["finished"] = datetime.now().isoformat(timespec="seconds")

    @app.post("/api/screener", dependencies=[guard])
    def start_screen(body: ScreenBody):
        bad = [k for k in body.kinds if k not in screener.KINDS]
        if not body.kinds or bad:
            raise HTTPException(400, f"選股類型只能是 {'、'.join(screener.KINDS)}")
        if body.mode not in ("trade", "data"):
            raise HTTPException(400, "mode 只能是 trade 或 data")
        if body.day:
            try:
                d = date.fromisoformat(body.day)
            except ValueError as exc:
                raise HTTPException(400, "日期格式要是 YYYY-MM-DD") from exc
            if body.mode == "trade":
                try:
                    screener.as_of_for_trade_date(d)
                except ValueError as exc:
                    raise HTTPException(400, str(exc)) from exc
        with lock:
            if any(j["status"] == "running" for j in jobs.values()):
                raise HTTPException(409, "已經有選股在跑，請等它結束")
            job = {"id": uuid.uuid4().hex[:12], "status": "running", "results": [], "errors": {},
                   "started": datetime.now().isoformat(timespec="seconds"), "finished": None}
            jobs[job["id"]] = job
            for old in list(jobs)[:-10]:
                jobs.pop(old, None)
        threading.Thread(target=run_job, args=(job, body), daemon=True).start()
        return {"job_id": job["id"]}

    @app.get("/api/screener/{job_id}", dependencies=[guard])
    def get_screen(job_id: str):
        job = jobs.get(job_id)
        if job is None:
            raise HTTPException(404, "找不到這次選股（系統可能重啟過），請重新執行")
        return job

    @app.get("/api/picker", dependencies=[guard])
    async def get_picker(refresh: bool = False, min_value: float = Query(5e7, ge=0),
                         max_lot_value: Optional[float] = Query(None, gt=0), eligible_only: bool = True,
                         limit: int = Query(50, ge=1, le=200)):
        if busy["picker"]:
            raise HTTPException(409, "正在抓資料，請稍等")
        busy["picker"] = True
        try:
            cands, errors = await asyncio.get_running_loop().run_in_executor(
                None, lambda: picker.candidates(refresh=refresh))
        finally:
            busy["picker"] = False
        if not cands and errors:
            raise HTTPException(502, "；".join(errors))
        dates = sorted({x.data_date for x in cands if x.data_date})
        c = cfg()
        return {"data_date": dates[-1] if dates else None, "errors": errors, "total": len(cands),
                "items": rank(cands, min_value, max_lot_value, eligible_only, limit,
                              weights={"liquidity": c.rank_liquidity_weight, "volatility": c.rank_volatility_weight,
                                       "momentum": c.rank_momentum_weight}),
                "capital": trader.settings.trading.capital_twd}
