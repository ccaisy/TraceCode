"""Domain events -> Server-Sent Events.

`EventStream` is the turn's `EventSinkPort`: the loop publishes synchronously,
events go onto an unbounded queue, and the response generator drains it. Each
frame is `id: <seq>`, `event: <snake_case class name>`, `data: <json>`. The
serialization (and which events are forwarded, including the flat
`subagent_event` frame) lives in `adapters/wire.py`, shared with the stdio
adapter; a new domain event needs no change here.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

from ...domain import DomainEvent
from ..wire import event_frame, event_name, subagent_frame, to_jsonable

__all__ = ["EventStream", "event_name", "frame", "subagent_frame", "to_jsonable"]

_END = object()


def frame(name: str, data: Any, seq: int | None = None) -> str:
    body = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    head = f"id: {seq}\n" if seq is not None else ""
    return f"{head}event: {name}\ndata: {body}\n\n"


class EventStream:
    """EventSinkPort feeding one SSE response.

    `frames()` yields every frame already queued as one chunk, so one ASGI send
    (and one socket write) carries many deltas when the server is busy, and still
    one frame per write when it is idle: batching costs no latency. With
    `coalesce_s` > 0 it also waits that long after the first frame of a chunk to
    collect more (fewer writes at low load too, at most that much extra latency).
    Measured in docs/reports/load.md."""

    def __init__(self, heartbeat_s: float = 15.0, coalesce_s: float = 0.0, max_batch: int = 256) -> None:
        self.heartbeat_s = heartbeat_s
        self.coalesce_s = coalesce_s
        self.max_batch = max_batch
        self._queue: asyncio.Queue[Any] = asyncio.Queue()
        self._seq = 0
        self.closed = False
        self.chunks = 0  # writes handed to the server, for tests and load reports

    def publish(self, event: DomainEvent) -> None:
        forwarded = event_frame(event)
        if forwarded is not None:
            self.send(*forwarded)

    def send(self, name: str, data: Any) -> None:
        if self.closed:
            return
        self._seq += 1
        self._queue.put_nowait(frame(name, data, self._seq))

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            self._queue.put_nowait(_END)

    async def frames(self) -> AsyncIterator[str]:
        """Chunks of frames until `close`; a comment line every `heartbeat_s` of silence
        keeps proxies from timing out while the turn waits on a slow model or an approval."""
        queue = self._queue
        while True:
            if queue.empty():
                try:
                    item = await asyncio.wait_for(queue.get(), self.heartbeat_s)
                except TimeoutError:
                    yield ": keep-alive\n\n"
                    continue
                if item is not _END and self.coalesce_s > 0:
                    await asyncio.sleep(self.coalesce_s)
            else:
                item = queue.get_nowait()
            batch: list[str] = []
            while item is not _END:
                batch.append(item)
                if queue.empty() or len(batch) >= self.max_batch:
                    break
                item = queue.get_nowait()
            if batch:
                self.chunks += 1
                yield "".join(batch)
            if item is _END:
                return
