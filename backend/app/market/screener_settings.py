"""選股條件的介面設定：欄位說明，以及「settings.yaml 預設值 + 網頁上改過的值」合併。

網頁上改的值存在資料庫（key = screener），只影響選股建議，不影響實盤交易。
"""
from __future__ import annotations

from dataclasses import asdict, fields
from typing import Any, Dict, List

from ..config import ScreenerConfig

# (欄位, 說明, 分組, 單位)：單位 pct = 存成小數、畫面顯示 %；lots = 張；twd = 元；days = 天；x = 倍；n = 項／檔
FIELDS: List[tuple] = [
    ("target_count", "每種最多列出幾檔（收黑上漲型另外設）", "共用", "n"),
    ("min_trade_value_twd", "近 5 日平均成交值至少", "共用", "twd"),
    ("min_avg_amplitude_pct", "近期平均振幅至少（0 = 不篩）", "共用", "pct"),
    ("amplitude_days", "振幅計算天數", "共用", "days"),
    ("min_conditions", "至少符合幾項", "弱勢型", "n"),
    ("foreign_sell_days", "外資連續賣超至少幾天", "弱勢型", "days"),
    ("recent_days", "「近期」視窗（前高比較、爆量長上影線）", "弱勢型", "days"),
    ("prior_high_days", "前高 = 近期視窗再往前幾天的最高點", "弱勢型", "days"),
    ("volume_days", "比較下跌日／上漲日均量的天數", "弱勢型", "days"),
    ("down_up_volume_ratio", "下跌日均量 ≥ 上漲日均量 × 幾倍", "弱勢型", "x"),
    ("spike_volume_mult", "爆量 = 當日量 ≥ 20 日均量 × 幾倍", "弱勢型", "x"),
    ("upper_shadow_ratio", "長上影線 = 上影線占當日振幅至少", "弱勢型", "pct"),
    ("top_min_conditions", "至少符合幾項", "摸頭型", "n"),
    ("top_run_up_days", "漲幅計算天數", "摸頭型", "days"),
    ("top_run_up_pct", "「漲多」= 期間漲幅至少", "摸頭型", "pct"),
    ("top_ma_deviation_pct", "「乖離大」= 收盤高於 MA10 至少", "摸頭型", "pct"),
    ("top_recent_days", "爆量長上影線要出現在近幾日內", "摸頭型", "days"),
    ("top_pullback_pct", "「回落」= 收盤比近期高點低至少", "摸頭型", "pct"),
    ("top_require_extended", "必須符合「漲多」或「乖離大」", "摸頭型", "bool"),
    ("min_volume_lots", "當天成交量至少（0 = 不限）", "量能／尾盤爆量型", "lots"),
    ("min_closing_volume_ratio", "13:30 收盤量占全天至少（0 = 不檢查）", "量能／尾盤爆量型", "pct"),
    ("closing_auction_min_gain_pct", "收盤那一盤拉抬至少（0 = 不檢查）", "量能／尾盤爆量型", "pct"),
    ("close_require_trust_buy", "當天投信要買超", "量能／尾盤爆量型", "bool"),
    ("black_shadow_min_pct", "上影線（最高比收盤高）至少", "收黑上漲型", "pct"),
    ("black_shadow_max_pct", "上影線（最高比收盤高）最多", "收黑上漲型", "pct"),
    ("black_volume_ratio_min", "當天量至少是前一天的幾倍", "收黑上漲型", "x"),
    ("black_volume_ratio_max", "當天量最多是前一天的幾倍", "收黑上漲型", "x"),
    ("black_min_volume_lots", "當天成交量大於", "收黑上漲型", "lots"),
    ("black_target_count", "最多列出幾檔，依成交量排序（0 = 不限）", "收黑上漲型", "n"),
    ("rank_liquidity_weight", "流動性權重", "每日排行", "pct"),
    ("rank_volatility_weight", "振幅權重", "每日排行", "pct"),
    ("rank_momentum_weight", "漲跌幅權重", "每日排行", "pct"),
]
assert {f[0] for f in FIELDS} == {f.name for f in fields(ScreenerConfig)}, "FIELDS 要涵蓋 ScreenerConfig 每個欄位"
KEY = "screener"


def effective(base: ScreenerConfig, saved: Dict[str, Any] | None) -> ScreenerConfig:
    known = {f.name for f in fields(ScreenerConfig)}
    return ScreenerConfig(**{**asdict(base), **{k: v for k, v in (saved or {}).items() if k in known}})


def validate(changes: Dict[str, Any]) -> Dict[str, Any]:
    """檢查型別與範圍，回傳轉好型別的值。有問題丟 ValueError。"""
    types = {f.name: f.type for f in fields(ScreenerConfig)}
    labels = {k: label for k, label, _, _ in FIELDS}
    out: Dict[str, Any] = {}
    for k, v in changes.items():
        if k not in types:
            raise ValueError(f"沒有這個選股條件：{k}")
        t = str(types[k])
        try:
            if "bool" in t:
                val: Any = v if isinstance(v, bool) else str(v).lower() in ("1", "true", "yes", "on")
            elif "int" in t:
                f = float(v)
                if f != int(f):
                    raise ValueError
                val = int(f)
            else:
                val = float(v)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"「{labels[k]}」要填數字") from exc
        if not isinstance(val, bool) and val < 0:
            raise ValueError(f"「{labels[k]}」不能是負數")
        if k in ("target_count",) and not 1 <= val <= 50:
            raise ValueError("每種最多列出 1～50 檔")
        if k.endswith("_days") and not 1 <= val <= 60:
            raise ValueError(f"「{labels[k]}」要在 1～60 天")
        out[k] = val
    return out


def check_ranges(cfg: ScreenerConfig) -> None:
    """下限不能大於上限（單獨改一個欄位時 validate 看不出來）。有問題丟 ValueError。"""
    for lo, hi, name in (("black_shadow_min_pct", "black_shadow_max_pct", "上影線"),
                         ("black_volume_ratio_min", "black_volume_ratio_max", "量比")):
        if getattr(cfg, lo) > getattr(cfg, hi):
            raise ValueError(f"收黑上漲型的{name}：下限不能大於上限")


def describe(base: ScreenerConfig, saved: Dict[str, Any] | None) -> Dict[str, Any]:
    eff, defaults = asdict(effective(base, saved)), asdict(base)
    return {"fields": [{"key": k, "label": label, "group": g, "unit": u, "value": eff[k], "default": defaults[k]}
                       for k, label, g, u in FIELDS],
            "changed": sorted(k for k in (saved or {}) if saved[k] != defaults.get(k))}
