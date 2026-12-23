"""每日作業時間軸。依時間判斷目前階段，階段決定系統能做什麼。"""
from __future__ import annotations

from datetime import datetime, time
from enum import Enum
from typing import List, Tuple

from ..config import ScheduleConfig


class Phase(str, Enum):
    CLOSED = "closed"                  # 非交易時段
    PREOPEN = "preopen"                # 07:30 啟動檢查
    SUBSCRIBE = "subscribe"            # 08:30 訂閱報價
    FUTURES_OPEN = "futures_open"      # 08:45 盤前試撮觀察（不開倉）
    STOCK_OPEN = "stock_open"          # 09:00 現貨開盤觀察（不開倉）
    TRADING = "trading"                # 09:05 正常交易
    EXIT_ONLY = "exit_only"            # 13:00 只出不進
    FLATTEN_1 = "flatten_1"            # 13:20 強制平倉第一段：對手價限價
    FLATTEN_2 = "flatten_2"            # 13:23 第二段：更積極的價格
    FLATTEN_3 = "flatten_3"            # 13:25 第三段：市價／範圍市價
    VERIFY = "verify"                  # 13:30 確認歸零
    POST = "post"                      # 13:45 盤後結算

    @property
    def label(self) -> str:
        return _LABELS[self]

    @property
    def allows_entry(self) -> bool:
        return self is Phase.TRADING

    @property
    def is_market_hours(self) -> bool:
        return self in (Phase.FUTURES_OPEN, Phase.STOCK_OPEN, Phase.TRADING, Phase.EXIT_ONLY,
                        Phase.FLATTEN_1, Phase.FLATTEN_2, Phase.FLATTEN_3, Phase.VERIFY)

    @property
    def is_flatten(self) -> bool:
        return self in (Phase.FLATTEN_1, Phase.FLATTEN_2, Phase.FLATTEN_3)


_LABELS = {
    Phase.CLOSED: "休市", Phase.PREOPEN: "啟動檢查", Phase.SUBSCRIBE: "訂閱報價",
    Phase.FUTURES_OPEN: "盤前觀察", Phase.STOCK_OPEN: "開盤觀察", Phase.TRADING: "正常交易",
    Phase.EXIT_ONLY: "只出不進", Phase.FLATTEN_1: "強制平倉第一段", Phase.FLATTEN_2: "強制平倉第二段",
    Phase.FLATTEN_3: "強制平倉第三段", Phase.VERIFY: "確認歸零", Phase.POST: "盤後結算",
}


def _t(s: str) -> time:
    h, m = s.split(":")
    return time(int(h), int(m))


class SessionSchedule:
    def __init__(self, cfg: ScheduleConfig):
        self.cfg = cfg
        self.boundaries: List[Tuple[time, Phase]] = [
            (_t(cfg.preopen), Phase.PREOPEN),
            (_t(cfg.subscribe), Phase.SUBSCRIBE),
            (_t(cfg.futures_open), Phase.FUTURES_OPEN),
            (_t(cfg.stock_open), Phase.STOCK_OPEN),
            (_t(cfg.trading_start), Phase.TRADING),
            (_t(cfg.exit_only), Phase.EXIT_ONLY),
            (_t(cfg.flatten_1), Phase.FLATTEN_1),
            (_t(cfg.flatten_2), Phase.FLATTEN_2),
            (_t(cfg.flatten_3), Phase.FLATTEN_3),
            (_t(cfg.verify), Phase.VERIFY),
            (_t(cfg.post), Phase.POST),
            (_t(cfg.closed), Phase.CLOSED),
        ]
        times = [b[0] for b in self.boundaries]
        if times != sorted(times):
            raise ValueError("schedule 的時間必須由早到晚排列")

    def phase_at(self, now: datetime) -> Phase:
        t = now.time()
        current = Phase.CLOSED
        for start, phase in self.boundaries:
            if t >= start:
                current = phase
        return current

    def boundary_times(self, day) -> List[datetime]:
        return [datetime.combine(day, t) for t, _ in self.boundaries]

    def time_of(self, phase: Phase) -> time:
        for t, p in self.boundaries:
            if p is phase:
                return t
        raise KeyError(phase)
