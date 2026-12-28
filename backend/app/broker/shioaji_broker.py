"""永豐 Shioaji 實作（證券帳戶、現股當沖）。

依 shioaji 1.x 的 API 撰寫；回呼的欄位在不同版本可能是 dict 或物件，所以一律用 _get 讀取。
所有呼叫都經過限速器。回呼在 Shioaji 的執行緒觸發，只做最輕的轉換就交給 listener。
"""
from __future__ import annotations

import logging
import math
import threading
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional

from ..config import Secrets
from ..core.clock import SystemClock
from ..core.models import (Action, Bar, BrokerPosition, ContractSpec, MarginInfo, OrderStatus, PriceType, Quote,
                           Side, Tick)
from .base import (Broker, BrokerAuthorizationError, BrokerError, BrokerRejected, FillEvent, OrderRequest,
                   OrderSnapshot, OrderUpdate)
from .ratelimit import RateLimiter

log = logging.getLogger(__name__)

def _get(obj: Any, key: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _name(v: Any) -> str:
    """把 Shioaji 的列舉值轉成字串，例如 Action.Buy → 'Buy'。"""
    if v is None:
        return ""
    s = getattr(v, "name", None) or str(v)
    return s.split(".")[-1]


def _const(sj, name: str):
    """shioaji 的常數在 sj.constant 底下，舊版有些也放在 sj 底下。"""
    c = getattr(sj, "constant", None)
    return getattr(c, name, None) or getattr(sj, name)


_STATUS_MAP = {
    "PendingSubmit": OrderStatus.SENT,
    "PreSubmitted": OrderStatus.SENT,
    "Submitted": OrderStatus.WORKING,
    "Inactive": OrderStatus.WORKING,
    "PartFilled": OrderStatus.PARTIAL,
    "Filled": OrderStatus.FILLED,
    "Cancelled": OrderStatus.CANCELLED,
    "Failed": OrderStatus.FAILED,
}


class ShioajiBroker(Broker):
    name = "shioaji"

    def __init__(self, secrets: Secrets, multipliers: Optional[Dict[str, int]] = None,
                 underlyings: Optional[Dict[str, str]] = None,
                 query_limit=(20, 5.0), order_limit=(10, 1.0), timeout_ms: int = 5000,
                 subscribe_trade: bool = True):
        super().__init__()
        self.secrets = secrets
        self.multipliers = dict(multipliers or {})
        self.timeout_ms = timeout_ms
        self.subscribe_trade = subscribe_trade
        self._query_rl = RateLimiter(*query_limit)
        self._order_rl = RateLimiter(*order_limit)
        self._clock = SystemClock()
        self.api = None
        self._sj = None
        self._contracts: Dict[str, Any] = {}
        self._trades: Dict[str, Any] = {}          # broker_id → Trade
        self._lock = threading.RLock()

    @property
    def is_simulation(self) -> bool:
        return self.secrets.simulation

    @property
    def account(self):
        return self.api.stock_account

    def _require_trade_api(self) -> None:
        if not self.subscribe_trade:
            raise BrokerRejected("此 Shioaji 連線僅供行情使用，委託與帳戶 API 已停用")

    # ---- 連線 ----
    def connect(self) -> None:
        import shioaji as sj
        self._sj = sj
        if not self.secrets.api_key or not self.secrets.secret_key:
            raise BrokerError("沒有設定 SHIOAJI_API_KEY / SHIOAJI_SECRET_KEY")
        api = sj.Shioaji(simulation=self.secrets.simulation)
        api.login(api_key=self.secrets.api_key, secret_key=self.secrets.secret_key,
                  subscribe_trade=self.subscribe_trade)
        if self.subscribe_trade and self.secrets.ca_path and self.secrets.ca_password:
            api.activate_ca(ca_path=self.secrets.ca_path, ca_passwd=self.secrets.ca_password,
                            person_id=self.secrets.person_id or None)
        elif self.subscribe_trade and not self.secrets.simulation:
            raise BrokerError("正式環境下單需要電子憑證：請設定 SHIOAJI_CA_PATH 與 SHIOAJI_CA_PASSWORD")
        if self.subscribe_trade and getattr(api, "stock_account", None) is None:
            raise BrokerError("這組帳號沒有證券帳戶，或證券 API 尚未簽署")
        self.api = api
        api.set_on_tick_stk_v1_callback(self._on_tick)
        api.set_on_bidask_stk_v1_callback(self._on_bidask)
        if self.subscribe_trade:
            api.set_order_callback(self._on_order)
        try:
            api.set_session_down_callback(self._on_session_down)
        except Exception:  # noqa: BLE001 -- 舊版沒有這個回呼
            log.debug("此版本 shioaji 不支援 session down 回呼")
        log.info("Shioaji 登入成功（模擬=%s）", self.secrets.simulation)

    def close(self) -> None:
        if self.api is not None:
            try:
                self.api.logout()
            except Exception:  # noqa: BLE001
                log.warning("Shioaji 登出失敗", exc_info=True)
            self.api = None

    def usage_remaining_mb(self) -> Optional[float]:
        try:
            self._query_rl.acquire()
            return self.api.usage().remaining_bytes / 1e6
        except Exception:  # noqa: BLE001
            return None

    def cert_expiry(self) -> Optional[datetime]:
        """電子憑證到期日（取不到就回傳 None）。"""
        for fn in ("get_ca_expiretime",):
            f = getattr(self.api, fn, None)
            if callable(f):
                try:
                    v = f(self.secrets.person_id) if self.secrets.person_id else f()
                    return v if isinstance(v, datetime) else None
                except Exception:  # noqa: BLE001
                    return None
        return None

    # ---- 股票 ----
    def clear_cache(self) -> None:
        self._contracts.clear()

    def refresh_contracts(self) -> None:
        """重新下載商品檔。永豐約 08:00 才更新成當天的參考價與漲跌停，太早登入拿到的是前一個交易日的。"""
        self._query_rl.acquire()
        try:
            self.api.fetch_contracts(contract_download=True)
        except Exception as exc:  # noqa: BLE001
            raise BrokerError(f"下載商品檔失敗：{exc}") from exc
        self.clear_cache()

    def _resolve(self, code: str):
        if code in self._contracts:
            return self._contracts[code]
        c = None
        try:
            c = self.api.Contracts.Stocks[code]
        except Exception:  # noqa: BLE001
            c = None
        if c is None:
            raise BrokerError(f"找不到股票 {code}，請確認代號（例如 2330）")
        self._contracts[code] = c
        return c

    def contract(self, code: str) -> ContractSpec:
        c = self._resolve(code)
        unit = self.multipliers.get(code) or _get(c, "unit") or 1000
        return ContractSpec(
            code=code, name=str(_get(c, "name", "")), multiplier=int(unit),
            reference=float(_get(c, "reference", 0) or 0), limit_up=float(_get(c, "limit_up", 0) or 0),
            limit_down=float(_get(c, "limit_down", 0) or 0), day_trade=_name(_get(c, "day_trade")) or "No",
            update_date=str(_get(c, "update_date", "") or "").replace("/", "-")[:10],
        )

    def subscribe(self, codes: List[str], underlyings: List[str]) -> None:
        sj = self._sj
        failed = []
        for code in codes:
            try:
                c = self._resolve(code)
                for qt in (sj.QuoteType.Tick, sj.QuoteType.BidAsk):
                    self._query_rl.acquire()
                    self.api.quote.subscribe(c, quote_type=qt, version=sj.QuoteVersion.v1)
            except Exception as exc:  # noqa: BLE001 -- 重複訂閱或單一股票失敗，記下來繼續
                log.warning("訂閱 %s 失敗：%s", code, exc)
                failed.append(code)
        if failed and len(failed) == len(codes):
            raise BrokerError(f"全部股票訂閱失敗：{', '.join(failed)}")

    def historical_bars(self, code: str, day: date) -> List[Bar]:
        """單次回補指定交易日的 1 分 K 棒；呼叫端負責快取，避免重複查詢。"""
        self._query_rl.acquire()
        try:
            raw = self.api.kbars(self._resolve(code), start=day.isoformat(), end=day.isoformat())
        except Exception as exc:  # noqa: BLE001
            raise BrokerError(f"查詢 {code} 歷史 K 棒失敗：{exc}") from exc
        data = raw if isinstance(raw, dict) else dict(raw)
        timestamps = data.get("ts")
        if timestamps is None:
            return []
        opens, highs = data.get("Open", []), data.get("High", [])
        lows, closes, volumes = data.get("Low", []), data.get("Close", []), data.get("Volume", [])
        amounts = data.get("Amount")
        out = []
        for i, ts in enumerate(timestamps):
            # Shioaji 以台北時間編碼奈秒時間戳，並標記 K 棒結束時間。
            end = datetime(1970, 1, 1) + timedelta(microseconds=int(ts) // 1000)
            start = end - timedelta(minutes=1)
            if start.date() != day:
                continue
            # Kbars Amount is NTD per shares while Volume and live ticks use lots; normalize to price × lots.
            amount = float(amounts[i]) / 1000.0 if amounts is not None and amounts[i] is not None else None
            if amount is not None and not math.isfinite(amount):
                amount = None
            out.append(Bar(code, start, float(opens[i]), float(highs[i]), float(lows[i]), float(closes[i]),
                           int(float(volumes[i])), amount))
        return out

    # ---- 回呼（Shioaji 執行緒）----
    def _on_tick(self, exchange, tick) -> None:
        try:
            if bool(_get(tick, "intraday_odd", False)):        # 盤中零股不算
                return
            self.listener.on_tick(Tick(
                code=str(_get(tick, "code")), ts=_get(tick, "datetime"),
                price=float(_get(tick, "close")), volume=int(_get(tick, "volume", 0) or 0),
                total_volume=int(_get(tick, "total_volume", 0) or 0), simtrade=bool(_get(tick, "simtrade", False)),
            ))
        except Exception:  # noqa: BLE001 -- 回呼裡絕不能丟例外出去
            log.exception("處理 tick 失敗")

    def _on_bidask(self, exchange, ba) -> None:
        try:
            if bool(_get(ba, "intraday_odd", False)) or bool(_get(ba, "simtrade", False)):
                return
            bids, asks = _get(ba, "bid_price") or [0], _get(ba, "ask_price") or [0]
            bvs, avs = _get(ba, "bid_volume") or [0], _get(ba, "ask_volume") or [0]
            self.listener.on_quote(Quote(
                code=str(_get(ba, "code")), ts=_get(ba, "datetime"),
                bid=float(bids[0]), ask=float(asks[0]), bid_volume=int(bvs[0]), ask_volume=int(avs[0]),
            ))
        except Exception:  # noqa: BLE001
            log.exception("處理五檔失敗")

    def _ts(self, raw) -> datetime:
        if isinstance(raw, datetime):
            return raw
        try:
            return datetime.utcfromtimestamp(float(raw)) + timedelta(hours=8)
        except Exception:  # noqa: BLE001
            return self._clock.now()

    def _on_order(self, stat, msg) -> None:
        try:
            kind = _name(stat)
            if "Deal" in kind:
                if _name(_get(msg, "order_lot")) in ("IntradayOdd", "Odd", "Fixing"):
                    return                                    # 零股、定盤成交不是本系統的整股當沖
                qty, price = int(_get(msg, "quantity", 0) or 0), float(_get(msg, "price", 0) or 0)
                if qty <= 0 or price <= 0:
                    log.error("成交回報格式不對，已忽略（對帳會補正）：%s", msg)
                    return
                broker_id = str(_get(msg, "trade_id", "") or "")
                code = str(_get(msg, "code", ""))
                action = Action.BUY if _name(_get(msg, "action")) == "Buy" else Action.SELL
                self.listener.on_fill(FillEvent(broker_id, code, action, qty, price, self._ts(_get(msg, "ts"))))
            elif "Order" in kind:
                op = _get(msg, "operation", {})
                order = _get(msg, "order", {})
                broker_id = str(_get(order, "id", "") or "")
                op_type, op_code, op_msg = str(_get(op, "op_type", "")), str(_get(op, "op_code", "")), \
                    str(_get(op, "op_msg", ""))
                if op_code not in ("", "00"):
                    status = OrderStatus.FAILED if op_type == "New" else OrderStatus.WORKING
                elif op_type == "Cancel":
                    status = OrderStatus.CANCELLED
                else:
                    status = OrderStatus.WORKING
                self.listener.on_order_update(OrderUpdate(broker_id, status, self._clock.now(), op_msg, op_type))
        except Exception:  # noqa: BLE001
            log.exception("處理委託回報失敗")

    def _on_session_down(self, *args) -> None:
        self.listener.on_disconnect("Shioaji 連線中斷")

    # ---- 委託 ----
    def place_order(self, req: OrderRequest) -> str:
        self._require_trade_api()
        sj = self._sj
        contract = self._resolve(req.code)
        market = req.price_type in (PriceType.MKT, PriceType.MKP)
        order = self.api.Order(
            action=_const(sj, "Action").Buy if req.action is Action.BUY else _const(sj, "Action").Sell,
            price=0 if market else req.price,
            quantity=req.qty,                                   # 單位：張
            price_type=_const(sj, "StockPriceType").MKT if market else _const(sj, "StockPriceType").LMT,
            order_type=_const(sj, "OrderType").IOC if market else _const(sj, "OrderType").ROD,
            order_lot=_const(sj, "StockOrderLot").Common,
            order_cond=_const(sj, "StockOrderCond").Cash,
            daytrade_short=bool(req.daytrade_short),           # True = 現股當沖先賣
            account=self.account,
        )
        self._order_rl.acquire()
        try:
            trade = self.api.place_order(contract, order, timeout=self.timeout_ms)
        except Exception as exc:  # noqa: BLE001 -- 逾時或網路錯誤：不確定有沒有送出
            message = str(exc).casefold()
            if "code: 406" in message and "please sign " in message and " first" in message:
                raise BrokerAuthorizationError("永豐 API 要求先完成下單文件簽署") from exc
            raise BrokerError(f"送單失敗：{exc}") from exc
        broker_id = str(_get(trade.order, "id", "") or "")
        status = _name(_get(trade.status, "status"))
        if status == "Failed" or not broker_id:
            raise BrokerRejected(str(_get(trade.status, "msg", "") or "券商拒絕委託"))
        with self._lock:
            self._trades[broker_id] = trade
        return broker_id

    def _trade(self, broker_id: str):
        with self._lock:
            t = self._trades.get(broker_id)
        if t is None:
            raise BrokerError(f"找不到委託 {broker_id}")
        return t

    def cancel_order(self, broker_id: str) -> None:
        self._require_trade_api()
        trade = self._trade(broker_id)
        self._order_rl.acquire()
        try:
            self.api.cancel_order(trade, timeout=self.timeout_ms)
        except Exception as exc:  # noqa: BLE001
            raise BrokerError(f"刪單失敗：{exc}") from exc

    def update_price(self, broker_id: str, price: float) -> None:
        self._require_trade_api()
        trade = self._trade(broker_id)
        self._order_rl.acquire()
        try:
            self.api.update_order(trade=trade, price=price, timeout=self.timeout_ms)
        except Exception as exc:  # noqa: BLE001
            raise BrokerError(f"改價失敗：{exc}") from exc

    def query_order(self, broker_id: str) -> OrderSnapshot:
        self._require_trade_api()
        trade = self._trade(broker_id)
        self._query_rl.acquire()
        try:
            self.api.update_status(self.account, trade=trade, timeout=self.timeout_ms)
        except Exception as exc:  # noqa: BLE001
            raise BrokerError(f"查詢委託失敗：{exc}") from exc
        st = trade.status
        deals = _get(st, "deals") or []
        qty = sum(int(_get(d, "quantity", 0)) for d in deals) or int(_get(st, "deal_quantity", 0) or 0)
        avg = (sum(float(_get(d, "price", 0)) * int(_get(d, "quantity", 0)) for d in deals) / qty) if deals and qty else None
        return OrderSnapshot(_STATUS_MAP.get(_name(_get(st, "status")), OrderStatus.WORKING), qty, avg,
                             str(_get(st, "msg", "") or ""))

    # ---- 帳務 ----
    def positions(self) -> List[BrokerPosition]:
        """帳上全部庫存（含以前買的股票），同一檔合併成淨部位。哪些是今天當沖的由 Trader 扣掉開盤前庫存判斷。"""
        self._require_trade_api()
        sj = self._sj
        self._query_rl.acquire()
        try:
            raw = self.api.list_positions(self.account, unit=_const(sj, "Unit").Common, timeout=self.timeout_ms)
        except Exception as exc:  # noqa: BLE001
            raise BrokerError(f"查詢庫存失敗：{exc}") from exc
        return merge_positions(
            (str(_get(p, "code")), Side.LONG if _name(_get(p, "direction")) == "Buy" else Side.SHORT,
             int(_get(p, "quantity", 0) or 0), float(_get(p, "price", 0) or 0),
             float(_get(p, "last_price", 0) or 0), float(_get(p, "pnl", 0) or 0)) for p in raw or [])

    def margin(self) -> MarginInfo:
        """股票帳戶沒有保證金，改用券商的交易額度。查不到就回傳空值（風控會略過這項）。"""
        self._require_trade_api()
        self._query_rl.acquire()
        try:
            t = self.api.trading_limits(self.account, timeout=self.timeout_ms)
        except Exception as exc:  # noqa: BLE001
            log.warning("查詢交易額度失敗：%s", exc)
            return MarginInfo()
        return MarginInfo(
            equity=float(_get(t, "trading_limit", 0) or 0),
            available=float(_get(t, "trading_available", 0) or 0),
            initial_margin=float(_get(t, "trading_used", 0) or 0),
        )


def merge_positions(rows) -> List[BrokerPosition]:
    """(code, side, qty, avg, last, pnl) → 每檔一筆淨部位。"""
    acc: Dict[str, Dict[str, float]] = {}
    for code, side, qty, avg, last, pnl in rows:
        if qty <= 0:
            continue
        a = acc.setdefault(code, {"net": 0, "long_q": 0, "long_v": 0.0, "short_q": 0, "short_v": 0.0,
                                  "last": 0.0, "pnl": 0.0})
        a["net"] += qty * side.sign
        key = "long" if side is Side.LONG else "short"
        a[key + "_q"] += qty
        a[key + "_v"] += avg * qty
        a["last"] = last or a["last"]
        a["pnl"] += pnl
    out = []
    for code, a in acc.items():
        if a["net"] == 0:
            continue
        side = Side.LONG if a["net"] > 0 else Side.SHORT
        key = "long" if side is Side.LONG else "short"
        avg = a[key + "_v"] / a[key + "_q"] if a[key + "_q"] else 0.0
        out.append(BrokerPosition(code, side, abs(int(a["net"])), avg, a["last"], a["pnl"]))
    return out
