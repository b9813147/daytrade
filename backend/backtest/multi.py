"""多檔股票的回測資料準備：監控清單、系統選股（移植 stocksell 的 backtest/screened.py）。

- 監控清單：每天都回測同一批股票。
- 系統選股：回測期間的每個交易日 D，只用「D 的前一個交易日（含）以前」的資料跑選股（不偷看未來），
  當天只交易選出來的股票。每天的風控（持倉數、單日虧損）各自獨立，跟實盤一樣。

1 分 K 依「股票／月份」快取在 data/bars/cache/，抓過的月份不會再用到 Shioaji 流量（當月每天最多重抓一次）。
"""
from __future__ import annotations

import logging
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from app.core.models import Bar
from app.market import screener as ss

from .engine import load_bars
from .service import BacktestError, fetch_kbars

log = logging.getLogger(__name__)

MAX_DAYS = 130                     # 一次最多回測幾個日曆天（避免一次用掉太多流量）
PRIOR_DAYS = 14                    # 監控清單回測往前多看幾個日曆天找前一日收盤（涵蓋春節以外的連假）
MARKET_DATA_READY = time(13, 35)   # 這個時間之後抓的 1 分 K 才有當天完整資料
Progress = Callable[[str], None]


class BarCache:
    def __init__(self, root: Path, get_broker: Callable):
        self.root = Path(root)
        self._get_broker = get_broker
        self._broker = None
        self.fetched = 0           # 這次實際向券商下載了幾個「股票／月份」

    def _broker_now(self):
        if self._broker is None:
            self._broker = self._get_broker()
        return self._broker

    @staticmethod
    def _fresh(path: Path, current: bool, today: date, need_today: bool, now: datetime) -> bool:
        """快取還能不能用。過去的月份抓過就不會再變；當月要看檔案是什麼時候抓的：
        - 今天收盤後才抓的：今天的資料已經在裡面。
        - 今天收盤前抓的：裡面只有到昨天，只需要到昨天的話可以用，要今天的就得重抓
          （以前只看「今天抓過」，凌晨抓的檔案會讓當天盤後的回測少掉當天的 K 棒）。
        - 盤中 10 分鐘內抓過的不重抓，避免一直用掉流量。"""
        if not path.exists():
            return False
        if not current:
            return True
        mtime = datetime.fromtimestamp(path.stat().st_mtime)
        if mtime.date() != today:
            return False
        if mtime.time() >= MARKET_DATA_READY or not need_today:
            return True
        return now - mtime < timedelta(minutes=10)

    def _month(self, code: str, year: int, month: int, today: date, need_today: bool = True,
               now: Optional[datetime] = None) -> Dict[date, List[Bar]]:
        path = self.root / code / f"{year:04d}-{month:02d}.csv"
        current = (year, month) == (today.year, today.month)
        fresh = self._fresh(path, current, today, need_today, now or datetime.now())
        if not fresh:
            first = date(year, month, 1)
            last = (date(year + (month == 12), month % 12 + 1, 1) - timedelta(days=1))
            n = fetch_kbars(self._broker_now(), code, first, min(last, today), path)
            self.fetched += 1
            if n == 0:                       # 沒資料（停牌、流量用完…）：不留快取，下次再試
                path.unlink(missing_ok=True)
                return {}
        return load_bars(path) if path.exists() else {}

    def get(self, code: str, start: date, end: date, today: Optional[date] = None) -> Dict[date, List[Bar]]:
        today = today or date.today()
        out: Dict[date, List[Bar]] = {}
        y, m = start.year, start.month
        while (y, m) <= (end.year, end.month):
            for d, bars in self._month(code, y, m, today, need_today=end >= today).items():
                if start <= d <= end:
                    out[d] = bars
            y, m = (y + 1, 1) if m == 12 else (y, m + 1)
        return out


def _history_days_needed(start: date, end: date, scfg) -> int:
    weekdays = sum(1 for i in range((end - start).days + 1) if (start + timedelta(days=i)).weekday() < 5)
    return weekdays + max(ss.HISTORY_DAYS, 20 + scfg.recent_days, scfg.recent_days + scfg.prior_high_days,
                          20 + scfg.top_recent_days, scfg.top_run_up_days + 1, scfg.amplitude_days + 1) + 2


