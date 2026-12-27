"""日誌的行情來源：查 Shioaji 即時快照。只查詢，不訂閱、不下單。

優先用系統現有的行情連線；自動交易那邊沒連上（例如監控清單是空的、啟動檢查失敗）時，
開盤時段自己另外登入一條只查行情的連線，日誌才不會跟著停擺。
"""
from __future__ import annotations

import logging
import threading
from datetime import date, datetime, time, timedelta
from typing import Any, Dict, List, Optional

from ..broker.base import BrokerError, shioaji_data_broker
from .service import FUTURES, Info, JournalError, Provider, QuoteNow


log = logging.getLogger(__name__)
CONNECT_HOURS = (time(8, 30), time(14, 30))
RETRY = timedelta(seconds=60)                 # 登入失敗後隔多久再試，避免一直重登
MAX_AGE = timedelta(hours=8)                  # 自己的連線用多久就換新的


class ShioajiProvider(Provider):
    def __init__(self, trader):
        self.trader = trader
        self._lock = threading.Lock()
        self._own = None
        self._own_at: Optional[datetime] = None
        self._failed_at: Optional[datetime] = None

    def _new_broker(self, main):
        from ..broker.shioaji_broker import ShioajiBroker
        return ShioajiBroker(main.secrets, subscribe_trade=False)

    def _drop_own(self) -> None:
        own, self._own = self._own, None
        if own is not None:
            try:
                own.close()
            except Exception:  # noqa: BLE001
                log.debug("關閉日誌行情連線失敗", exc_info=True)

    def _broker(self, any_time: bool = False):
        main = shioaji_data_broker(self.trader.broker)
        if main is None:
            raise JournalError("目前沒有連 Shioaji（例如重播模式），查不到報價")
        with self._lock:
            if getattr(main, "api", None) is not None:
                self._drop_own()
                return main
            now = self.trader.clock.now()
            if self._own is not None and now - self._own_at < MAX_AGE:
                return self._own
            self._drop_own()
            open_now = (self.trader.calendar.is_trading_day(now.date())
                        and CONNECT_HOURS[0] <= now.time() < CONNECT_HOURS[1])
            if not open_now and not any_time:
                raise JournalError(f"現在沒有開盤，交易日 {CONNECT_HOURS[0]:%H:%M} 後會顯示報價")
            if self._failed_at is not None and now - self._failed_at < RETRY:
                raise JournalError("行情連線失敗，一分鐘後會再試")
            b = self._new_broker(main)
            try:
                b.connect()
            except Exception as exc:  # noqa: BLE001
                self._failed_at = now
                log.warning("日誌行情連線失敗：%s", exc)
                raise JournalError("行情連線失敗，一分鐘後會再試") from exc
            self._own, self._own_at, self._failed_at = b, now, None
            log.info("日誌使用自己的行情連線")
            return b

    def _contract(self, b, code: str) -> Any:
        if code not in FUTURES:
            return b._resolve(code)
        for c in getattr(b.api.Contracts.Futures, code):
            if c.code == f"{code}R1":                 # 近月
                return c
        raise JournalError(f"找不到{FUTURES[code][0]}近月合約")

    def info(self, code: str) -> Info:
        if code in FUTURES:
            name, mult = FUTURES[code]
            return Info(code, name, "future", mult)
        try:
            s = self._broker().contract(code)
        except BrokerError as exc:
            raise JournalError(str(exc)) from exc
        return Info(code, s.name, "stock", 1000, s.day_trade)

    def quotes(self, codes: List[str]) -> Dict[str, QuoteNow]:
        b = self._broker()
        try:
            wanted = [(c, self._contract(b, c)) for c in codes]
            b._query_rl.acquire()
            snaps = b.api.snapshots([x for _, x in wanted], timeout=5000)
        except (JournalError, BrokerError):
            raise
        except Exception as exc:  # noqa: BLE001 -- 券商錯誤轉成看得懂的訊息
            if b is self._own:                        # 自己的連線可能過期了，下次重新登入
                with self._lock:
                    self._drop_own()
                    self._failed_at = self.trader.clock.now()
            raise JournalError(f"查詢報價失敗：{exc}") from exc
        back = {x.code: c for c, x in wanted}
        out = {}
        for s in snaps or []:
            code = back.get(s.code)
            if code is None:
                continue
            ts = datetime(1970, 1, 1) + timedelta(microseconds=int(s.ts) // 1000)   # 台北時間當成 UTC 編碼
            out[code] = QuoteNow(code, float(s.buy_price or 0), float(s.sell_price or 0), float(s.close or 0), ts)
        return out

    def day_close(self, code: str, day: date) -> Optional[float]:
        try:
            b = self._broker(any_time=True)           # 收盤後補結，不限開盤時段
            b._query_rl.acquire()
            kb = dict(b.api.kbars(self._contract(b, code), start=day.isoformat(), end=day.isoformat()))
        except Exception:  # noqa: BLE001 -- 之後會再試
            return None
        end = time(13, 30) if code not in FUTURES else time(13, 45)
        price = None
        for i, ts in enumerate(kb.get("ts") or []):
            t = datetime(1970, 1, 1) + timedelta(microseconds=int(ts) // 1000)
            if t.date() == day and time(8, 45) < t.time() <= end:
                price = float(kb["Close"][i])
        return price
