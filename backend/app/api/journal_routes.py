"""模擬當沖日誌的 API。只記錄，不下單。"""
from __future__ import annotations

from typing import Any, Dict, Optional

from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel

from ..journal.provider import ShioajiProvider
from ..journal.service import FUTURES, HOURS, MAX_QTY, REASONS, JournalError, JournalService
from ..trader import Trader


class OpenBody(BaseModel):
    code: str
    side: str
    qty: int = 1
    reason: str
    note: str = ""
    stop_pct: Optional[float] = None


class FeesBody(BaseModel):
    values: Dict[str, Any]


def register(app: FastAPI, trader: Trader, guard, provider=None) -> JournalService:
    svc = JournalService(trader.store, trader.clock, trader.calendar, trader.settings.costs,
                         provider or ShioajiProvider(trader))

    def call(fn, *args, **kw):
        try:
            return fn(*args, **kw)
        except JournalError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.get("/api/journal", dependencies=[guard])
    def overview(limit: int = Query(200, ge=1, le=2000)):
        return {"open": svc.opened(), "history": svc.history(limit), "stats": svc.stats()}

    @app.get("/api/journal/options", dependencies=[guard])
    def options():
        return {"reasons": REASONS, "max_qty": MAX_QTY, "fees": svc.fees(),
                "futures": {k: {"name": n, "multiplier": m} for k, (n, m) in FUTURES.items()},
                "fee_discount": trader.settings.costs.fee_discount,
                "hours": {k: [f"{x:%H:%M}" for x in v] for k, v in HOURS.items()},
                "watchlist": [{"code": i["code"], "note": i.get("note", "")} for i in trader.watchlist_state()["items"]]}

    @app.get("/api/journal/quote/{code}", dependencies=[guard])
    def quote(code: str):
        return call(svc.quote, code)

    @app.post("/api/journal", dependencies=[guard])
    def open_trade(body: OpenBody):
        return call(svc.open, body.code, body.side, body.qty, body.reason, body.note, body.stop_pct)

    @app.post("/api/journal/{trade_id}/close", dependencies=[guard])
    def close_trade(trade_id: int):
        return call(svc.close, trade_id)

    @app.put("/api/journal/fees", dependencies=[guard])
    def put_fees(body: FeesBody):
        return call(svc.set_fees, body.values)

    app.state.journal = svc
    return svc
