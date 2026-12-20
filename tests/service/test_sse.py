"""EventStream: serialization and frame batching."""

from __future__ import annotations

import asyncio

from tracecode.adapters.http.sse import EventStream, event_name, to_jsonable
from tracecode.domain import (
    ApprovalRequested,
    TextDelta,
    ToolCall,
    ToolCallFinished,
    ToolOutput,
    TurnFinished,
    TurnOutcome,
    Usage,
)


def test_events_serialize_generically():
    call = ToolCall("c1", "read_file", {"path": "a"})
    assert event_name(ToolCallFinished(call, ToolOutput("x"))) == "tool_call_finished"
    data = to_jsonable(TurnFinished(TurnOutcome.DONE, 2, Usage(10, 5), latency_ms=1.23456))
    assert data["outcome"] == "done" and data["usage"]["input_tokens"] == 10 and data["latency_ms"] == 1.235


async def drain(stream: EventStream) -> list[str]:
    return [chunk async for chunk in stream.frames()]


async def test_queued_frames_go_out_as_one_chunk_and_approval_requested_is_skipped():
    stream = EventStream()
    for i in range(5):
        stream.publish(TextDelta(str(i)))
    stream.publish(ApprovalRequested(ToolCall("c", "x", {})))
    stream.close()
    chunks = await drain(stream)
    assert len(chunks) == 1 and stream.chunks == 1
    assert chunks[0].count("event: text_delta") == 5 and "approval" not in chunks[0]
    assert "id: 5\n" in chunks[0]


async def test_without_a_backlog_each_frame_is_written_at_once():
    stream = EventStream()
    got: list[str] = []

    async def reader():
        async for chunk in stream.frames():
            got.append(chunk)

    task = asyncio.create_task(reader())
    for i in range(3):
        stream.publish(TextDelta(str(i)))
        await asyncio.sleep(0.01)
    stream.close()
    await task
    assert len(got) == 3


async def test_coalescing_window_merges_frames_that_arrive_shortly_after():
    stream = EventStream(coalesce_s=0.05)
    got: list[str] = []

    async def reader():
        async for chunk in stream.frames():
            got.append(chunk)

    task = asyncio.create_task(reader())
    await asyncio.sleep(0)  # the reader is waiting on an empty queue
    for i in range(3):
        stream.publish(TextDelta(str(i)))
        await asyncio.sleep(0.005)
    stream.close()
    await task
    assert len(got) == 1 and got[0].count("text_delta") == 3


async def test_heartbeat_comment_while_idle():
    stream = EventStream(heartbeat_s=0.01)
    it = stream.frames()
    assert await it.__anext__() == ": keep-alive\n\n"
    stream.close()
    assert [c async for c in it] == []
