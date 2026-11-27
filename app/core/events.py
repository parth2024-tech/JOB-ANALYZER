"""In-process asynchronous pub/sub EventBus bridging outbox relay and WebSocket clients."""
from __future__ import annotations

import asyncio
from collections import defaultdict
from typing import Any, Awaitable, Callable

EventHandler = Callable[[str, dict[str, Any]], Awaitable[None]]


class EventBus:
    """Lightweight async event bus for unified-process real-time broadcasting."""

    def __init__(self):
        self._subscribers: dict[str, list[EventHandler]] = defaultdict(list)

    def subscribe(self, event_type: str, handler: EventHandler) -> None:
        self._subscribers[event_type].append(handler)

    def subscribe_all(self, handler: EventHandler) -> None:
        self._subscribers["*"].append(handler)

    async def publish(self, event_type: str, payload: dict[str, Any]) -> None:
        handlers = list(self._subscribers.get(event_type, [])) + list(self._subscribers.get("*", []))
        if not handlers:
            return
        results = await asyncio.gather(
            *(h(event_type, payload) for h in handlers),
            return_exceptions=True,
        )
        for res in results:
            if isinstance(res, Exception):
                # Avoid failing publisher when an individual listener fails
                pass
