"""每日做空候選選股（盤後資料，TWSE 上市股）。移植自 stocksell 的 data/short_screener.py，條件與門檻相同。

本專案的差異：HTTP 用 httpx、快取放在 data/screener/、當沖資格與收盤量查詢改用本專案的元件。

五項做空觀察條件，每項符合得 1 分：
  1. 外資連續賣超：最近 foreign_sell_days 個交易日外資（外陸資＋外資自營商）每天都賣超
  2. 反彈無法突破前高：最近 recent_days 天最高點 < 再往前 prior_high_days 天的最高點
  3. 下跌放量、反彈量縮：最近 volume_days 天，下跌日平均量 ≥ 上漲日平均量 × down_up_volume_ratio
  4. 跌破 5 日、10 日均線：最新收盤同時低於 MA5 與 MA10
  5. 尖點爆量、長上影線：最近 recent_days 天內有一天量 ≥ 20 日均量 × spike_volume_mult，
     且上影線佔當日振幅 ≥ upper_shadow_ratio

摸頭型（kind="top"）另一組五項：漲多、乖離大（高於MA10）、近幾日爆量長上影線、
從近期高點回落、最近一日收黑；同分時漲幅大者優先。

收黑上漲型（kind="black"）：資料日收黑 K 但仍高於昨收、上影線與量比在設定範圍內、成交量達門檻，
全部符合才列出，依成交量排序。不套用下面的候選池條件（成交值、振幅、量能），只看當沖資格。

候選池（兩型共用）：資料日成交量 ≥ min_volume_lots 張、13:30 收盤集合競價量
> 當天總量 × min_closing_volume_ratio（尾盤爆量，用 Shioaji 1分K 檢查），以及今日具當沖資格的上市普通股，近 5 日平均成交值 ≥ min_trade_value_twd，
近 amplitude_days 日平均振幅 ≥ min_avg_amplitude_pct。
排序：符合條件數多者優先，同分再比外資賣超占成交量比例、成交值。只列出至少
符合 min_conditions 項的股票，最多 target_count 檔。

資料來源（免登入、一個日期一個請求，抓過的歷史日期永久快取）：
  - 每日收盤行情 MI_INDEX（全部上市股 OHLCV）
  - 三大法人買賣超日報 T86
"""
from __future__ import annotations

import dataclasses
import json
import logging
import re
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, time as dtime
from pathlib import Path

import httpx

from ..config import ScreenerConfig as ShortScreenerConfig

logger = logging.getLogger(__name__)

_MI_INDEX_URL = "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX"
_T86_URL = "https://www.twse.com.tw/rwd/zh/fund/T86"
_CACHE_DIR = Path("data") / "screener"          # set_cache_dir() 會換成 settings.data_path / "screener"


def set_cache_dir(path: Path) -> None:
    global _CACHE_DIR
    _CACHE_DIR = Path(path)
# TWSE blocks clients that send more than a few requests every 5 seconds.
_REQUEST_INTERVAL_SEC = 2.5
_HEADERS = {"User-Agent": "Mozilla/5.0"}
# Today's data isn't complete until after the close (T86 lands ~15:00-16:30);
# before this, screening uses the previous trading day as the latest.
_DATA_READY = dtime(16, 30)
# The 20-day average volume behind the spike check needs this much history.
HISTORY_DAYS = 25

CONDITION_LABELS = {
    "foreign_selling": "外資連續賣超",
    "lower_high": "反彈無法突破前高",
    "volume_pattern": "下跌放量、反彈量縮",
    "below_ma": "跌破5日、10日均線",
    "spike_shadow": "尖點爆量、長上影線",
}


@dataclass(frozen=True)
class DayBar:
    day: date
    open: float
    high: float
    low: float
    close: float
    volume: float        # 股
    trade_value: float   # 元
    foreign_net: float | None = None  # 股；None = 當天沒有法人資料
    trust_net: float | None = None    # 投信買賣超（股）；None = 當天沒有法人資料
    reference: float | None = None    # 當天的參考價（平常 = 昨收）；None = 除權息日等，證交所沒有給漲跌