def screened_picks(scfg, kinds: List[str], start: date, end: date, eligible: Optional[set],
                   closing_stats=None, volume_filters: bool = False, progress: Progress = lambda _: None,
                   now: Optional[datetime] = None):
    """回傳 ({交易日: {類型: [代號]}}, {(代號, 日期): 收盤})。每天的選股只用前一個交易日（含）以前的資料。"""
    now = now or datetime.now()
    progress("下載選股用的證交所資料（第一次比較久）…")
    history, names = ss.load_history(now=now, days=_history_days_needed(start, end, scfg),
                                     as_of=min(end, now.date()))
    days = sorted({b.day for bars in history.values() for b in bars})
    close_of = {(s, b.day): b.close for s, bars in history.items() for b in bars}
    picks: Dict[date, Dict[str, List[str]]] = {}
    targets = [d for d in days if start <= d <= end]
    for n, d in enumerate(targets, 1):
        prior = [x for x in days if x < d]
        if not prior:
            continue
        prev = prior[-1]
        progress(f"選股 {d}（{n}/{len(targets)}）")
        sliced = {s: [b for b in bars if b.day <= prev] for s, bars in history.items()}
        sliced = {s: b for s, b in sliced.items() if b and b[-1].day == prev}
        picks[d] = {k: [r.symbol for r in ss.rank(sliced, names, eligible, scfg, k, closing_stats=closing_stats,
                                                   volume_filters=volume_filters)] for k in kinds}
    # 回測期間最後一天如果是今天以後（資料還沒出來），選股表裡就不會有它
    return picks, close_of, names


def prepare(source: str, start: date, end: date, cache: BarCache, codes: Optional[List[str]] = None,
            picks: Optional[Dict[date, Dict[str, List[str]]]] = None,
            close_of: Optional[Dict[Tuple[str, date], float]] = None, progress: Progress = lambda _: None):
    """抓好每檔需要的 1 分 K，組成 BacktestEngine 要的 {日期: [Bar]} 與每日前收。回傳 (bars, prev_closes, notes)。"""
    if (end - start).days > MAX_DAYS:
        raise BacktestError(f"一次最多回測 {MAX_DAYS} 天，請縮短期間")
    if source == "watchlist":
        if not codes:
            raise BacktestError("監控清單是空的")
        # 往前多抓幾天：第一天也要有前一個交易日的收盤，才算得出漲跌停（只抓一天時尤其重要）
        need = {c: (start - timedelta(days=PRIOR_DAYS), end) for c in codes}
    else:
        need: Dict[str, Tuple[date, date]] = {}
        for d, per in (picks or {}).items():
            for s in {s for lst in per.values() for s in lst}:
                a, b = need.get(s, (d, d))
                need[s] = (min(a, d), max(b, d))
    notes, per_code = [], {}
    failed = []
    for n, (code, (a, b)) in enumerate(sorted(need.items()), 1):
        progress(f"準備 1 分 K：{code}（{n}/{len(need)}）")
        try:
            per_code[code] = cache.get(code, a, b)
        except Exception as exc:  # noqa: BLE001 -- 一檔抓不到不影響其他檔
            log.warning("抓不到 %s 的 1 分 K：%s", code, exc)
            failed.append(code)
    if failed and not per_code:
        raise BacktestError("1 分 K 全部抓不到（請確認 Shioaji 連線與流量）：" + "、".join(failed[:10]))
    if failed:
        notes.append(f"{len(failed)} 檔抓不到 1 分 K、未回測：" + "、".join(failed[:10]) + ("…" if len(failed) > 10 else ""))

    bars: Dict[date, List[Bar]] = {}
    prev_closes: Dict[date, Dict[str, float]] = {}
    if source == "watchlist":
        all_days = sorted({d for m in per_code.values() for d in m if d >= start})
        for d in all_days:
            bars[d] = [x for c in per_code for x in per_code[c].get(d, [])]
            prev_closes[d] = {c: m[max(p)][-1].close for c, m in per_code.items() if (p := [x for x in m if x < d])}
    else:
        missing = 0
        for d in sorted(picks or {}):
            syms = list(dict.fromkeys(s for lst in picks[d].values() for s in lst))
            day_bars = []
            for s in syms:
                got = per_code.get(s, {}).get(d)
                if got:
                    day_bars.extend(got)
                elif s in per_code:
                    missing += 1
            if day_bars:
                bars[d] = day_bars
                prior = [x for (c, x) in (close_of or {}) if c in syms and x < d]
                prev_day = max(prior) if prior else None
                prev_closes[d] = {s: close_of[(s, prev_day)] for s in syms if (s, prev_day) in (close_of or {})}
        if missing:
            notes.append(f"{missing} 檔次在券商的 1 分 K 裡找不到當天資料，未回測")
    for d in bars:
        bars[d].sort(key=lambda b: (b.start, b.code))
    return dict(sorted(bars.items())), prev_closes, notes
