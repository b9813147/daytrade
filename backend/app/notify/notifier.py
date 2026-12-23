"""通知：分資訊、警告、緊急三級，送到 Telegram 並推到前端。

緊急通知會重複發送，直到你在 App 上按「確認」為止（或達到重送上限）。
沒有設定 Telegram 時只寫日誌與推到前端。
"""
from __future__ import annotations

import itertools
import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Awaitable, Callable, Dict, List, Optional

from ..config import NotifyConfig
from ..core.clock import Clock
from ..core.events import EventBus

log = logging.getLogger(__name__)

INFO, WARNING, URGENT = "info", "warning", "urgent"
_PREFIX = {INFO: "", WARNING: "[警告] ", URGENT: "[緊急] "}

Sender = Callable[[str], Awaitable[None]]


@dataclass
class Alert:
    id: int
    level: str
    text: str
    created_at: datetime
    last_sent: datetime
    sends: int = 1
    acked: bool = False

    def to_dict(self) -> Dict:
        return {"id": self.id, "level": self.level, "text": self.text,
                "created_at": self.created_at.isoformat(timespec="seconds"), "sends": self.sends,
                "acked": self.acked}


def telegram_sender(token: str, chat_id: str) -> Sender:
    import httpx

    url = f"https://api.telegram.org/bot{token}/sendMessage"

    async def send(text: str) -> None:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.post(url, json={"chat_id": chat_id, "text": text})
            if r.status_code != 200:
                try:
                    reason = r.json().get("description", "")
                except ValueError:
                    reason = ""
                hint = "（請先在 Telegram 打開這個 bot 按「開始」，並確認 TELEGRAM_CHAT_ID）" if "chat not found" in reason else ""
                raise RuntimeError(f"Telegram 回應 {r.status_code}：{reason}{hint}")

    return send


class Notifier:
    def __init__(self, clock: Clock, bus: EventBus, cfg: NotifyConfig, sender: Optional[Sender] = None,
                 tag: str = ""):
        self.clock = clock
        self.bus = bus
        self.cfg = cfg
        self.sender = sender
        self.tag = tag                       # 例如「[模擬]」，避免把模擬環境的訊息當真
        self._ids = itertools.count(1)
        self.alerts: Dict[int, Alert] = {}
        self.sent_log: List[str] = []        # 測試用

    async def _deliver(self, text: str) -> None:
        self.sent_log.append(text)
        if self.sender is None:
            return
        try:
            await self.sender(text)
        except Exception:  # noqa: BLE001 -- 通知失敗不能影響交易
            log.warning("通知送出失敗：%s", text[:60], exc_info=True)

    async def send(self, level: str, text: str) -> Optional[int]:
        now = self.clock.now()
        full = f"{self.tag}{_PREFIX.get(level, '')}{text}"
        getattr(log, "warning" if level != INFO else "info")(full)
        alert_id = None
        if level == URGENT:
            alert = Alert(next(self._ids), level, text, now, now)
            self.alerts[alert.id] = alert
            alert_id = alert.id
            full += "\n（請在 App 上按確認，否則會持續通知）"
        self.bus.publish("alert", {"id": alert_id, "text": text}, level=level, message=text)
        await self._deliver(full)
        return alert_id

    async def info(self, text: str) -> None:
        await self.send(INFO, text)

    async def warning(self, text: str) -> None:
        await self.send(WARNING, text)

    async def urgent(self, text: str) -> Optional[int]:
        return await self.send(URGENT, text)

    def ack(self, alert_id: int) -> bool:
        a = self.alerts.get(alert_id)
        if a is None:
            return False
        a.acked = True
        self.bus.publish("alert_ack", {"id": alert_id})
        return True

    def pending(self) -> List[Dict]:
        return [a.to_dict() for a in self.alerts.values() if not a.acked]

    async def tick(self) -> None:
        now = self.clock.now()
        for a in list(self.alerts.values()):
            if a.acked or a.sends >= self.cfg.urgent_max_repeats:
                continue
            if (now - a.last_sent).total_seconds() >= self.cfg.urgent_repeat_seconds:
                a.sends += 1
                a.last_sent = now
                await self._deliver(f"{self.tag}[緊急・第 {a.sends} 次] {a.text}")