@dataclass
class ScreenResult:
    symbol: str
    name: str
    score: int
    conditions: dict[str, bool]
    details: dict[str, str]
    close: float
    avg_trade_value: float
    foreign_net_ratio: float = 0.0  # 最近 foreign_sell_days 天外資賣超股數 / 成交股數
    as_of: date | None = None
    avg_amplitude: float = 0.0      # 近 amplitude_days 天平均振幅
    run_up: float = 0.0             # 近 top_run_up_days 天漲幅
    day_volume_lots: float = 0.0    # 資料日成交量（張）
    closing_volume_ratio: float | None = None  # 13:30 收盤成交量 / 全天成交量
    closing_move: float | None = None          # (13:30 收盤價 - 13:25 價) / 13:25 價
    trust_net_lots: float | None = None        # 資料日投信買賣超（張）

    def to_jsonable(self) -> dict:
        return {
            "symbol": self.symbol, "name": self.name, "score": self.score,
            "conditions": self.conditions, "details": self.details, "close": self.close,
            "avg_trade_value": self.avg_trade_value, "foreign_net_ratio": self.foreign_net_ratio,
            "as_of": self.as_of.isoformat() if self.as_of else None,
            "avg_amplitude": self.avg_amplitude,
            "run_up": self.run_up,
            "day_volume_lots": self.day_volume_lots,
            "closing_volume_ratio": self.closing_volume_ratio,
            "closing_move": self.closing_move,
            "trust_net_lots": self.trust_net_lots,
        }


# ---------------------------------------------------------------- conditions

def _num(text) -> float | None:
    try:
        return float(str(text).replace(",", "").strip())
    except ValueError:
        return None


def check_foreign_selling(bars: list[DayBar], cfg: ShortScreenerConfig) -> tuple[bool, str]:
    recent = bars[-cfg.foreign_sell_days:]
    if len(recent) < cfg.foreign_sell_days or any(b.foreign_net is None for b in recent):
        return False, "法人資料不足"
    streak = 0
    for b in reversed(bars):
        if b.foreign_net is None or b.foreign_net >= 0:
            break
        streak += 1
    total_lots = sum(b.foreign_net for b in recent) / 1000
    return streak >= cfg.foreign_sell_days, f"連續賣超{streak}天，近{cfg.foreign_sell_days}天合計{total_lots:+,.0f}張"


def check_lower_high(bars: list[DayBar], cfg: ShortScreenerConfig) -> tuple[bool, str]:
    need = cfg.recent_days + cfg.prior_high_days
    if len(bars) < need:
        return False, "資料不足"
    recent_high = max(b.high for b in bars[-cfg.recent_days:])
    prior_high = max(b.high for b in bars[-need:-cfg.recent_days])
    return recent_high < prior_high, f"近{cfg.recent_days}日高{recent_high:g} vs 前高{prior_high:g}"


def check_volume_pattern(bars: list[DayBar], cfg: ShortScreenerConfig) -> tuple[bool, str]:
    window = bars[-(cfg.volume_days + 1):]
    if len(window) < cfg.volume_days + 1:
        return False, "資料不足"
    down = [b.volume for prev, b in zip(window, window[1:]) if b.close < prev.close]
    up = [b.volume for prev, b in zip(window, window[1:]) if b.close > prev.close]
    if not down or not up:
        return False, f"近{cfg.volume_days}日{'沒有下跌日' if not down else '沒有上漲日'}"
    down_avg, up_avg = sum(down) / len(down), sum(up) / len(up)
    ratio = down_avg / up_avg if up_avg > 0 else float("inf")
    return ratio >= cfg.down_up_volume_ratio, f"跌日均量/漲日均量 {ratio:.2f}倍"


def _ma(bars: list[DayBar], n: int) -> float | None:
    return sum(b.close for b in bars[-n:]) / n if len(bars) >= n else None


def check_below_ma(bars: list[DayBar], cfg: ShortScreenerConfig) -> tuple[bool, str]:
    ma5, ma10 = _ma(bars, 5), _ma(bars, 10)
    if ma5 is None or ma10 is None:
        return False, "資料不足"
    close = bars[-1].close
    return close < ma5 and close < ma10, f"收{close:g} / MA5 {ma5:.2f} / MA10 {ma10:.2f}"


def check_spike_shadow(bars: list[DayBar], cfg: ShortScreenerConfig, window: int | None = None) -> tuple[bool, str]:
    window = window or cfg.recent_days
    if len(bars) < 20 + window:
        return False, "資料不足"
    best = None
    for i in range(len(bars) - window, len(bars)):
        b = bars[i]
        base = bars[i - 20:i]
        avg_vol = sum(x.volume for x in base) / len(base)
        rng = b.high - b.low
        if avg_vol <= 0 or rng <= 0:
            continue
        vol_mult = b.volume / avg_vol
        shadow = (b.high - max(b.open, b.close)) / rng
        if vol_mult >= cfg.spike_volume_mult and shadow >= cfg.upper_shadow_ratio:
            best = (b.day, vol_mult, shadow)
    if best is None:
        return False, f"近{window}日沒有爆量長上影"
    day, vol_mult, shadow = best
    return True, f"{day:%m/%d} 量{vol_mult:.1f}倍20日均量、上影線占振幅{shadow:.0%}"


