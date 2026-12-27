"""模擬當沖日誌。

使用者盤中自己決定做多或做空，系統用「按下當時」的買賣價記錄，累積後統計有沒有優勢。
跟自動交易完全分開：只查行情，不經過執行模組、不占風控額度、不送任何委託。

為了讓統計可信：
- 成交價一律是當下報價（買用賣價、賣用買價），不能補登、改價或刪除。
- 沒平倉的由系統在收盤前平倉；鎖漲跌停平不掉的，用最後成交價結算並標記。
- 系統沒開著而錯過平倉的，之後用當天收盤的 K 棒補結。
"""
from __future__ import annotations

import logging
import random
import threading
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any, Callable, Dict, List, Optional

from ..config import CostConfig
from ..core.models import Action, Side
from ..core.prices import round_to_tick
from ..position.book import leg_costs

log = logging.getLogger(__name__)

# 微台、小台：每點幾元。只做日盤
FUTURES = {"TMF": ("微型臺指", 10), "MXF": ("小型臺指", 50)}
FUTURES_TAX = 0.00002                         # 期交稅，買賣各收一次
HOURS = {                                     # (開始, 最後進場, 系統強制平倉)
    "stock": (time(9, 0), time(13, 15), time(13, 23)),      # 13:25 起是收盤集合競價
    "future": (time(8, 45), time(13, 15), time(13, 28)),    # 結算日近月 13:30 就收盤，統一提早
}
SESSION_END = {"stock": time(13, 25), "future": time(13, 30)}   # 到這之前都持續嘗試平倉
MAX_OPEN = 5
MAX_QTY = 10
REASONS = {
    "short": ["跌破開盤區間", "跌破後反彈空", "跌破均價線", "開高轉弱", "爆量不漲", "五檔賣壓重", "大盤轉弱", "盤感", "其他"],
    "long": ["突破開盤區間", "站上均價線", "開低轉強", "急跌反彈", "五檔買盤強", "大盤轉強", "盤感", "其他"],
}
FEES_KEY = "journal.fees"
DEFAULT_FEES = {"TMF": 15.0, "MXF": 25.0}     # 期貨單邊手續費（元／口），網頁可改


class JournalError(ValueError):
    """使用者可以理解的錯誤（API 回 400）。"""


@dataclass
class QuoteNow:
    code: str
    bid: float
    ask: float
    last: float
    ts: datetime


@dataclass
class Info:
    code: str
    name: str
    kind: str                                 # stock / future
    multiplier: int
    day_trade: str = "Yes"                    # Yes / OnlyBuy / No


class Provider:
    """行情來源。實作在 provider.py；測試用假的。"""

    def info(self, code: str) -> Info:
        raise NotImplementedError

    def quotes(self, codes: List[str]) -> Dict[str, QuoteNow]:
        raise NotImplementedError

    def day_close(self, code: str, day: date) -> Optional[float]:
        """指定交易日日盤最後成交價；查不到回傳 None。"""
        raise NotImplementedError


