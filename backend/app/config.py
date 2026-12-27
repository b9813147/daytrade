"""讀取 .env（密鑰）與 config/settings.yaml（參數）。

密鑰只從環境變數或 .env 讀，不寫進 YAML、不寫進日誌。
"""
from __future__ import annotations

import logging
import os
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

ROOT = Path(__file__).resolve().parents[2]          # daytrade/
DEFAULT_SETTINGS = ROOT / "config" / "settings.yaml"
EXAMPLE_SETTINGS = ROOT / "config" / "settings.example.yaml"


def _env_bool(name: str, default: bool) -> bool:
    val = os.environ.get(name)
    if val is None or val.strip() == "":
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


@dataclass
class Secrets:
    api_key: str = ""
    secret_key: str = ""
    simulation: bool = True
    ca_path: str = ""
    ca_password: str = ""
    person_id: str = ""
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    dashboard_token: str = ""
    dashboard_totp_secret: str = ""

    @classmethod
    def from_env(cls) -> "Secrets":
        return cls(
            api_key=os.environ.get("SHIOAJI_API_KEY", "").strip(),
            secret_key=os.environ.get("SHIOAJI_SECRET_KEY", "").strip(),
            simulation=_env_bool("SHIOAJI_SIMULATION", True),
            ca_path=os.environ.get("SHIOAJI_CA_PATH", "").strip(),
            ca_password=os.environ.get("SHIOAJI_CA_PASSWORD", ""),
            person_id=os.environ.get("SHIOAJI_PERSON_ID", "").strip(),
            telegram_bot_token=os.environ.get("TELEGRAM_BOT_TOKEN", "").strip(),
            telegram_chat_id=os.environ.get("TELEGRAM_CHAT_ID", "").strip(),
            dashboard_token=os.environ.get("DASHBOARD_TOKEN", "").strip(),
            dashboard_totp_secret=os.environ.get("DASHBOARD_TOTP_SECRET", "").strip(),
        )


@dataclass
class TradingConfig:
    capital_twd: float = 1_000_000          # 投入資金，用來算單日虧損上限
    live_orders_enabled: bool = False       # 相容舊設定；一般 run 固定本機模擬，不會送出 Shioaji 委託
    allow_short: bool = True                # 允許先賣後買（現股當沖做空）；帳戶要有當沖資格，且該股可先賣
    entry_timeout_s: float = 20.0           # 進場限價單多久沒成交就刪單（不追價）
    exit_reprice_s: float = 5.0             # 停損出場單多久沒成交就往對手價再靠一檔
    exit_max_reprice: int = 3
    market_exit_type: str = "MKT"           # 最後手段：市價（股票只有 MKT）
    adopt_stop_pct: float = 1.5             # 接管外部部位時套用的停損 %


@dataclass
class WatchItem:
    code: str                               # 股票代號，例如 2330
    underlying: str = ""                    # 不用填（保留給舊設定檔相容）
    multiplier: Optional[int] = None        # 每張股數；不填就是 1000
    enabled: bool = True
    note: str = ""


@dataclass
class StrategyConfig:
    name: str
    enabled: bool = True
    params: Dict[str, Any] = field(default_factory=dict)


@dataclass
class RiskConfig:
    max_slippage_ticks: int = 2             # 單筆：最大滑價
    max_qty_per_order: int = 1              # 單筆：最大張數
    max_positions_per_code: int = 1         # 單一標的：最大持倉筆數
    max_stops_per_code: int = 2             # 單一標的：單日停損次數上限
    min_best_level_qty: int = 2             # 單一標的：最佳一檔掛單量下限
    min_volume_5m: int = 20                 # 單一標的：近 5 分鐘成交量下限（張）
    max_open_positions: int = 3             # 全帳戶：同時持倉檔數
    max_margin_usage_pct: float = 50.0      # 全帳戶：券商交易額度使用率
    max_daily_loss_pct: float = 2.0         # 全帳戶：單日最大虧損（含未實現，資金的 %）
    max_trades_per_day: int = 20            # 全帳戶：單日最大進場次數
    max_consecutive_losses: int = 4         # 全帳戶：連續虧損次數
    pause_minutes: int = 30                 # 連續虧損後暫停幾分鐘
    stale_quote_seconds: float = 10.0       # 系統：報價中斷幾秒視為異常
    order_ack_timeout_s: float = 5.0        # 系統：委託幾秒沒回報就查詢（不重送）
    max_orders_per_minute: int = 10         # 系統：1 分鐘委託上限，超過就全部停止