# ---- 摸頭型 (top): ran up hard, stretched above its averages, topping signs

def check_run_up(bars: list[DayBar], cfg: ShortScreenerConfig) -> tuple[bool, str]:
    n = cfg.top_run_up_days
    if len(bars) <= n or bars[-1 - n].close <= 0:
        return False, "資料不足"
    gain = bars[-1].close / bars[-1 - n].close - 1
    return gain >= cfg.top_run_up_pct, f"近{n}日漲{gain:+.1%}"


def check_ma_deviation(bars: list[DayBar], cfg: ShortScreenerConfig) -> tuple[bool, str]:
    ma10 = _ma(bars, 10)
    if not ma10:
        return False, "資料不足"
    dev = bars[-1].close / ma10 - 1
    return dev >= cfg.top_ma_deviation_pct, f"收{bars[-1].close:g} 高於MA10 {ma10:.2f} {dev:+.1%}"


def check_top_spike_shadow(bars: list[DayBar], cfg: ShortScreenerConfig) -> tuple[bool, str]:
    return check_spike_shadow(bars, cfg, window=cfg.top_recent_days)


def check_pullback(bars: list[DayBar], cfg: ShortScreenerConfig) -> tuple[bool, str]:
    recent = bars[-cfg.recent_days:]
    high = max(b.high for b in recent)
    pull = 1 - bars[-1].close / high if high > 0 else 0.0
    return pull >= cfg.top_pullback_pct, f"收{bars[-1].close:g} 距近{cfg.recent_days}日高{high:g} 回落{pull:.1%}"


def check_black_candle(bars: list[DayBar], cfg: ShortScreenerConfig) -> tuple[bool, str]:
    b = bars[-1]
    return b.close < b.open, f"開{b.open:g} 收{b.close:g}"


_CHECKS = {
    "foreign_selling": check_foreign_selling,
    "lower_high": check_lower_high,
    "volume_pattern": check_volume_pattern,
    "below_ma": check_below_ma,
    "spike_shadow": check_spike_shadow,
}

TOP_CONDITION_LABELS = {
    "run_up": "漲多",
    "ma_deviation": "乖離大（高於MA10）",
    "spike_shadow": "爆量長上影線",
    "pullback": "從高點回落",
    "black_candle": "最近一日收黑",
}
_TOP_CHECKS = {
    "run_up": check_run_up,
    "ma_deviation": check_ma_deviation,
    "spike_shadow": check_top_spike_shadow,
    "pullback": check_pullback,
    "black_candle": check_black_candle,
}

# 尾盤爆量型（kind="close"）：只看量能 -- 當天成交量達門檻、13:30 收盤量占比
# 超過門檻，依收盤量占比排序。不看弱勢型/摸頭型的五項條件。
CLOSE_CONDITION_LABELS = {
    "volume": "當天量達門檻",
    "closing_spike": "尾盤爆量",
    "closing_gain": "收盤一盤拉抬",
    "trust_buy": "投信買超",
}

# 收黑上漲型（kind="black"）：五項全部符合才算
BLACK_CONDITION_LABELS = {
    "black_candle": "收黑 K",
    "above_prev": "收盤高於昨收",
    "shadow_range": "上影線在範圍內",
    "volume_ratio": "量比在範圍內",
    "volume": "當天量達門檻",
}


def check_above_prev(bars: list[DayBar], cfg: ShortScreenerConfig) -> tuple[bool, str]:
    if len(bars) < 2:
        return False, "資料不足"
    b = bars[-1]
    ref = b.reference or bars[-2].close          # 除權息後用參考價才比得準；沒有就用前一天收盤
    return b.close > ref, f"收{b.close:g} vs 昨收{ref:g}"


def check_shadow_range(bars: list[DayBar], cfg: ShortScreenerConfig) -> tuple[bool, str]:
    b = bars[-1]
    shadow = round((b.high - b.close) / b.close, 6)      # 去掉浮點誤差，剛好 1%／2% 要算符合
    return (cfg.black_shadow_min_pct <= shadow <= cfg.black_shadow_max_pct,
            f"高{b.high:g} 收{b.close:g}，{shadow:.2%}（{cfg.black_shadow_min_pct:.1%}～{cfg.black_shadow_max_pct:.1%}）")