class JournalService:
    def __init__(self, store, clock, calendar, costs: CostConfig, provider: Provider):
        self.store, self.clock, self.calendar = store, clock, calendar
        self.costs, self.provider = costs, provider
        self._lock = threading.RLock()        # 進場、平倉、背景檢查一次只做一件
        self._settled_try: Dict[int, datetime] = {}
        self._quote_failed = False

    # ---- 費用 ----
    def fees(self) -> Dict[str, float]:
        return {**DEFAULT_FEES, **(self.store.get_setting(FEES_KEY) or {})}

    def set_fees(self, values: Dict[str, Any]) -> Dict[str, float]:
        out = self.fees()
        for k, v in values.items():
            if k not in DEFAULT_FEES:
                raise JournalError(f"沒有這個手續費欄位：{k}")
            try:
                f = float(v)
            except (TypeError, ValueError) as exc:
                raise JournalError("手續費要填數字") from exc
            if not 0 <= f <= 500:
                raise JournalError("手續費要在 0～500 元")
            out[k] = f
        self.store.set_setting(FEES_KEY, out, self.clock.now())
        return out

    def _cost(self, t: Dict[str, Any], exit_price: float) -> float:
        if t["kind"] == "future":
            value = (t["entry_price"] + exit_price) * t["multiplier"] * t["qty"]
            return 2 * self.fees()[t["code"]] * t["qty"] + value * FUTURES_TAX
        side = Side(t["side"])
        return (leg_costs(t["entry_price"], t["qty"], t["multiplier"], self.costs, Action.to_open(side))
                + leg_costs(exit_price, t["qty"], t["multiplier"], self.costs, Action.to_close(side)))

    # ---- 報價 ----
    def _info(self, code: str) -> Info:
        code = (code or "").strip().upper()
        if not code:
            raise JournalError("請輸入股票代號，或選微台、小台")
        return self.provider.info(code)

    @staticmethod
    def _fresh(q: Optional[QuoteNow], now: datetime, kind: str) -> bool:
        """要是今天日盤開盤後的報價。期貨凌晨夜盤也是「今天」，所以要比到開盤時間。"""
        return q is not None and q.ts >= datetime.combine(now.date(), HOURS[kind][0])

    def quote(self, code: str) -> Dict[str, Any]:
        info, now = self._info(code), self.clock.now()
        q = self.provider.quotes([info.code]).get(info.code)
        if q is None:
            raise JournalError(f"查不到 {info.code} 的報價")
        return {"code": info.code, "name": info.name, "kind": info.kind, "multiplier": info.multiplier,
                "day_trade": info.day_trade, "bid": q.bid or None, "ask": q.ask or None, "last": q.last,
                "ts": q.ts.isoformat(timespec="seconds"), "today": self._fresh(q, now, info.kind),
                "can_enter": self._entry_block(info, now) is None}

    def _entry_block(self, info: Info, now: datetime) -> Optional[str]:
        start, last, _ = HOURS[info.kind]
        if not self.calendar.is_trading_day(now.date()):
            return "今天沒有開盤"
        if not start <= now.time() < last:
            return f"進場時間是 {start:%H:%M}～{last:%H:%M}"
        return None

    # ---- 進場 ----
    def open(self, code: str, side: str, qty: int, reason: str, note: str = "",
             stop_pct: Optional[float] = None) -> Dict[str, Any]:
        with self._lock:
            info, now = self._info(code), self.clock.now()
            if side not in ("long", "short"):
                raise JournalError("方向只能是做多或做空")
            if not isinstance(qty, int) or not 1 <= qty <= MAX_QTY:
                raise JournalError(f"數量要在 1～{MAX_QTY}")
            reason = (reason or "").strip()
            if reason not in REASONS[side]:
                raise JournalError("請選一個進場理由")
            if stop_pct is not None and not 0.05 <= stop_pct <= 10:
                raise JournalError("停損要在 0.05%～10%")
            block = self._entry_block(info, now)
            if block:
                raise JournalError(block)
            if info.day_trade == "No":
                raise JournalError(f"{info.code} 今天不能當沖")
            if side == "short" and info.day_trade != "Yes":
                raise JournalError(f"{info.code} 只能先買後賣，不能放空")
            opened = self.store.journal_open()
            if any(t["code"] == info.code for t in opened):
                raise JournalError(f"{info.code} 已經有一筆還沒平倉")
            if len(opened) >= MAX_OPEN:
                raise JournalError(f"最多同時 {MAX_OPEN} 筆，請先平倉")
            q = self.provider.quotes([info.code]).get(info.code)
            if not self._fresh(q, now, info.kind):
                raise JournalError(f"{info.code} 今天還沒有成交，沒有可用的報價")
            price = q.ask if side == "long" else q.bid
            if price <= 0:
                raise JournalError("現在沒有賣方報價（可能鎖漲停），買不到" if side == "long"
                                   else "現在沒有買方報價（可能鎖跌停），賣不掉")
            sign = 1 if side == "long" else -1
            stop = None
            if stop_pct is not None:
                raw = price * (1 - sign * stop_pct / 100)
                stop = float(round(raw)) if info.kind == "future" else round_to_tick(raw)
                if (price - stop) * sign <= 0:
                    raise JournalError("停損離進場價太近，請設大一點")
            tid = self.store.journal_insert({
                "trade_date": now.date(), "code": info.code, "name": info.name, "kind": info.kind, "side": side,
                "qty": qty, "multiplier": info.multiplier, "entry_ts": now, "entry_price": price, "reason": reason,
                "note": (note or "").strip()[:200], "stop": stop})
            return self.store.journal_get(tid)

    # ---- 平倉 ----
    def _close(self, t: Dict[str, Any], price: float, ts: datetime, why: str) -> Dict[str, Any]:
        sign = 1 if t["side"] == "long" else -1
        gross = (price - t["entry_price"]) * sign * t["qty"] * t["multiplier"]
        cost = self._cost(t, price)
        self.store.journal_close(t["id"], ts, price, why, round(gross, 2), round(cost, 2), round(gross - cost, 2))
        return self.store.journal_get(t["id"])

    @staticmethod
    def _exit_price(t: Dict[str, Any], q: QuoteNow) -> float:
        return q.bid if t["side"] == "long" else q.ask

    def close(self, trade_id: int) -> Dict[str, Any]:
        with self._lock:
            t, now = self.store.journal_get(trade_id), self.clock.now()
            if t is None:
                raise JournalError("找不到這筆紀錄")
            if t["exit_ts"]:
                raise JournalError("這筆已經平倉了")
            start, _, force = HOURS[t["kind"]]
            if t["trade_date"] != now.date().isoformat() or not start <= now.time() <= force:
                raise JournalError("現在不能手動平倉，系統會用當天收盤前的價格結算")
            q = self.provider.quotes([t["code"]]).get(t["code"])
            if not self._fresh(q, now, t["kind"]):
                raise JournalError("暫時查不到報價，請再按一次")
            price = self._exit_price(t, q)
            if price <= 0:
                raise JournalError("現在沒有對手報價（鎖漲停或跌停），平不掉")
            return self._close(t, price, now, "手動平倉")

    # ---- 背景：停損、收盤前平倉、補結 ----
    def tick(self) -> int:
        """每隔幾秒呼叫一次。回傳平掉幾筆。沒有未平倉時不查行情。"""
        if not self.store.journal_open():
            return 0
        with self._lock:
            now = self.clock.now()
            today = now.date().isoformat()
            opened = self.store.journal_open()
            n = 0
            live = [t for t in opened if t["trade_date"] == today and now.time() < SESSION_END[t["kind"]]]
            if live:
                quotes: Dict[str, QuoteNow] = {}
                try:
                    quotes = self.provider.quotes(sorted({t["code"] for t in live}))
                    self._quote_failed = False
                except Exception as exc:  # noqa: BLE001 -- 斷線時下次再試，只記一次，不洗版
                    if not self._quote_failed:
                        log.warning("日誌查不到報價，暫時不能檢查停損：%s", exc)
                    self._quote_failed = True
                for t in live:
                    q = quotes.get(t["code"])
                    if not self._fresh(q, now, t["kind"]):
                        continue
                    price = self._exit_price(t, q)
                    if price <= 0:                      # 鎖漲跌停，等打開；真的打不開由 _settle 結算
                        continue
                    sign = 1 if t["side"] == "long" else -1
                    if now.time() >= HOURS[t["kind"]][2]:
                        self._close(t, price, now, "收盤前自動平倉")
                    elif t["stop"] is not None and (price - t["stop"]) * sign <= 0:
                        self._close(t, price, now, "停損")
                    else:
                        continue
                    n += 1
            for t in self.store.journal_open():
                n += self._settle(t, now)
            return n

    def _settle(self, t: Dict[str, Any], now: datetime) -> int:
        """收盤後還沒平掉的（鎖住，或系統當時沒開）：用當天最後成交價結算。每筆 10 分鐘最多查一次。"""
        day = date.fromisoformat(t["trade_date"])
        if now < datetime.combine(day, time(13, 50)):
            return 0
        last_try = self._settled_try.get(t["id"])
        if last_try and now - last_try < timedelta(minutes=10):
            return 0
        self._settled_try[t["id"]] = now
        price = self.provider.day_close(t["code"], day)
        if not price:
            log.warning("日誌第 %s 筆 %s 查不到 %s 的收盤價，稍後再試", t["id"], t["code"], day)
            return 0
        self._close(t, price, datetime.combine(day, time(13, 30)), "收盤價補結")
        return 1

    # ---- 查詢 ----
    def opened(self) -> List[Dict[str, Any]]:
        rows, now = self.store.journal_open(), self.clock.now()
        quotes: Dict[str, QuoteNow] = {}
        if rows:
            try:
                quotes = self.provider.quotes(sorted({t["code"] for t in rows}))
            except Exception as exc:  # noqa: BLE001 -- 查不到報價也要能看到紀錄
                log.info("日誌查詢報價失敗：%s", exc)
        for t in rows:
            q = quotes.get(t["code"])
            price = self._exit_price(t, q) if self._fresh(q, now, t["kind"]) else 0
            t["now"] = price or None
            t["net_now"] = None
            if price:
                sign = 1 if t["side"] == "long" else -1
                t["net_now"] = round((price - t["entry_price"]) * sign * t["qty"] * t["multiplier"] - self._cost(t, price))
        return rows

    def history(self, limit: int = 200) -> List[Dict[str, Any]]:
        return self.store.journal_closed(limit)

    def stats(self) -> Dict[str, Any]:
        return summarize(self.store.journal_closed(None))


