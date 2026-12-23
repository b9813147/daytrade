"""選股建議：參考 stocksell 的 daily_picker。

用前一交易日的公開資料，把上市、上櫃個股依「流動性、振幅、漲跌幅」打分排序，給網頁點選加入監控清單。
- 上市：證交所 STOCK_DAY_ALL（量價）＋ TWTB4U（當沖標的，Suspension = Y 表示暫停）。
- 上櫃：櫃買中心每日收盤行情＋「暫停先賣後買」預告表（不在暫停期間就視為可當沖）。
- 只保留 4 位數字、非 00 開頭的代號（排除 ETF、權證、特別股）。
- 本系統多空都做，所以漲跌幅用絕對值評分（大漲、大跌都算有表現）。
資料每天快取一份在 data/picker/，避免重複打 API。
"""
from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

log = logging.getLogger(__name__)

TWSE_DAY_ALL = "https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL"
TWSE_DAYTRADE = "https://openapi.twse.com.tw/v1/exchangeReport/TWTB4U"
TPEX_DAILY = "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes"
TPEX_SUSPEND = "https://www.tpex.org.tw/openapi/v1/tpex_intraday_trading_pre"

WEIGHTS = {"liquidity": 0.3, "volatility": 0.3, "momentum": 0.4}      # 跟 stocksell 預設一樣


@dataclass
class Candidate:
    code: str
    name: str
    market: str                 # 上市 / 上櫃
    data_date: str              # 資料日期（西元）
    close: float
    change_pct: float           # 漲跌幅 %
    amplitude_pct: float        # 振幅 %（(高 - 低) / 收盤）
    value: float                # 成交值（元）
    volume_lots: int            # 成交量（張）
    lot_value: float            # 一張金額
    day_trade: bool             # 今天可以現股當沖
    score: float = 0.0


def plain_stock(code: str) -> bool:
    return len(code) == 4 and code.isdigit() and not code.startswith("00")


