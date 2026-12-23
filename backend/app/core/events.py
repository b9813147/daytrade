"""事件中心：所有模組把事件送到這裡，再推播給 WebSocket 與最新事件列表。"""
from __future__ import annotations

import asyncio
import itertools
from collections import deque
from typing import Any, Deque, Dict, List, Optional, Set

from .clock import Clock


class EventBus:
    def __init__(self, clock: Clock, history: int = 300):
        self._clock = clock
        self._seq = itertools.count(1)
        self._history: Deque[Dict[str, Any]] = deque(maxlen=history)
        self._subscribers: Set[asyncio.Queue] = set()

    def publish(self, kind: str, data: Optional[Dict[str, Any]] = None, *, level: str = "info",
                message: str = "", keep: bool = True) -> Dict[str, Any]:
        event = {
            "seq": next(self._seq),
            "ts": self._clock.now().isoformat(timespec="seconds"),
            "kind": kind,
            "level": level,
            "message": message,
            "data": data or {},
        }
        if keep:
            self._history.append(event)
        for q in list(self._subscribers):
            try:
                q.put_nowait(event)
            except asyncio.QueueFull:
                # 前端太慢就丟掉最舊的，不要卡住交易流程
                try:
                    q.get_nowait()
                    q.put_nowait(event)
                except Exception:  # noqa: BLE001
                    pass
        return event

    def recent(self, limit: int = 50, kinds: Optional[List[str]] = None) -> List[Dict[str, Any]]:
        items = [e for e in self._history if not kinds or e["kind"] in kinds]
        return items[-limit:][::-1]

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=500)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subscribers.discard(q)