# ---------------------------------------------------------------- 統計

def _pct(t: Dict[str, Any]) -> float:
    """淨損益 ÷ 進場金額（%），讓不同價位、不同張數可以比較。"""
    return t["net"] / (t["entry_price"] * t["multiplier"] * t["qty"]) * 100


def _group(rows: List[Dict[str, Any]], key: Callable[[Dict[str, Any]], str]) -> List[Dict[str, Any]]:
    g: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for t in rows:
        g[key(t)].append(t)
    out = [{"key": k, "trades": len(v), "net": round(sum(t["net"] for t in v)),
            "win_rate": sum(t["net"] > 0 for t in v) / len(v),
            "avg_pct": round(sum(map(_pct, v)) / len(v), 3)} for k, v in g.items()]
    return sorted(out, key=lambda r: r["net"], reverse=True)


def _range90(rows: List[Dict[str, Any]]) -> Optional[List[float]]:
    """每筆平均報酬率的 90% 區間：以「天」為單位重抽，同一天的交易不當成互相獨立。"""
    days: Dict[str, List[float]] = defaultdict(list)
    for t in rows:
        days[t["trade_date"]].append(_pct(t))
    if len(days) < 5:
        return None
    pool = [(sum(v), len(v)) for v in days.values()]
    rnd, means = random.Random(1), []
    for _ in range(1000):
        s = rnd.choices(pool, k=len(pool))
        means.append(sum(a for a, _ in s) / sum(n for _, n in s))
    means.sort()
    return [round(means[50], 3), round(means[949], 3)]


