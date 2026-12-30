"""回測頁的 API：下載 K 棒、跑回測、看過去的報表。

回測在獨立子程序執行（一次只跑一個），不會卡住盤中的交易主程序。
"""
from __future__ import annotations

import asyncio
import copy
import multiprocessing
import sys
import threading
import uuid
from datetime import date, datetime
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from ..broker.base import shioaji_data_broker
from ..config import RiskConfig
from ..trader import Trader

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))          # backend/，讓 backtest 套件可以 import
from backtest import multi, service  # noqa: E402
from ..market import screener, screener_settings  # noqa: E402
from ..market.picker import TWSE_DAYTRADE, Picker  # noqa: E402


class FetchBody(BaseModel):
    code: str
    start: str
    end: str


class RunBody(BaseModel):
    file: str
    start: Optional[str] = None
    end: Optional[str] = None
    split: Optional[str] = None
    multiplier: Optional[int] = None
    params: Dict[str, Dict[str, Any]] = {}
    enabled: Dict[str, bool] = {}
    env: Dict[str, Dict[str, Any]] = {}            # 回測用的風控／成本／時間


class JobBody(BaseModel):
    source: str                       # watchlist = 監控清單；screened = 系統選股
    start: str
    end: str
    split: Optional[str] = None
    multiplier: Optional[int] = None
    params: Dict[str, Dict[str, Any]] = {}
    enabled: Dict[str, bool] = {}
    kinds: List[str] = ["weak", "top", "close"]
    volume_filters: bool = False
    env: Dict[str, Dict[str, Any]] = {}

LAST_KEY = "backtest.last"            # 上次回測用的參數，下次打開回測頁自動帶入