def check_volume_ratio(bars: list[DayBar], cfg: ShortScreenerConfig) -> tuple[bool, str]:
    if len(bars) < 2 or bars[-2].volume <= 0:
        return False, "資料不足"
    ratio = bars[-1].volume / bars[-2].volume
    return (cfg.black_volume_ratio_min <= ratio <= cfg.black_volume_ratio_max,
            f"前一天的 {ratio:.2f} 倍（{cfg.black_volume_ratio_min:g}～{cfg.black_volume_ratio_max:g}）")


def check_black_volume(bars: list[DayBar], cfg: ShortScreenerConfig) -> tuple[bool, str]:
    lots = bars[-1].volume / 1000
    return lots > cfg.black_min_volume_lots, f"當天 {lots:,.0f} 張（門檻 > {cfg.black_min_volume_lots:,} 張）"


_BLACK_CHECKS = {
    "black_candle": check_black_candle,
    "above_prev": check_above_prev,
    "shadow_range": check_shadow_range,
    "volume_ratio": check_volume_ratio,
    "volume": check_black_volume,
}

KINDS = {"weak": "弱勢型", "top": "摸頭型", "close": "尾盤爆量型", "black": "收黑上漲型"}
VOLUME_FILTER_KINDS = ("weak", "top")            # 「加上量能條件」只對這兩型有作用


def condition_labels(kind: str) -> dict[str, str]:
    return {"top": TOP_CONDITION_LABELS, "close": CLOSE_CONDITION_LABELS,
            "black": BLACK_CONDITION_LABELS}.get(kind, CONDITION_LABELS)


def min_conditions(cfg: ShortScreenerConfig, kind: str) -> int:
    close_required = len(CLOSE_CONDITION_LABELS) - (0 if cfg.close_require_trust_buy else 1)
    return {"top": cfg.top_min_conditions, "close": close_required,
            "black": len(BLACK_CONDITION_LABELS)}.get(kind, cfg.min_conditions)


def _check_trust_buy(bars: list[DayBar], cfg: ShortScreenerConfig) -> tuple[bool, str]:
    net = bars[-1].trust_net
    if net is None:
        return False, "沒有當天投信資料"
    return net > 0, f"投信 {net / 1000:+,.0f} 張"


def _check_day_volume(bars: list[DayBar], cfg: ShortScreenerConfig) -> tuple[bool, str]:
    lots = bars[-1].volume / 1000
    return lots >= cfg.min_volume_lots, f"當天 {lots:,.0f} 張（門檻 {cfg.min_volume_lots:,} 張）"


def avg_amplitude(bars: list[DayBar], days: int) -> float:
    """Mean daily range (high - low) over the previous close, last `days` days."""
    pairs = list(zip(bars, bars[1:]))[-days:]
    ranges = [(b.high - b.low) / prev.close for prev, b in pairs if prev.close > 0]
    return sum(ranges) / len(ranges) if ranges else 0.0


def evaluate(
    symbol: str, name: str, bars: list[DayBar], cfg: ShortScreenerConfig, kind: str = "weak"
) -> ScreenResult:
    conditions, details = {}, {}
    checks = {"top": _TOP_CHECKS, "black": _BLACK_CHECKS, "close": {"volume": _check_day_volume, "trust_buy": _check_trust_buy}}.get(kind, _CHECKS)
    for key, check in checks.items():
        conditions[key], details[key] = check(bars, cfg)
    recent = bars[-cfg.foreign_sell_days:]
    vol = sum(b.volume for b in recent)
    sold = -sum(b.foreign_net or 0 for b in recent)
    return ScreenResult(
        symbol=symbol, name=name, score=sum(conditions.values()),
        conditions=conditions, details=details, close=bars[-1].close,
        avg_trade_value=sum(b.trade_value for b in bars[-5:]) / min(5, len(bars)),
        foreign_net_ratio=sold / vol if vol > 0 else 0.0,
        as_of=bars[-1].day,
        avg_amplitude=avg_amplitude(bars, cfg.amplitude_days),
        day_volume_lots=bars[-1].volume / 1000,
        trust_net_lots=bars[-1].trust_net / 1000 if bars[-1].trust_net is not None else None,
        run_up=(bars[-1].close / bars[-1 - n].close - 1)
        if len(bars) > (n := cfg.top_run_up_days) and bars[-1 - n].close > 0 else 0.0,
    )