TARGET = 100                                  # 至少幾筆才下結論


def summarize(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    n = len(rows)
    if not n:
        return {"trades": 0, "target": TARGET, "verdict": "start"}
    nets = sorted((t["net"] for t in rows), reverse=True)
    wins, losses = sum(x for x in nets if x > 0), -sum(x for x in nets if x < 0)
    by_day: Dict[str, float] = defaultdict(float)
    for t in rows:
        by_day[t["trade_date"]] += t["net"]
    best = sorted(by_day.values(), reverse=True)
    net, without_best = sum(nets), sum(best[3:])
    ci = _range90(rows)
    if n < TARGET:
        verdict = "collecting"
    elif net > 0 and without_best > 0 and ci is not None and ci[0] > 0:
        verdict = "promising"
    elif net > 0:
        verdict = "unclear"
    else:
        verdict = "losing"
    return {
        "trades": n, "target": TARGET, "days": len(by_day), "verdict": verdict, "net": round(net),
        "gross": round(sum(t["gross"] for t in rows)), "costs": round(sum(t["costs"] for t in rows)),
        "win_rate": sum(x > 0 for x in nets) / n, "avg_pct": round(sum(map(_pct, rows)) / n, 3), "range90": ci,
        "profit_factor": round(wins / losses, 2) if losses else None,
        "without_best3": round(without_best) if len(best) > 3 else None,
        "worst": round(nets[-1]), "best": round(nets[0]),
        "by_reason": _group(rows, lambda t: t["reason"]),
        "by_hour": sorted(_group(rows, lambda t: t["entry_ts"][11:13] + " 點"), key=lambda r: r["key"]),
        "by_side": _group(rows, lambda t: "做多" if t["side"] == "long" else "做空"),
        "by_kind": _group(rows, lambda t: "個股" if t["kind"] == "stock" else t["name"]),
        "by_exit": _group(rows, lambda t: t["exit_reason"]),
    }
