from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any


@dataclass
class _RunChannel:
    events: list[dict[str, Any]] = field(default_factory=list)
    condition: asyncio.Condition = field(default_factory=asyncio.Condition)
    closed: bool = False
    task: asyncio.Task[Any] | None = None
    exclusive_key: str | None = None
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)


class RunEventBus:
    """In-memory per-run SSE event buffer with full replay from index 0 and task cancellation."""

    def __init__(self, max_retained_runs: int = 50) -> None:
        self._channels: OrderedDict[str, _RunChannel] = OrderedDict()
        self._max_retained_runs = max_retained_runs

    def create_channel(self, run_id: str) -> asyncio.Event:
        if run_id in self._channels:
            return self._channels[run_id].cancel_event
        channel = _RunChannel()
        self._channels[run_id] = channel
        self._evict_old_channels()
        return channel.cancel_event

    def _evict_old_channels(self) -> None:
        while len(self._channels) > self._max_retained_runs:
            oldest_id, oldest = next(iter(self._channels.items()))
            if not oldest.closed:
                break
            self._channels.pop(oldest_id, None)

    def has_channel(self, run_id: str) -> bool:
        return run_id in self._channels

    def get_cancel_event(self, run_id: str) -> asyncio.Event:
        if run_id not in self._channels:
            return self.create_channel(run_id)
        return self._channels[run_id].cancel_event

    def register_task(
        self,
        run_id: str,
        task: asyncio.Task[Any],
        *,
        exclusive_key: str | None = None,
    ) -> None:
        if run_id not in self._channels:
            self.create_channel(run_id)
        channel = self._channels[run_id]
        channel.task = task
        channel.exclusive_key = exclusive_key

    def active_task_count(self) -> int:
        return sum(
            1 for ch in self._channels.values() if ch.task is not None and not ch.task.done()
        )

    def has_active_exclusive(self, key: str) -> bool:
        return any(
            ch.exclusive_key == key and ch.task is not None and not ch.task.done()
            for ch in self._channels.values()
        )

    async def emit(self, run_id: str, event_type: str, payload: dict[str, Any]) -> None:
        if run_id not in self._channels:
            self.create_channel(run_id)
        channel = self._channels[run_id]
        event = {
            "seq": len(channel.events),
            "type": event_type,
            "payload": payload,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        async with channel.condition:
            channel.events.append(event)
            channel.condition.notify_all()

    async def close(self, run_id: str) -> None:
        channel = self._channels.get(run_id)
        if channel is None:
            return
        async with channel.condition:
            channel.closed = True
            channel.condition.notify_all()

    async def cancel(self, run_id: str) -> bool:
        channel = self._channels.get(run_id)
        if channel is None:
            return False
        channel.cancel_event.set()
        task = channel.task
        if task is not None and not task.done():
            task.cancel()
            return True
        return not channel.closed

    async def cancel_all(self) -> None:
        tasks: list[asyncio.Task[Any]] = []
        for channel in self._channels.values():
            channel.cancel_event.set()
            if channel.task is not None and not channel.task.done():
                channel.task.cancel()
                tasks.append(channel.task)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def subscribe(self, run_id: str) -> AsyncIterator[dict[str, Any]]:
        channel = self._channels.get(run_id)
        if channel is None:
            return

        cursor = 0
        while True:
            async with channel.condition:
                while cursor >= len(channel.events) and not channel.closed:
                    await channel.condition.wait()
                batch = channel.events[cursor:]
                cursor = len(channel.events)
                is_done = channel.closed

            for event in batch:
                yield event

            if is_done:
                break