def rank(
    history: dict[str, list[DayBar]],
    names: dict[str, str],
    eligible: set[str] | None,
    cfg: ShortScreenerConfig,
    kind: str = "weak",
    closing_stats=None,
    volume_filters: bool = False,
) -> list[ScreenResult]:
    """Rank already-loaded history.

    弱勢型/摸頭型 use their original rules; `volume_filters=True` stacks the
    量能條件 on top (day volume >= min_volume_lots, closing share >
    min_closing_volume_ratio). 尾盤爆量型 ("close") uses only those two.
    `closing_stats(symbol, day)` -> ClosingStats for that day's 13:30
    closing auction (None = unknown); it's the only I/O, called only for
    candidates that passed everything else."""
    if kind == "black":
        return _rank_black(history, names, eligible, cfg)
    use_volume = volume_filters or kind == "close"
    results = []
    for symbol, bars in history.items():
        if eligible is not None and symbol not in eligible:
            continue
        if len(bars) < 10:
            continue
        result = evaluate(symbol, names.get(symbol, ""), bars, cfg, kind)
        if use_volume and cfg.min_volume_lots > 0 and result.day_volume_lots < cfg.min_volume_lots:
            continue
        if kind == "close" and cfg.close_require_trust_buy and not result.conditions["trust_buy"]:
            continue  # cheap check first: no kbar lookup for these
        if kind != "close":
            if result.avg_trade_value < cfg.min_trade_value_twd:
                continue
            if result.avg_amplitude < cfg.min_avg_amplitude_pct:
                continue
            if result.score < min_conditions(cfg, kind):
                continue
            if (kind == "top" and cfg.top_require_extended
                    and not (result.conditions["run_up"] or result.conditions["ma_deviation"])):
                continue
        results.append(result)

    if kind == "close":
        return _rank_by_closing_spike(results, cfg, closing_stats)
    if kind == "top":  # ties: the bigger the run-up, the more there is to give back
        results.sort(key=lambda r: (r.score, r.run_up, r.avg_trade_value), reverse=True)
    else:
        results.sort(key=lambda r: (r.score, r.foreign_net_ratio, r.avg_trade_value), reverse=True)
    if not use_volume or cfg.min_closing_volume_ratio <= 0 or closing_stats is None:
        return results[: cfg.target_count]

    picked = []
    for r in results:
        stats = closing_stats(r.symbol, r.as_of)
        if stats is None or stats.ratio is None:
            logger.info("略過 %s：查不到 %s 的收盤成交量", r.symbol, r.as_of)
            continue
        ratio = r.closing_volume_ratio = stats.ratio
        r.closing_move = stats.move
        if ratio > cfg.min_closing_volume_ratio:  # 「大於」1/20
            picked.append(r)
            if len(picked) >= cfg.target_count:
                break
    return picked


def _rank_black(history: dict[str, list[DayBar]], names: dict[str, str], eligible: set[str] | None,
                cfg: ShortScreenerConfig) -> list[ScreenResult]:
    """收黑上漲型：五項全部符合，依成交量排序。量比要跟「前一個交易日」比，前一天沒交易的不算。"""
    days = sorted({b.day for bars in history.values() for b in bars[-2:]})
    prev_day = days[-2] if len(days) >= 2 else None
    results = []
    for symbol, bars in history.items():
        if (eligible is not None and symbol not in eligible) or len(bars) < 2 or bars[-2].day != prev_day:
            continue
        r = evaluate(symbol, names.get(symbol, ""), bars, cfg, "black")
        if r.score >= min_conditions(cfg, "black"):
            results.append(r)
    results.sort(key=lambda r: r.day_volume_lots, reverse=True)
    return results[: cfg.black_target_count] if cfg.black_target_count > 0 else results


def _rank_by_closing_spike(candidates: list[ScreenResult], cfg: ShortScreenerConfig, closing_stats) -> list[ScreenResult]:
    """尾盤爆量型: every volume-qualified candidate needs its closing-auction
    numbers, since the closing share is what ranks them."""
    if closing_stats is None:
        logger.warning("尾盤爆量型需要 1分K 收盤資料，沒有提供查詢方式")
        return []
    candidates.sort(key=lambda r: r.day_volume_lots, reverse=True)
    picked = []
    for r in candidates:
        stats = closing_stats(r.symbol, r.as_of)
        if stats is None or stats.ratio is None:
            continue
        r.closing_volume_ratio, r.closing_move = stats.ratio, stats.move
        r.conditions["closing_spike"] = stats.ratio > cfg.min_closing_volume_ratio
        r.details["closing_spike"] = f"13:30 收盤量占全天 {stats.ratio:.1%}（門檻 > {cfg.min_closing_volume_ratio:.0%}）"
        if stats.move is None:
            r.conditions["closing_gain"] = False
            r.details["closing_gain"] = "13:30 收盤沒有成交，或 13:25 前沒有成交價"
        else:
            # Round off float noise: 101 / 100 - 1 is 0.010000000000000009,
            # which would wrongly pass "> 1%" for an exact one-percent move.
            r.conditions["closing_gain"] = round(stats.move, 6) > cfg.closing_auction_min_gain_pct
            r.details["closing_gain"] = (f"13:25 {stats.price_before:g} → 13:30 {stats.price_close:g}，"
                                         f"{stats.move:+.2%}（門檻 > {cfg.closing_auction_min_gain_pct:+.0%}）")
        r.score = sum(r.conditions.values())
        if r.conditions["closing_spike"] and (cfg.closing_auction_min_gain_pct <= 0 or r.conditions["closing_gain"]):
            picked.append(r)
    picked.sort(key=lambda r: r.closing_volume_ratio, reverse=True)
    return picked[: cfg.target_count]


