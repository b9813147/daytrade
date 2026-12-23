"""時間來源。實盤用系統時鐘（換算成台北時間），回放與測試用可手動設定的時鐘。"""
from __future__ import annotations

from datetime import datetime, timedelta

try:
    from zoneinfo import ZoneInfo
    _TPE = ZoneInfo("Asia/Taipei")
except Exception:  # noqa: BLE001 -- 沒有時區資料庫時退回 UTC+8
    from datetime import timezone
    _TPE = timezone(timedelta(hours=8))


class Clock:
    def now(self) -> datetime:
        raise NotImplementedError


class SystemClock(Clock):
    """不管主機時區設定為何，一律回傳台北時間（不帶時區）。"""

    def now(self) -> datetime:
        return datetime.now(_TPE).replace(tzinfo=None)


class ManualClock(Clock):
    def __init__(self, start: datetime):
        self._now = start

    def now(self) -> datetime:
        return self._now

    def set(self, ts: datetime) -> None:
        if ts > self._now:
            self._now = ts

    def advance(self, seconds: float) -> None:
        self._now += timedelta(seconds=seconds)
