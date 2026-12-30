"""回測服務：命令列與網頁回測頁共用。

- 下載 1 分 K（Shioaji）存成 CSV，只留日盤。
- 列出 K 棒檔、跑回測、寫報表、讀過去的報表。

run_backtest() 只用可以 pickle 的參數，API 會把它丟到獨立的子程序執行，避免盤中卡住交易主程序。
"""
from __future__ import annotations

import copy
import csv
import json
import re
from collections import Counter
from dataclasses import asdict
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

from app.config import Settings
from app.core.models import ContractSpec
from app.strategy.engine import REGISTRY

from .engine import BacktestEngine, BTTrade, load_bars, split_result, write_report

DAY_SESSION = (time(9, 0), time(13, 30))       # 股票一般交易時段（含 13:25–13:30 收盤集合競價）
DEFAULT_MULTIPLIER = 1000                     # 每張 1000 股
CODE_RE = re.compile(r"^[0-9A-Z]{4,6}$")          # 股票代號，例如 2330、00631L
NAME_RE = re.compile(r"^[\w.\-]+$")


class BacktestError(ValueError):
    """使用者輸入有問題（API 會回 400）。"""


# ---- 路徑 ----
def bars_dir(settings: Settings) -> Path:
    return settings.data_path / "bars"


def reports_dir(settings: Settings) -> Path:
    return settings.data_path / "reports"


def safe_child(base: Path, name: str, suffix: str = "") -> Path:
    """只允許 base 底下的檔名，擋掉 ../ 之類的路徑。"""
    if not name or not NAME_RE.match(name) or name.startswith("."):
        raise BacktestError("檔名不合法")
    p = (base / name).resolve()
    if p.parent != base.resolve() or (suffix and p.suffix != suffix):
        raise BacktestError("檔名不合法")
    return p


def parse_day(value: Optional[str], label: str) -> Optional[date]:
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise BacktestError(f"{label}格式要是 YYYY-MM-DD") from exc