@dataclass(frozen=True)
class ClosingStats:
    """One day's 13:30 closing auction, from 1-min kbars."""
    close_volume: float              # 張
    day_volume: float                # 張
    price_before: float | None       # 最後一筆 13:25（含）以前的成交價
    price_close: float | None        # 13:30 收盤集合競價成交價（沒成交為 None）

    @property
    def ratio(self) -> float | None:
        return self.close_volume / self.day_volume if self.day_volume > 0 else None

    @property
    def move(self) -> float | None:
        if self.price_before is None or self.price_close is None or self.price_before <= 0:
            return None
        return self.price_close / self.price_before - 1


def closing_stats_from_kbars(kb: dict, day: date) -> ClosingStats | None:
    """一天的 Shioaji 1 分 K（dict：ts/Close/Volume）算出 13:30 收盤集合競價。
    Shioaji 的 ts 是把台北時間當 UTC 的奈秒數，且以 K 棒「結束」時間標記：13:30 那根就是收盤競價，
    13:25（含）以前最後一根有量的是最後的連續競價價格。"""
    rows = []
    for i, ts in enumerate(kb.get("ts") or []):
        t = datetime(1970, 1, 1) + timedelta(microseconds=int(ts) // 1000)
        if t.date() == day:
            rows.append((t.hour * 60 + t.minute, float(kb["Close"][i]), float(kb["Volume"][i])))
    if not rows:
        return None
    at_close = [r for r in rows if r[0] == 13 * 60 + 30]
    before = [r for r in rows if r[0] <= 13 * 60 + 25 and r[2] > 0]
    close_volume = sum(r[2] for r in at_close)
    return ClosingStats(
        close_volume=close_volume, day_volume=sum(r[2] for r in rows),
        price_before=before[-1][1] if before else None,
        price_close=at_close[-1][1] if close_volume > 0 else None,
    )


class ClosingVolumeLookup:
    """rank() 用的 closing_stats：每檔候選抓一天 1 分 K（經過券商限速），依日期快取。
    get_broker() 回傳已登入的 ShioajiBroker（第一次需要時才呼叫）。"""

    def __init__(self, get_broker):
        self._get_broker = get_broker
        self._broker = None

    def _cache_path(self, day: date) -> Path:
        return _CACHE_DIR / "closing" / f"{day.isoformat()}.json"

    def __call__(self, symbol: str, day: date) -> ClosingStats | None:
        path = self._cache_path(day)
        cached = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        if not isinstance(cached.get(symbol), dict):
            if self._broker is None:
                self._broker = self._get_broker()
            b = self._broker
            limiter = getattr(b, "_query_rl", None)
            if limiter is not None:
                limiter.acquire()
            kb = b.api.kbars(b._resolve(symbol), start=str(day), end=str(day))
            stats = closing_stats_from_kbars(kb if isinstance(kb, dict) else dict(kb), day)
            if stats is None:
                return None          # 沒有資料：不快取，下次再試
            cached[symbol] = dataclasses.asdict(stats)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(cached), encoding="utf-8")
        return ClosingStats(**cached[symbol])


# ---------------------------------------------------------------- data

def _is_plain_stock_code(code: str) -> bool:
    return len(code) == 4 and code.isdigit() and not code.startswith("00")


def _fetch_day(url: str, params: dict, kind: str, day: date, today: date) -> dict | None:
    """One TWSE daily document, cached forever once the day is final. None =
    no data that day (holiday, or not published yet)."""
    path = _CACHE_DIR / kind / f"{day.isoformat()}.json"
    if path.exists():
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if data.get("stat") == "OK" else None
    time.sleep(_REQUEST_INTERVAL_SEC)
    for attempt in range(3):                     # 證交所偶爾很慢或限流：等一下再試
        try:
            resp = httpx.get(url, params=params, headers=_HEADERS, timeout=30)
            resp.raise_for_status()
            data = resp.json()
            break
        except (httpx.HTTPError, ValueError):
            if attempt == 2:
                raise
            time.sleep(5 * (attempt + 1))
    # Cache a "no data" answer only for past days (a holiday stays a holiday);
    # today's may simply not be published yet.
    if data.get("stat") == "OK" or day < today:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return data if data.get("stat") == "OK" else None