def _num(v: Any) -> Optional[float]:
    try:
        return float(str(v).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def _roc(s: str) -> Optional[date]:
    """民國年 YYYMMDD → date。"""
    s = str(s or "").strip()
    try:
        return date(int(s[:-4]) + 1911, int(s[-4:-2]), int(s[-2:]))
    except (ValueError, IndexError):
        return None


class Picker:
    def __init__(self, cache_dir: Path, fetch=None):
        self.cache_dir = Path(cache_dir)
        self._fetch = fetch or self._http_get

    @staticmethod
    def _http_get(url: str) -> List[Dict]:
        import httpx
        r = httpx.get(url, timeout=20, headers={"User-Agent": "daytrade-picker"})
        r.raise_for_status()
        return r.json()

    def _get(self, name: str, url: str, today: date, refresh: bool) -> List[Dict]:
        path = self.cache_dir / f"{name}_{today.isoformat()}.json"
        if path.exists() and not refresh:
            return json.loads(path.read_text(encoding="utf-8"))
        rows = self._fetch(url)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
        for old in sorted(self.cache_dir.glob(f"{name}_*.json"))[:-5]:       # 只留最近幾天
            old.unlink(missing_ok=True)
        return rows

    # ---- 讀資料 ----
    def _twse(self, today: date, refresh: bool) -> List[Candidate]:
        rows = self._get("twse_day_all", TWSE_DAY_ALL, today, refresh)
        dt_rows = self._get("twse_daytrade", TWSE_DAYTRADE, today, refresh)
        eligible = {r.get("Code", "").strip() for r in dt_rows if r.get("Suspension") != "Y"}
        out = []
        for r in rows:
            code = str(r.get("Code", "")).strip()
            if not plain_stock(code):
                continue
            c = self._make(code, r.get("Name", ""), "上市", r.get("Date"), r.get("ClosingPrice"), r.get("Change"),
                           r.get("HighestPrice"), r.get("LowestPrice"), r.get("TradeValue"), r.get("TradeVolume"),
                           code in eligible)
            if c:
                out.append(c)
        return out

    def _tpex(self, today: date, refresh: bool) -> List[Candidate]:
        rows = self._get("tpex_daily", TPEX_DAILY, today, refresh)
        sus_rows = self._get("tpex_suspend", TPEX_SUSPEND, today, refresh)
        suspended = set()
        for r in sus_rows:
            a, b = _roc(r.get("FirstDayToSuspendSellThenBuy")), _roc(r.get("DayOfReinstatingSellThenBuy"))
            if a and b and a <= today < b:
                suspended.add(str(r.get("SecuritiesCompanyCode", "")).strip())
        out = []
        for r in rows:
            code = str(r.get("SecuritiesCompanyCode", "")).strip()
            if not plain_stock(code):
                continue
            c = self._make(code, r.get("CompanyName", ""), "上櫃", r.get("Date"), r.get("Close"), r.get("Change"),
                           r.get("High"), r.get("Low"), r.get("TransactionAmount"), r.get("TradingShares"),
                           code not in suspended)
            if c:
                out.append(c)
        return out

    @staticmethod
    def _make(code, name, market, roc_date, close, change, high, low, value, shares, day_trade) -> Optional[Candidate]:
        close, change, high, low = _num(close), _num(change), _num(high), _num(low)
        value, shares = _num(value), _num(shares)
        if not close or close <= 0 or change is None or high is None or low is None or not value:
            return None
        prev = close - change
        if prev <= 0:
            return None
        d = _roc(roc_date)
        return Candidate(code, str(name).strip(), market, d.isoformat() if d else "", close,
                         round(change / prev * 100, 2), round((high - low) / close * 100, 2), value,
                         int((shares or 0) // 1000), close * 1000, bool(day_trade))

    # ---- 排行 ----
    def candidates(self, today: Optional[date] = None, refresh: bool = False) -> Tuple[List[Candidate], List[str]]:
        today = today or date.today()
        out, errors = [], []
        for label, fn in (("上市", self._twse), ("上櫃", self._tpex)):
            try:
                out.extend(fn(today, refresh))
            except Exception as exc:  # noqa: BLE001 -- 一邊抓不到，另一邊照樣給
                log.warning("取得%s資料失敗：%s", label, exc)
                errors.append(f"{label}資料取得失敗：{exc}")
        return out, errors

    def names(self, today: Optional[date] = None) -> Dict[str, str]:
        """只讀快取（不連網路），給加入監控清單時補股票名稱。"""
        today = today or date.today()
        out: Dict[str, str] = {}
        for name, code_key, name_key in (("twse_day_all", "Code", "Name"), ("tpex_daily", "SecuritiesCompanyCode", "CompanyName")):
            files = sorted(self.cache_dir.glob(f"{name}_*.json"))
            if not files:
                continue
            try:
                for r in json.loads(files[-1].read_text(encoding="utf-8")):
                    out[str(r.get(code_key, "")).strip()] = str(r.get(name_key, "")).strip()
            except (OSError, ValueError):
                continue
        return out


def rank(cands: List[Candidate], min_value: float = 5e7, max_lot_value: Optional[float] = None,
         eligible_only: bool = True, limit: int = 50, weights: Optional[Dict[str, float]] = None) -> List[Dict[str, Any]]:
    """成交值低於 min_value 的直接排除；其餘依流動性、振幅、漲跌幅（絕對值）的百分位加權打分。"""
    pool = [c for c in cands if c.value >= min_value and (not eligible_only or c.day_trade)
            and (max_lot_value is None or c.lot_value <= max_lot_value)]
    if not pool:
        return []

    def pct_rank(values: List[float]) -> List[float]:
        order = sorted(range(len(values)), key=lambda i: values[i])
        ranks = [0.0] * len(values)
        for r, i in enumerate(order):
            ranks[i] = r / (len(values) - 1) if len(values) > 1 else 1.0
        return ranks

    w = {**WEIGHTS, **(weights or {})}
    liq = pct_rank([c.value for c in pool])
    vol = pct_rank([c.amplitude_pct for c in pool])
    mom = pct_rank([abs(c.change_pct) for c in pool])
    for i, c in enumerate(pool):
        c.score = round(100 * (w["liquidity"] * liq[i] + w["volatility"] * vol[i] + w["momentum"] * mom[i]), 1)
    pool.sort(key=lambda c: c.score, reverse=True)
    return [asdict(c) for c in pool[:limit]]
