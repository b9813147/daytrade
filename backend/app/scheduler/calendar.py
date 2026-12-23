"""交易日曆。週末一律休市；國定假日、颱風停市從 config/holidays.csv 讀取。

補班日（週六上班）股市不交易，所以只要列「平日休市」的日子即可。
每年年底請依期交所／證交所公告更新 holidays.csv。
"""
from __future__ import annotations

import csv
from datetime import date, timedelta
from pathlib import Path
from typing import Dict, Iterable, Optional, Set


class TradingCalendar:
    def __init__(self, holidays: Optional[Dict[date, str]] = None):
        self.holidays: Dict[date, str] = dict(holidays or {})

    @classmethod
    def from_csv(cls, path: Path) -> "TradingCalendar":
        holidays: Dict[date, str] = {}
        path = Path(path)
        if path.exists():
            with path.open(encoding="utf-8") as fh:
                rows = (line for line in fh if line.strip() and not line.lstrip().startswith("#"))
                for row in csv.DictReader(rows):
                    holidays[date.fromisoformat(row["date"].strip())] = (row.get("name") or "").strip()
        return cls(holidays)

    def add_closure(self, day: date, name: str) -> None:
        """臨時休市（例如颱風停市）。"""
        self.holidays[day] = name

    def is_trading_day(self, day: date) -> bool:
        return day.weekday() < 5 and day not in self.holidays

    def reason_closed(self, day: date) -> str:
        if day.weekday() >= 5:
            return "週末"
        return self.holidays.get(day, "")

    def covers_year(self, year: int) -> bool:
        return any(d.year == year for d in self.holidays)

    def next_trading_day(self, day: date) -> date:
        d = day + timedelta(days=1)
        while not self.is_trading_day(d):
            d += timedelta(days=1)
        return d

    def trading_days(self, start: date, end: date) -> Iterable[date]:
        d = start
        while d <= end:
            if self.is_trading_day(d):
                yield d
            d += timedelta(days=1)

    def years(self) -> Set[int]:
        return {d.year for d in self.holidays}