def _parse_quotes(data: dict) -> dict[str, tuple[str, DayBar]]:
    table = next((t for t in data.get("tables", []) if "每日收盤行情" in (t.get("title") or "")), None)
    if table is None:
        return {}
    idx = {f: i for i, f in enumerate(table["fields"])}
    out = {}
    for row in table.get("data", []):
        code = row[idx["證券代號"]].strip()
        if not _is_plain_stock_code(code):
            continue
        o, h, l, c = (_num(row[idx[k]]) for k in ("開盤價", "最高價", "最低價", "收盤價"))
        vol, value = _num(row[idx["成交股數"]]), _num(row[idx["成交金額"]])
        if None in (o, h, l, c, vol, value) or c <= 0:
            continue  # no trade that day ("--")
        out[code] = (row[idx["證券名稱"]].strip(),
                     DayBar(date.min, o, h, l, c, vol, value, reference=_reference(row, idx, c)))
    return out


def _reference(row: list, idx: dict, close: float) -> float | None:
    """由「漲跌(+/-)」與「漲跌價差」反推參考價。除權息等日子標記為 X，不比價，回傳 None。"""
    if "漲跌(+/-)" not in idx or "漲跌價差" not in idx:
        return None
    sign, diff = re.sub(r"<[^>]*>", "", str(row[idx["漲跌(+/-)"]])).strip(), _num(row[idx["漲跌價差"]])
    if diff is None or sign not in ("+", "-", ""):
        return None
    return round(close - (diff if sign == "+" else -diff if sign == "-" else 0.0), 2)


def _parse_foreign(data: dict) -> dict[str, float]:
    fields = data.get("fields", [])
    try:
        i_code = fields.index("證券代號")
        i_foreign = fields.index("外陸資買賣超股數(不含外資自營商)")
        i_dealer = fields.index("外資自營商買賣超股數")
    except ValueError:
        return {}
    out = {}
    for row in data.get("data", []):
        a, b = _num(row[i_foreign]), _num(row[i_dealer])
        if a is not None:
            out[row[i_code].strip()] = a + (b or 0.0)
    return out


def _parse_trust(data: dict) -> dict[str, float]:
    """投信買賣超股數 per stock from a T86 document."""
    fields = data.get("fields", [])
    try:
        i_code, i_trust = fields.index("證券代號"), fields.index("投信買賣超股數")
    except ValueError:
        return {}
    out = {}
    for row in data.get("data", []):
        v = _num(row[i_trust])
        if v is not None:
            out[row[i_code].strip()] = v
    return out


def load_history(
    today: date | None = None,
    now: datetime | None = None,
    days: int = HISTORY_DAYS,
    as_of: date | None = None,
):
    """Walks back from `as_of` (default: the latest finished trading day),
    collecting `days` trading days of quotes + foreign flows -- nothing after
    `as_of` is ever read, so a past date sees exactly what was known then.
    If `as_of` is a holiday, the trading day before it is used. Returns
    (history, names)."""
    now = now or datetime.now()
    today = today or now.date()
    latest_ready = today if now.time() >= _DATA_READY else today - timedelta(days=1)
    if as_of is not None and as_of > today:
        raise ValueError(f"{as_of} 還沒到，沒有資料")
    day = min(as_of, latest_ready) if as_of is not None else latest_ready
    per_day: list[tuple[date, dict, dict]] = []
    scanned = 0
    while len(per_day) < days and scanned < days * 2 + 20:
        scanned += 1
        if day.weekday() < 5:
            stamp = day.strftime("%Y%m%d")
            quotes = _fetch_day(_MI_INDEX_URL, {"date": stamp, "type": "ALLBUT0999", "response": "json"},
                                "quotes", day, today)
            if quotes is not None:
                foreign = _fetch_day(_T86_URL, {"date": stamp, "selectType": "ALLBUT0999", "response": "json"},
                                     "foreign", day, today)
                if foreign is not None or per_day:  # newest day must have both
                    per_day.append((day, _parse_quotes(quotes), _parse_foreign(foreign or {}), _parse_trust(foreign or {})))
        day -= timedelta(days=1)
    per_day.reverse()

    history: dict[str, list[DayBar]] = {}
    names: dict[str, str] = {}
    for d, quotes, foreign, trust in per_day:
        for code, (name, bar) in quotes.items():
            names[code] = name
            history.setdefault(code, []).append(
                DayBar(d, bar.open, bar.high, bar.low, bar.close, bar.volume, bar.trade_value,
                       # Published T86 but not listed = 投信 didn't trade it (0); no T86 = unknown.
                       foreign.get(code), trust.get(code, 0.0) if foreign else None, bar.reference)
            )
    logger.info("選股資料：%d 個交易日（%s ~ %s），%d 檔上市股",
                len(per_day), per_day[0][0] if per_day else "-", per_day[-1][0] if per_day else "-", len(history))
    return history, names