@dataclass
class ScheduleConfig:
    preopen: str = "07:30"
    subscribe: str = "08:30"
    futures_open: str = "08:45"             # 盤前試撮觀察（不開倉）；名稱沿用舊版
    stock_open: str = "09:00"
    trading_start: str = "09:05"
    exit_only: str = "13:00"
    flatten_1: str = "13:15"                # 13:25 起是收盤集合競價，一定要在這之前平完
    flatten_2: str = "13:18"
    flatten_3: str = "13:21"
    verify: str = "13:35"
    post: str = "13:45"
    closed: str = "18:00"


@dataclass
class CostConfig:
    fee_rate: float = 0.001425              # 手續費率（買、賣各收一次）
    fee_discount: float = 1.0               # 手續費折扣，例如 2.8 折填 0.28，依你跟券商談的
    fee_min: float = 20.0                   # 每筆最低手續費（元）
    tax_rate: float = 0.0015                # 證交稅（只有賣出收）：現股當沖減半 0.15%，以財政部公告為準
    slippage_ticks_backtest: int = 1        # 回測假設每次成交滑價幾檔


@dataclass
class ScreenerConfig:
    """做空選股（app/market/screener.py，移植自 stocksell）。預設值跟 stocksell 的 config.yaml 一樣。"""
    target_count: int = 10
    min_conditions: int = 3
    min_trade_value_twd: float = 50_000_000     # 近 5 日平均成交值門檻
    foreign_sell_days: int = 3
    recent_days: int = 5
    prior_high_days: int = 15
    volume_days: int = 10
    down_up_volume_ratio: float = 1.2
    spike_volume_mult: float = 2.0
    upper_shadow_ratio: float = 0.5
    min_avg_amplitude_pct: float = 0.04          # 近 amplitude_days 日平均振幅門檻；0 = 不篩
    amplitude_days: int = 10
    top_min_conditions: int = 3
    top_run_up_days: int = 10
    top_run_up_pct: float = 0.15
    top_ma_deviation_pct: float = 0.10
    top_recent_days: int = 3
    top_pullback_pct: float = 0.03
    top_require_extended: bool = True
    min_volume_lots: int = 20000                 # 量能條件：資料日成交量（張）
    min_closing_volume_ratio: float = 0.05       # 尾盤爆量：13:30 收盤量 > 全天的這個比例
    closing_auction_min_gain_pct: float = 0.01   # 尾盤爆量型：收盤那一盤拉抬 > 這個比例
    close_require_trust_buy: bool = True         # 尾盤爆量型：投信買超
    # 收黑上漲型：開高走低收黑，但仍比昨收高（條件由使用者提供）
    black_shadow_min_pct: float = 0.01           # 上影線 =（最高 - 收盤）/ 收盤，下限
    black_shadow_max_pct: float = 0.02           # 上限
    black_volume_ratio_min: float = 0.8          # 當天量 / 前一天量，下限
    black_volume_ratio_max: float = 1.3          # 上限
    black_min_volume_lots: int = 2000            # 當天成交量要「大於」幾張
    black_target_count: int = 0                  # 最多列出幾檔（依成交量排序）；0 = 不限
    # 每日排行的權重（三個加起來建議 = 1）
    rank_liquidity_weight: float = 0.3
    rank_volatility_weight: float = 0.3
    rank_momentum_weight: float = 0.4


