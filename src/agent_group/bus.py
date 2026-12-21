"""Async in-process event bus for SSE real-time updates."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from typing import Any, AsyncIterator

from .vault import fail_closed_redact


@dataclass(slots=True)
class BusEvent:
    event: str
    data: dict[str, Any]
    group_id: str | None = None

    def to_sse(self) -> str:
        payload = json.dumps(self.data, ensure_ascii=False)
        return f"event: {self.event}\ndata: {payload}\n\n"


class EventBus:
    """Broadcasts structured events to SSE subscribers."""

    def __init__(self) -> None:
        self._subscribers: dict[asyncio.Queue[BusEvent], str | None] = {}
        self._lock = asyncio.Lock()
        self._redactor = None

    def set_redactor(self, redactor: Any = None) -> None:
        """Install a callable(obj) -> obj applied to every published event payload."""
        self._redactor = redactor

    async def publish(self, event: str, data: dict[str, Any], group_id: str | None = None) -> None:
        if self._redactor is not None:
            try:
                data = self._redactor(data)
            except Exception:
                # Fail closed: never broadcast raw content when redaction fails.
                data = fail_closed_redact(data)
        evt = BusEvent(event=event, data=data, group_id=group_id)
        async with self._lock:
            targets = list(self._subscribers.items())
        for queue, filter_gid in targets:
            if filter_gid is not None and group_id is not None and filter_gid != group_id:
                continue
            try:
                queue.put_nowait(evt)
            except asyncio.QueueFull:
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
                try:
                    queue.put_nowait(evt)
                except asyncio.QueueFull:
                    pass

    async def subscribe(self, group_id: str | None = None) -> AsyncIterator[BusEvent]:
        queue: asyncio.Queue[BusEvent] = asyncio.Queue(maxsize=256)
        async with self._lock:
            self._subscribers[queue] = group_id
        try:
            while True:
                yield await queue.get()
        finally:
            async with self._lock:
                self._subscribers.pop(queue, None)