@dataclass
class ScreenOutcome:
    picks: list[ScreenResult]
    as_of: date | None              # data date actually used (last close included)
    trade_date: date | None = None  # the day these picks are meant to be shorted, if requested
    kind: str = "weak"
    volume_filters: bool = False

    def to_jsonable(self) -> dict:
        label = KINDS[self.kind] + ("＋量能條件" if self.volume_filters and self.kind in VOLUME_FILTER_KINDS else "")
        return {
            "kind": self.kind,
            "kind_label": label,
            "volume_filters": self.volume_filters,
            "picks": [p.to_jsonable() for p in self.picks],
            "as_of": self.as_of.isoformat() if self.as_of else None,
            "trade_date": self.trade_date.isoformat() if self.trade_date else None,
        }


def as_of_for_trade_date(trade_date: date, now: datetime | None = None) -> date:
    """The data date to screen with for shorting on `trade_date`: the
    weekday before it (a holiday there is skipped later, when that day turns
    out to have no data). Raises if that close hasn't been published yet --
    screening must never silently fall back to older data for a requested
    trade date."""
    now = now or datetime.now()
    if trade_date.weekday() >= 5:
        raise ValueError(f"{trade_date} 是週末，不是交易日")
    day = trade_date - timedelta(days=1)
    while day.weekday() >= 5:
        day -= timedelta(days=1)
    if day > now.date() or (day == now.date() and now.time() < _DATA_READY):
        raise ValueError(
            f"要選 {trade_date:%m/%d} 的做空標的，需要前一個交易日 {day:%m/%d} 的收盤與法人資料，"
            f"要等 {day:%m/%d} {_DATA_READY:%H:%M} 之後才會有"
        )
    return day


def screen(
    cfg: ShortScreenerConfig,
    as_of: date | None = None,
    trade_date: date | None = None,
    now: datetime | None = None,
    kind: str = "weak",
    volume_filters: bool = False,
    eligible_fn=None,
    get_broker=None,
) -> ScreenOutcome:
    """Pick with data up to `as_of` (default: latest), or -- given
    `trade_date` -- with data up to the trading day before it."""
    if kind not in KINDS:
        raise ValueError(f"選股類型必須是 {'/'.join(KINDS)}")
    now = now or datetime.now()
    if trade_date is not None:
        as_of = as_of_for_trade_date(trade_date, now)
    days = max(HISTORY_DAYS, 20 + cfg.recent_days, cfg.recent_days + cfg.prior_high_days,
               cfg.volume_days + 1, cfg.foreign_sell_days, 20 + cfg.top_recent_days,
               cfg.top_run_up_days + 1, cfg.amplitude_days + 1)
    history, names = load_history(now=now, days=days, as_of=as_of)
    actual_as_of = max((bars[-1].day for bars in history.values()), default=None)
    # Exchanges only publish *today's* day-trade list, so past dates are
    # filtered with the current one (close enough: the list rarely changes).
    try:
        eligible = eligible_fn(now.date()) if eligible_fn else None
    except Exception:  # noqa: BLE001 -- still useful without the day-trade filter
        logger.exception("當沖資格清單取得失敗，選股不過濾當沖資格")
        eligible = None
    # Only symbols that actually traded on the data date are candidates.
    history = {s: b for s, b in history.items() if b[-1].day == actual_as_of}
    lookup = None
    if (volume_filters or kind == "close") and cfg.min_closing_volume_ratio > 0 and get_broker is not None:
        lookup = ClosingVolumeLookup(get_broker)
    results = rank(history, names, eligible, cfg, kind, closing_stats=lookup, volume_filters=volume_filters)
    logger.info("做空候選・%s（資料日 %s%s）%d 檔：%s", KINDS[kind], actual_as_of,
                f"，給 {trade_date} 做空" if trade_date else "", len(results),
                "、".join(f"{r.symbol} {r.name}({r.score})" for r in results))
    return ScreenOutcome(results, actual_as_of, trade_date, kind, volume_filters)