@dataclass
class MarketConfig:
    near_threshold: float = 0.8             # 條件達成度超過多少算「接近條件」
    record_ticks: bool = True               # 把 tick 存成 CSV，之後可以重播


@dataclass
class NotifyConfig:
    urgent_repeat_seconds: int = 60         # 緊急通知每隔幾秒重送，直到在 App 上確認
    urgent_max_repeats: int = 15
    heartbeat_alert_seconds: int = 120      # 盤中多久沒心跳就發緊急通知（外部監控用）


@dataclass
class ApiConfig:
    host: str = "127.0.0.1"
    port: int = 8100
    cors_origins: List[str] = field(default_factory=lambda: ["http://localhost:5173"])


@dataclass
class Settings:
    trading: TradingConfig = field(default_factory=TradingConfig)
    watchlist: List[WatchItem] = field(default_factory=list)
    strategies: List[StrategyConfig] = field(default_factory=list)
    risk: RiskConfig = field(default_factory=RiskConfig)
    schedule: ScheduleConfig = field(default_factory=ScheduleConfig)
    costs: CostConfig = field(default_factory=CostConfig)
    screener: ScreenerConfig = field(default_factory=ScreenerConfig)
    market: MarketConfig = field(default_factory=MarketConfig)
    notify: NotifyConfig = field(default_factory=NotifyConfig)
    api: ApiConfig = field(default_factory=ApiConfig)
    data_dir: str = "data"

    @property
    def data_path(self) -> Path:
        p = Path(self.data_dir)
        return p if p.is_absolute() else ROOT / p

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


# 期貨版用過、現股版已經不用的設定：讀到就略過（記警告），舊的 settings.yaml 不會讓系統起不來
RETIRED = {"trading": {"octype"}, "costs": {"fee_per_contract"}}


def _build(cls, raw: Optional[Dict[str, Any]], section: str):
    raw = dict(raw or {})
    retired = RETIRED.get(section, set()) & set(raw)
    if retired:
        logging.getLogger(__name__).warning("settings.yaml 的 %s 有期貨版的舊設定，已略過：%s",
                                            section, "、".join(sorted(retired)))
        for k in retired:
            raw.pop(k)
    known = {f.name for f in fields(cls)}
    unknown = set(raw) - known
    if unknown:
        raise ValueError(f"settings.yaml 的 {section} 有不認得的設定：{', '.join(sorted(unknown))}")
    return cls(**raw)


def load_settings(path: Optional[Path] = None) -> Settings:
    path = Path(path) if path else (DEFAULT_SETTINGS if DEFAULT_SETTINGS.exists() else EXAMPLE_SETTINGS)
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    allowed = {f.name for f in fields(Settings)}
    unknown = set(raw) - allowed
    if unknown:
        raise ValueError(f"settings.yaml 有不認得的區塊：{', '.join(sorted(unknown))}")
    return Settings(
        trading=_build(TradingConfig, raw.get("trading"), "trading"),
        watchlist=[_build(WatchItem, {**w, "code": str(w.get("code", "")).strip()}, "watchlist")
                   for w in raw.get("watchlist") or []],
        strategies=[_build(StrategyConfig, s, "strategies") for s in raw.get("strategies") or []],
        risk=_build(RiskConfig, raw.get("risk"), "risk"),
        schedule=_build(ScheduleConfig, raw.get("schedule"), "schedule"),
        costs=_build(CostConfig, raw.get("costs"), "costs"),
        screener=_build(ScreenerConfig, raw.get("screener"), "screener"),
        market=_build(MarketConfig, raw.get("market"), "market"),
        notify=_build(NotifyConfig, raw.get("notify"), "notify"),
        api=_build(ApiConfig, raw.get("api"), "api"),
        data_dir=raw.get("data_dir", "data"),
    )


def load_env(path: Optional[Path] = None) -> None:
    try:
        from dotenv import load_dotenv
    except ImportError:  # pragma: no cover
        return
    load_dotenv(path or ROOT / ".env", override=False)
