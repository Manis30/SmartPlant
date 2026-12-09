from __future__ import annotations

import asyncio
import json
from typing import Any

from app.core.time_utils import utcnow


class LiveEventBus:
    """In-process SSE fan-out broadcaster for synthetic live plant updates."""

    def __init__(self) -> None:
        self._subscribers: set[asyncio.Queue[str]] = set()
        self._loop: asyncio.AbstractEventLoop | None = None

    def register_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def subscribe(self) -> asyncio.Queue[str]:
        q: asyncio.Queue[str] = asyncio.Queue(maxsize=200)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[str]) -> None:
        self._subscribers.discard(q)

    def publish(self, event_type: str, data: dict[str, Any]) -> None:
        payload = json.dumps(
            {
                "type": event_type,
                "ts_utc": utcnow().isoformat(),
                "data": data,
            },
            default=str,
        )
        message = f"event: {event_type}\ndata: {payload}\n\n"
        for q in list(self._subscribers):
            if self._loop and self._loop.is_running():
                self._loop.call_soon_threadsafe(self._put_nowait, q, message)
            else:
                self._put_nowait(q, message)

    @staticmethod
    def _put_nowait(q: asyncio.Queue[str], message: str) -> None:
        if q.full():
            try:
                q.get_nowait()
            except asyncio.QueueEmpty:
                pass
        try:
            q.put_nowait(message)
        except asyncio.QueueFull:
            pass


live_bus = LiveEventBus()