def register(app: FastAPI, trader: Trader, guard) -> None:
    state: Dict[str, Any] = {"pool": None, "running": False, "fetching": False}

    def pool() -> ProcessPoolExecutor:
        if state["pool"] is None:
            # spawn：不 fork 已經有券商連線與執行緒的主程序
            state["pool"] = ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context("spawn"))
        return state["pool"]

    def bad(exc: Exception) -> HTTPException:
        return HTTPException(400, str(exc))

    def settings_now():
        s = copy.deepcopy(trader.settings)
        s.risk = RiskConfig(**vars(trader.risk.cfg))        # 用設定頁目前的風控參數
        return s

    def remember(body) -> None:
        trader.store.set_setting(LAST_KEY, {"params": body.params, "enabled": body.enabled, "env": body.env},
                                 trader.clock.now(), record=False)

    names_cache = Picker(trader.settings.data_path / "picker")

    def with_names(res: Dict[str, Any]) -> Dict[str, Any]:
        """補上這份結果用到的股票名稱（只讀本機快取）。選股時查到的名稱存在 meta，下市股票也有。"""
        meta = res.get("meta") or {}
        used = {t["code"] for t in res.get("trades") or []}
        used |= {x["code"] for x in (res.get("short_of_funds") or []) + (res.get("signals") or [])}
        used |= {c for per in (meta.get("picks") or {}).values() for lst in per.values() for c in lst}
        known = {**names_cache.names(), **{i["code"]: i["note"] for i in trader.watchlist_state()["items"] if i.get("note")},
                 **(meta.get("names") or {})}
        return {**res, "names": {c: known[c] for c in sorted(used) if known.get(c)}}

    def can_fetch() -> bool:
        return shioaji_data_broker(trader.broker) is not None

    @app.get("/api/backtest/options", dependencies=[guard])
    def options():
        s = trader.settings
        return {
            "files": service.list_bar_files(s), "reports": service.list_reports(s),
            "strategies": service.strategy_options(s),
            "env": service.env_options(settings_now()), "last": trader.store.get_setting(LAST_KEY) or {},
            "watchlist": [{"code": i["code"], "note": i.get("note", "")} for i in trader.watchlist_state()["items"]],
            "screener_kinds": screener.KINDS,
            "default_multiplier": service.DEFAULT_MULTIPLIER, "slippage_ticks": s.costs.slippage_ticks_backtest,
            "can_fetch": can_fetch(), "running": state["running"], "fetching": state["fetching"],
        }

    @app.post("/api/backtest/fetch", dependencies=[guard])
    async def fetch(body: FetchBody):
        try:
            code, start, end = service.validate_fetch(body.code, body.start, body.end)
        except service.BacktestError as exc:
            raise bad(exc) from exc
        if not can_fetch():
            raise HTTPException(400, "目前沒有連 Shioaji（例如重播模式），不能下載 K 棒")
        if state["fetching"]:
            raise HTTPException(409, "已經在下載了，請稍等")
        out = service.bars_dir(trader.settings) / f"{code}-{start}-{end}.csv"

        def work() -> int:
            broker = shioaji_data_broker(trader.broker)
            if broker.api is not None:
                return service.fetch_kbars(broker, code, start, end, out)
            from ..broker.shioaji_broker import ShioajiBroker        # 主程序還沒登入時，臨時登入一次
            tmp = ShioajiBroker(broker.secrets)
            tmp.connect()
            try:
                return service.fetch_kbars(tmp, code, start, end, out)
            finally:
                tmp.close()

        state["fetching"] = True
        try:
            n = await asyncio.get_running_loop().run_in_executor(None, work)
        except Exception as exc:  # noqa: BLE001 -- 券商錯誤直接回給使用者看
            raise HTTPException(502, f"下載失敗：{exc}") from exc
        finally:
            state["fetching"] = False
        if n == 0:
            out.unlink(missing_ok=True)
            raise HTTPException(400, "這段期間沒有 K 棒資料（股票代號或日期可能不對）")
        return {"file": out.name, "bars": n}

    @app.post("/api/backtest/run", dependencies=[guard])
    async def run(body: RunBody):
        if state["running"]:
            raise HTTPException(409, "已經有回測在跑，請等它結束")
        try:
            service.apply_params(settings_now(), body.params, body.enabled, body.env)    # 先檢查，錯了馬上回
        except service.BacktestError as exc:
            raise bad(exc) from exc
        remember(body)
        state["running"] = True
        try:
            fut = pool().submit(service.run_backtest, settings_now(), body.file, body.start, body.end, body.split,
                                body.multiplier, body.params, body.enabled, None, None, body.env)
            return with_names(await asyncio.wrap_future(fut))
        except service.BacktestError as exc:
            raise bad(exc) from exc
        except BrokenProcessPool as exc:                     # 子程序掛掉（例如記憶體不足），下次重開一個
            state["pool"] = None
            raise HTTPException(500, "回測程序意外結束，請縮小日期範圍再試一次") from exc
        finally:
            state["running"] = False

    # ---- 監控清單／系統選股回測（背景工作：先抓資料，再丟到子程序跑）----
    jobs: Dict[str, Dict[str, Any]] = {}

    def run_job(job: Dict[str, Any], body: JobBody, start: date, end: date, split_day) -> None:
        temp = []

        def get_broker():
            b = shioaji_data_broker(trader.broker)
            if b is None:
                raise RuntimeError("目前沒有連 Shioaji，抓不到 1 分 K")
            if b.api is not None:
                return b
            from ..broker.shioaji_broker import ShioajiBroker
            tb = ShioajiBroker(b.secrets)
            tb.connect()
            temp.append(tb)
            return tb

        def progress(msg: str) -> None:
            job["progress"] = msg

        try:
            cache = multi.BarCache(service.bars_dir(trader.settings) / "cache", get_broker)
            picks = close_of = None
            codes = None
            if body.source == "screened":
                screener.set_cache_dir(trader.settings.data_path / "screener")
                scfg = screener_settings.effective(trader.settings.screener,
                                                   trader.store.get_setting(screener_settings.KEY))
                try:
                    rows = Picker(trader.settings.data_path / "picker")._get("twse_daytrade", TWSE_DAYTRADE,
                                                                             date.today(), False)
                    eligible = {r.get("Code", "").strip() for r in rows if r.get("Suspension") != "Y"}
                except Exception:  # noqa: BLE001 -- 沒有當沖清單也能跑，只是不過濾
                    eligible = None
                need_close = ("close" in body.kinds or body.volume_filters) and scfg.min_closing_volume_ratio > 0
                lookup = screener.ClosingVolumeLookup(get_broker) if need_close else None
                picks, close_of, stock_names = multi.screened_picks(scfg, body.kinds, start, end, eligible, lookup,
                                                          body.volume_filters, progress)
                if not picks:
                    raise service.BacktestError("這段期間沒有可以選股的交易日（資料可能還沒公布）")
            else:
                codes = [i["code"] for i in trader.watchlist_state()["items"]]
            bars, prev_closes, notes = multi.prepare(body.source, start, end, cache, codes, picks, close_of, progress)
            if cache.fetched:
                notes.append(f"這次從永豐下載了 {cache.fetched} 個「股票／月份」的 1 分 K，之後會用本機快取")
            progress("回測中…")
            cfg = service.apply_params(settings_now(), body.params, body.enabled, body.env)
            kinds_label = "＋".join(screener.KINDS[k] for k in body.kinds)
            label = f"系統選股（{kinds_label}）" if body.source == "screened" else "監控清單（" + "、".join(codes or []) + "）"
            extra = {"source": body.source, "data_note": "；".join(notes) or None}
            if picks is not None:
                extra["picks"] = {d.isoformat(): per for d, per in picks.items()}
                chosen = {c for per in picks.values() for lst in per.values() for c in lst}
                extra["names"] = {c: stock_names[c] for c in sorted(chosen) if stock_names.get(c)}
            fut = pool().submit(service.run_loaded, cfg, bars, label, split_day,
                                int(body.multiplier or service.DEFAULT_MULTIPLIER), None, trader.settings,
                                prev_closes, extra)
            job["result"] = with_names(fut.result())
            job["status"] = "done"
        except BrokenProcessPool:
            state["pool"] = None
            job["error"], job["status"] = "回測程序意外結束，請縮小日期範圍再試一次", "failed"
        except Exception as exc:  # noqa: BLE001 -- 顯示給使用者
            job["error"], job["status"] = str(exc), "failed"
        finally:
            for tb in temp:
                tb.close()
            state["running"] = False
            job["progress"] = ""

    @app.post("/api/backtest/jobs", dependencies=[guard])
    def start_job(body: JobBody):
        if body.source not in ("watchlist", "screened"):
            raise HTTPException(400, "資料來源只能是監控清單或系統選股")
        if body.source == "screened" and (not body.kinds or any(k not in screener.KINDS for k in body.kinds)):
            raise HTTPException(400, f"選股類型只能是 {'、'.join(screener.KINDS.values())}")
        try:
            start, end = service.parse_day(body.start, "開始日期"), service.parse_day(body.end, "結束日期")
            split_day = service.parse_day(body.split, "切分日期")
        except service.BacktestError as exc:
            raise bad(exc) from exc
        if not start or not end or start > end:
            raise HTTPException(400, "請填開始與結束日期，且開始不能晚於結束")
        if (end - start).days > multi.MAX_DAYS:
            raise HTTPException(400, f"一次最多回測 {multi.MAX_DAYS} 天，請縮短期間")
        try:
            service.apply_params(settings_now(), body.params, body.enabled, body.env)    # 先檢查，錯了馬上回
        except service.BacktestError as exc:
            raise bad(exc) from exc
        if not can_fetch():
            raise HTTPException(400, "目前沒有連 Shioaji（例如重播模式），抓不到 1 分 K")
        if state["running"]:
            raise HTTPException(409, "已經有回測在跑，請等它結束")
        remember(body)
        state["running"] = True
        job = {"id": uuid.uuid4().hex[:12], "status": "running", "progress": "準備中…", "result": None,
               "error": None, "started": datetime.now().isoformat(timespec="seconds")}
        jobs[job["id"]] = job
        for old in list(jobs)[:-10]:
            jobs.pop(old, None)
        threading.Thread(target=run_job, args=(job, body, start, end, split_day), daemon=True).start()
        return {"job_id": job["id"]}

    @app.get("/api/backtest/jobs/{job_id}", dependencies=[guard])
    def get_job(job_id: str):
        job = jobs.get(job_id)
        if job is None:
            raise HTTPException(404, "找不到這次回測（系統可能重啟過），請重新執行")
        return job

    @app.get("/api/backtest/chart", dependencies=[guard])
    def chart(code: str, day: str, report: str = ""):
        try:
            return service.chart_bars(trader.settings, code, day, report)
        except service.BacktestError as exc:
            raise bad(exc) from exc

    @app.get("/api/backtest/reports/{name}", dependencies=[guard])
    def report(name: str):
        try:
            return with_names(service.load_report(trader.settings, name))
        except service.BacktestError as exc:
            raise HTTPException(404, str(exc)) from exc