# ---- 下載 K 棒 ----
def write_kbars(data: Dict[str, List], code: str, out: Path, day_only: bool = True) -> int:
    """把 Shioaji kbars 結果寫成回測用 CSV。回傳寫入幾根。"""
    out.parent.mkdir(parents=True, exist_ok=True)
    n = 0
    tmp = out.with_suffix(".tmp")
    with tmp.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["datetime", "code", "open", "high", "low", "close", "volume"])
        for i, ts in enumerate(data["ts"]):
            # Shioaji 的 ts 是把台北時間當成 UTC 的奈秒數，且以 K 棒「結束」時間標記 → 換成開始時間
            start = datetime(1970, 1, 1) + timedelta(microseconds=int(ts) // 1000) - timedelta(minutes=1)
            if day_only and not (DAY_SESSION[0] <= start.time() < DAY_SESSION[1]):
                continue
            w.writerow([start.isoformat(), code, data["Open"][i], data["High"][i], data["Low"][i],
                        data["Close"][i], data["Volume"][i]])
            n += 1
    tmp.replace(out)
    return n


def fetch_kbars(broker, code: str, start: date, end: date, out: Path) -> int:
    """broker 要是已登入的 ShioajiBroker。"""
    contract = broker._resolve(code)
    limiter = getattr(broker, "_query_rl", None)
    if limiter is not None:
        limiter.acquire()
    kb = broker.api.kbars(contract, start=start.isoformat(), end=end.isoformat())
    data = kb if isinstance(kb, dict) else dict(kb)
    return write_kbars(data, code, out)


def validate_fetch(code: str, start: Optional[str], end: Optional[str]):
    code = (code or "").strip().upper()
    if not CODE_RE.match(code):
        raise BacktestError("股票代號格式不對，例如 2330")
    s, e = parse_day(start, "開始日期"), parse_day(end, "結束日期")
    if not s or not e:
        raise BacktestError("請填開始與結束日期")
    if s > e:
        raise BacktestError("開始日期不能晚於結束日期")
    if (e - s).days > 731:
        raise BacktestError("一次最多下載兩年")
    return code, s, e


# ---- K 棒檔清單 ----
def list_bar_files(settings: Settings) -> List[Dict[str, Any]]:
    d = bars_dir(settings)
    if not d.exists():
        return []
    out = []
    for p in sorted(d.glob("*.csv"), key=lambda x: x.stat().st_mtime, reverse=True):
        codes, days, rows = set(), set(), 0
        try:
            with p.open(encoding="utf-8") as fh:
                for row in csv.DictReader(fh):
                    rows += 1
                    codes.add(row.get("code", ""))
                    days.add((row.get("datetime") or row.get("start") or "")[:10])
        except (OSError, UnicodeDecodeError, csv.Error):
            continue
        days.discard("")
        out.append({"name": p.name, "size": p.stat().st_size, "rows": rows, "codes": sorted(codes),
                    "first_day": min(days) if days else None, "last_day": max(days) if days else None,
                    "trading_days": len(days)})
    return out


# ---- 策略參數 ----
def strategy_options(settings: Settings) -> List[Dict[str, Any]]:
    out = []
    for c in settings.strategies:
        cls = REGISTRY.get(c.name)
        if cls is None:
            continue
        out.append({"name": c.name, "label": cls.label, "enabled": c.enabled,
                    "params": {**cls.defaults, **c.params}, "defaults": dict(cls.defaults)})
    return out


def _cast(value: Any, default: Any, label: str) -> Any:
    try:
        if isinstance(default, bool):
            if isinstance(value, str):
                return value.strip().lower() in ("1", "true", "yes", "on")
            return bool(value)
        if isinstance(default, int):
            f = float(value)
            if f != int(f):
                raise ValueError
            return int(f)
        if isinstance(default, float):
            return float(value)
        if isinstance(default, str) and re.match(r"^\d{1,2}:\d{2}$", default):
            v = str(value).strip()
            datetime.strptime(v, "%H:%M")
            return v
        return str(value)
    except (TypeError, ValueError) as exc:
        raise BacktestError(f"參數 {label} 的值 {value!r} 不對") from exc


# 回測頁可以另外調整的風控／成本／時間（只影響回測，不改實盤）
ENV_FIELDS: Dict[str, List[str]] = {
    "trading": ["capital_twd"],
    "risk": ["max_open_positions", "max_trades_per_day", "max_stops_per_code", "max_daily_loss_pct",
             "max_consecutive_losses", "pause_minutes", "min_volume_5m", "max_slippage_ticks"],
    "costs": ["fee_discount", "fee_min", "slippage_ticks_backtest"],
    "schedule": ["trading_start", "exit_only", "flatten_1"],
}
# 填 0 代表關閉的風控欄位；其他風控欄位要大於 0
ENV_ZERO_OK = {"max_daily_loss_pct", "max_consecutive_losses", "pause_minutes", "max_slippage_ticks"}


def env_options(settings: Settings) -> Dict[str, Dict[str, Any]]:
    """回測頁「風控／成本／時間」目前的值（設定檔＋設定頁）。"""
    return {sec: {k: getattr(getattr(settings, sec), k) for k in keys} for sec, keys in ENV_FIELDS.items()}


def _apply_env(s: Settings, env: Optional[Dict[str, Dict[str, Any]]]) -> None:
    for sec, values in (env or {}).items():
        if sec not in ENV_FIELDS:
            raise BacktestError(f"不認得的設定區塊：{sec}")
        obj = getattr(s, sec)
        for k, v in (values or {}).items():
            if k not in ENV_FIELDS[sec]:
                raise BacktestError(f"{sec} 沒有可以在回測調整的 {k}")
            new = _cast(v, getattr(obj, k), k)
            if isinstance(new, (int, float)) and not isinstance(new, bool):
                if new < 0 or (new == 0 and sec in ("risk", "trading") and k not in ENV_ZERO_OK):
                    raise BacktestError(f"{k} 的值 {v} 不對")
            setattr(obj, k, new)
    sch = s.schedule
    if not (sch.trading_start <= sch.exit_only <= sch.flatten_1 <= "13:25"):
        raise BacktestError("時間要由早到晚：最早進場 ≤ 停止開新倉 ≤ 強制出場 ≤ 13:25")


def apply_params(settings: Settings, overrides: Optional[Dict[str, Dict[str, Any]]],
                 enabled: Optional[Dict[str, bool]] = None,
                 env: Optional[Dict[str, Dict[str, Any]]] = None) -> Settings:
    """回傳套用策略參數（與回測用的風控／成本／時間）後的設定副本（不改動原本的設定）。"""
    s = copy.deepcopy(settings)
    _apply_env(s, env)
    by_name = {c.name: c for c in s.strategies}
    for name, params in (overrides or {}).items():
        cfg = by_name.get(name)
        if cfg is None:
            raise BacktestError(f"沒有這個策略：{name}")
        defaults = REGISTRY[name].defaults
        for k, v in (params or {}).items():
            if k not in defaults:
                raise BacktestError(f"策略 {name} 沒有參數 {k}")
            cfg.params[k] = _cast(v, defaults[k], k)
    for name, on in (enabled or {}).items():
        if name in by_name:
            by_name[name].enabled = bool(on)
    if not any(c.enabled for c in s.strategies):
        raise BacktestError("至少要啟用一個策略")
    return s


# ---- 回測 ----
def _late_summary(signals: List[Dict]) -> Dict[str, Any]:
    """過了進場時間的訊號，如果照同樣規則進場的合計。沒進場的依原因計數。"""
    nets = [s["sim"]["net"] for s in signals if s.get("sim")]
    skipped = Counter(re.sub(r"[\d.,]+", "N", s["sim_note"]) for s in signals if s.get("sim_note") and not s.get("sim"))
    by_day: Dict[str, float] = {}
    for s in signals:
        if s.get("sim"):
            by_day[s["ts"][:10]] = by_day.get(s["ts"][:10], 0.0) + s["sim"]["net"]
    return {"trades": len(nets), "wins": sum(n > 0 for n in nets), "net": round(sum(nets)),
            "net_without_best3": round(sum(sorted(by_day.values(), reverse=True)[3:])) if len(by_day) > 3 else None,
            "skipped": [{"reason": k, "count": v} for k, v in skipped.most_common()]}


def _merge_signals(signals: List[Dict]) -> List[Dict[str, Any]]:
    """同一檔同一天因為同樣原因連續被擋（每根 K 棒都會再試一次），合併成一筆並記次數。"""
    out: List[Dict[str, Any]] = []
    blocked: Dict[tuple, Dict[str, Any]] = {}
    for s in signals:
        key = (s["code"], s["ts"][:10], re.sub(r"[\d.,]+", "N", s["status"]))
        if s["kind"] == "blocked" and key in blocked:
            blocked[key]["times"] += 1
            continue
        item = {**s, "times": 1}
        if s["kind"] == "blocked":
            blocked[key] = item
        out.append(item)
    return out


def _short_of_funds(rejected: List[Dict], trades: List[Dict]) -> List[Dict[str, Any]]:
    """有訊號但資金不足的股票。同一檔一天可能連續好幾根 K 棒都有訊號，只算一次；當天後來有進場的不算。"""
    traded = {(t["code"], t["trade_date"]) for t in trades}
    out: Dict[str, Dict[str, Any]] = {}
    seen = set()
    for r in rejected:
        key = (r["code"], r["ts"][:10])
        if not r.get("funds") or key in seen or key in traded:
            continue
        seen.add(key)
        item = out.setdefault(r["code"], {"code": r["code"], "days": 0, "value": 0, "over_capital": False, "first": r["ts"]})
        item["days"] += 1
        item["value"] = max(item["value"], r["value"])
        item["over_capital"] = item["over_capital"] or r["over_capital"]
    return sorted(out.values(), key=lambda x: (-x["days"], -x["value"]))


def _payload(summary: Dict, trades: List[Dict], days: List[str], rejected: List[Dict],
             meta: Dict[str, Any], signals: Optional[List[Dict]] = None) -> Dict[str, Any]:
    by_day: Dict[str, Dict[str, float]] = {d: {"net": 0.0, "trades": 0} for d in days}
    for t in trades:
        d = by_day.setdefault(t["trade_date"], {"net": 0.0, "trades": 0})
        d["net"] += float(t["net"])
        d["trades"] += 1
    daily = [{"trade_date": k, "net": round(v["net"]), "trades": v["trades"]} for k, v in sorted(by_day.items())]
    reasons = Counter("資金不足" if r.get("funds") else re.sub(r"[\d.]+", "N", r.get("reason", "")) for r in rejected)
    return {"meta": meta, "summary": summary, "days": len(days), "daily": daily, "trades": trades,
            "signals": _merge_signals(signals or []), "late": _late_summary(signals or []), "short_of_funds": _short_of_funds(rejected, trades),
            "rejected": len(rejected), "rejected_reasons": [{"reason": k, "count": v} for k, v in reasons.most_common(10)]}


def run_backtest(settings: Settings, file: str, start: Optional[str] = None, end: Optional[str] = None,
                 split: Optional[str] = None, multiplier: Optional[int] = None,
                 params: Optional[Dict[str, Dict[str, Any]]] = None, enabled: Optional[Dict[str, bool]] = None,
                 bars_path: Optional[Path] = None, out_dir: Optional[Path] = None,
                 env: Optional[Dict[str, Dict[str, Any]]] = None) -> Dict[str, Any]:
    """跑一次回測、寫報表，回傳給前端的結果。bars_path 給命令列用（可以是任意路徑）。"""
    path = bars_path or safe_child(bars_dir(settings), file, ".csv")
    if not path.exists():
        raise BacktestError(f"找不到 K 棒檔 {file}")
    s_day, e_day, split_day = parse_day(start, "開始日期"), parse_day(end, "結束日期"), parse_day(split, "切分日期")
    mult_default = int(multiplier or DEFAULT_MULTIPLIER)
    if mult_default <= 0:
        raise BacktestError("每點價值要大於 0")
    cfg = apply_params(settings, params, enabled, env)

    try:
        bars = load_bars(path)
    except (KeyError, ValueError) as exc:
        raise BacktestError(f"K 棒檔格式不對：{exc}") from exc
    if s_day:
        bars = {d: b for d, b in bars.items() if d >= s_day}
    if e_day:
        bars = {d: b for d, b in bars.items() if d <= e_day}
    return run_loaded(cfg, bars, path.name, split_day, mult_default, out_dir=out_dir, settings=settings)


def run_loaded(cfg: Settings, bars, label: str, split_day: Optional[date], mult_default: int = DEFAULT_MULTIPLIER,
               out_dir: Optional[Path] = None, settings: Optional[Settings] = None,
               prev_closes=None, extra_meta: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """用已經載入的 K 棒（{日期: [Bar]}）跑回測、寫報表。cfg 是已套用策略參數的設定。"""
    settings = settings or cfg
    if not bars:
        raise BacktestError("這個日期範圍沒有 K 棒資料")
    codes = sorted({b.code for day in bars.values() for b in day})
    mult = {w.code: w.multiplier for w in cfg.watchlist}
    specs = {c: ContractSpec(c, multiplier=int(mult.get(c) or mult_default)) for c in codes}

    res = BacktestEngine(cfg, specs).run(bars, prev_closes)
    summary = split_result(res, split_day)
    created = datetime.now()
    meta = {
        "created": created.isoformat(timespec="seconds"), "file": label,
        "start": min(bars).isoformat(), "end": max(bars).isoformat(), "split": split_day.isoformat() if split_day else None,
        "multipliers": {c: s.multiplier for c, s in specs.items()},
        "strategies": [{"name": c.name, "enabled": c.enabled, "params": dict(c.params)} for c in cfg.strategies],
        "risk": asdict(cfg.risk), "slippage_ticks": cfg.costs.slippage_ticks_backtest, "env": env_options(cfg),
        **(extra_meta or {}),
    }
    out = out_dir or reports_dir(settings) / f"backtest-{created:%Y%m%d-%H%M%S-%f}"
    write_report(res, summary, out)
    payload = _payload(summary, [asdict(t) for t in res.trades], res.days, res.rejected, meta, res.signals)
    payload["meta"]["report"] = out.name
    (out / "result.json").write_text(json.dumps({k: v for k, v in payload.items() if k != "trades"},
                                                ensure_ascii=False, indent=2), encoding="utf-8")
    return payload


# ---- 單筆交易的當天走勢 ----
def chart_bars(settings: Settings, code: str, day: str, report: str = "") -> Dict[str, Any]:
    """某檔某天的 1 分 K（只讀本機，不連券商）與該次回測設定的開盤區間。"""
    if not CODE_RE.match(code or ""):
        raise BacktestError("股票代號格式不對")
    d = parse_day(day, "日期")
    if d is None:
        raise BacktestError("請指定日期")
    meta: Dict[str, Any] = {}
    if report:
        p = safe_child(reports_dir(settings), report) / "result.json"
        if report.startswith("backtest-") and p.exists():
            meta = json.loads(p.read_text(encoding="utf-8")).get("meta") or {}
    paths = [bars_dir(settings) / "cache" / code / f"{d:%Y-%m}.csv"]
    file = str(meta.get("file") or "")
    if file.endswith(".csv") and NAME_RE.match(file):               # 單一 K 棒檔的回測
        paths.insert(0, safe_child(bars_dir(settings), file, ".csv"))
    bars: List = []
    for p in paths:
        if p.exists():
            bars = [b for b in load_bars(p).get(d, []) if b.code == code]
        if bars:
            break
    hi = lo = None
    params = next((s.get("params") or {} for s in meta.get("strategies") or [] if s.get("name") == "orb_vwap"), None)
    if bars and params is not None:
        conf = {**REGISTRY["orb_vwap"].defaults, **params}
        start = datetime.combine(d, datetime.strptime(conf["or_start"], "%H:%M").time())
        box = [b for b in bars if start <= b.start < start + timedelta(minutes=int(conf["or_minutes"]))]
        if box:
            hi, lo = max(b.high for b in box), min(b.low for b in box)
    return {"bars": [b.to_dict() for b in bars], "or_high": hi, "or_low": lo}


# ---- 過去的報表 ----
def list_reports(settings: Settings, limit: int = 30) -> List[Dict[str, Any]]:
    d = reports_dir(settings)
    if not d.exists():
        return []
    out = []
    for p in sorted(d.glob("backtest-*"), reverse=True):
        if not p.is_dir():
            continue
        item: Dict[str, Any] = {"name": p.name}
        try:
            if (p / "result.json").exists():
                r = json.loads((p / "result.json").read_text(encoding="utf-8"))
                item.update(created=r["meta"].get("created"), file=r["meta"].get("file"),
                            start=r["meta"].get("start"), end=r["meta"].get("end"), summary=r["summary"]["all"])
            elif (p / "summary.json").exists():
                r = json.loads((p / "summary.json").read_text(encoding="utf-8"))
                item.update(summary=r["summary"]["all"])
            else:
                continue
        except (OSError, ValueError, KeyError):
            continue
        out.append(item)
        if len(out) >= limit:
            break
    return out


def load_report(settings: Settings, name: str) -> Dict[str, Any]:
    p = safe_child(reports_dir(settings), name)
    if not p.is_dir() or not name.startswith("backtest-"):
        raise BacktestError("找不到這份報表")
    trades: List[Dict[str, Any]] = []
    if (p / "trades.csv").exists():
        types = {f: str(t) for f, t in BTTrade.__annotations__.items()}

        def conv(k: str, v: str) -> Any:
            t = types.get(k, "")
            if "float" in t:
                return float(v)
            if "int" in t:
                return int(float(v))
            return v

        with (p / "trades.csv").open(encoding="utf-8") as fh:
            for row in csv.DictReader(fh):
                trades.append({k: conv(k, v) for k, v in row.items()})
    if (p / "result.json").exists():
        r = json.loads((p / "result.json").read_text(encoding="utf-8"))
        r["trades"] = trades
        return r
    if not (p / "summary.json").exists():
        raise BacktestError("找不到這份報表")
    s = json.loads((p / "summary.json").read_text(encoding="utf-8"))
    days = sorted({t["trade_date"] for t in trades})
    payload = _payload(s["summary"], trades, days, [], {"report": p.name})
    payload["days"] = s.get("days", len(days))
    payload["rejected"] = s.get("rejected", 0)
    return payload
