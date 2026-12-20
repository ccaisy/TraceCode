"""Scripted LLM for offline tests: no network, no tokens."""

from __future__ import annotations

import itertools
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ...application.ports import ModelCompleted, ModelEvent, ModelRequest, ModelResponse
from ...domain import Message, StopReason, TextBlock, TextDelta, ToolCallBlock, Usage

PROVIDER = "fake"


@dataclass(frozen=True)
class Fail:
    """Script step that streams `partial_text` and then raises `error`."""

    error: BaseException
    partial_text: str = ""


@dataclass(frozen=True)
class Slow:
    """Wrap a step so it takes `total_s` on the FakeLLM's clock, with the first
    delta after `ttft_s`. Needs `FakeLLM(clock=ManualClock())`."""

    step: ModelResponse | Fail | Callable[[ModelRequest], ModelResponse]
    ttft_s: float = 0.0
    total_s: float = 0.0


Step = ModelResponse | Fail | Slow | Callable[[ModelRequest], ModelResponse]


class ManualClock:
    """A ClockPort for tests: time only moves when `advance` is called."""

    def __init__(self, start: float = 1000.0, epoch: float = 1_790_000_000.0) -> None:
        self._now = start
        self._epoch_offset = epoch - start

    def monotonic(self) -> float:
        return self._now

    def wall(self) -> float:
        return self._now + self._epoch_offset

    def advance(self, seconds: float) -> None:
        self._now += seconds

    async def sleep(self, seconds: float) -> None:
        """Drop-in for AgentLoop(sleep=...): waiting advances the clock."""
        self.advance(seconds)

_ids = itertools.count(1)


def reply(text: str, stop: StopReason = StopReason.END_TURN) -> ModelResponse:
    return ModelResponse(
        message=Message(role="assistant", blocks=(TextBlock(text),), origin=PROVIDER),
        stop_reason=stop,
        usage=Usage(10, 5),
    )


def call_tools(*calls: tuple[str, Mapping[str, Any] | None], text: str = "") -> ModelResponse:
    blocks: list[Any] = [TextBlock(text)] if text else []
    for name, inp in calls:
        blocks.append(ToolCallBlock(id=f"call_{next(_ids)}", name=name, input=inp))
    return ModelResponse(
        message=Message(role="assistant", blocks=tuple(blocks), origin=PROVIDER),
        stop_reason=StopReason.TOOL_USE,
        usage=Usage(10, 5),
    )


class FakeLLM:
    name = PROVIDER
    model = "fake-model"

    def __init__(self, script: Sequence[Step], clock: ManualClock | None = None) -> None:
        self._script = list(script)
        self.requests: list[ModelRequest] = []
        self.clock = clock

    async def stream(self, request: ModelRequest) -> AsyncIterator[ModelEvent]:
        self.requests.append(request)
        if not self._script:
            raise AssertionError("FakeLLM script exhausted")
        step = self._script.pop(0)
        ttft_s = total_s = 0.0
        if isinstance(step, Slow):
            step, ttft_s, total_s = step.step, step.ttft_s, step.total_s
        if isinstance(step, Fail):
            if step.partial_text:
                self._advance(ttft_s)
                yield TextDelta(step.partial_text)
                total_s -= ttft_s
            self._advance(total_s)
            raise step.error
        response = step(request) if callable(step) else step
        if response.message.text:
            self._advance(ttft_s)
            yield TextDelta(response.message.text)
            total_s -= ttft_s
        self._advance(total_s)
        yield ModelCompleted(response)

    def _advance(self, seconds: float) -> None:
        if self.clock is not None and seconds:
            self.clock.advance(seconds)


class LoadTestLLM:
    """A model with real-time latency for load tests (phase 5d.1): no network, no tokens.

    Waits `ttft_s`, then streams `reply_tokens` words at `tokens_per_s`. A prompt
    containing "[tool]" first gets a `read_file` call (read-only, so no approval)
    on `tool_path`, then the reply - a turn with a tool round trip. Usage is
    estimated from the request size, so traces and cost reports have numbers."""

    name = PROVIDER
    model = "loadtest"

    def __init__(
        self, ttft_s: float = 0.3, tokens_per_s: float = 50.0, reply_tokens: int = 60,
        tool_path: str = "README.md", sleep: Callable[[float], Any] | None = None,
    ) -> None:
        import asyncio

        self.ttft_s = ttft_s
        self.tokens_per_s = tokens_per_s
        self.reply_tokens = reply_tokens
        self.tool_path = tool_path
        self._sleep = sleep or asyncio.sleep
        self.calls = 0

    async def stream(self, request: ModelRequest) -> AsyncIterator[ModelEvent]:
        self.calls += 1
        last = request.messages[-1] if request.messages else None
        prompt = next((m.text for m in reversed(request.messages) if m.role == "user" and m.text), "")
        input_tokens = (len(request.system) + sum(len(m.text) + 200 * len(m.blocks) for m in request.messages)) // 4
        await self._sleep(self.ttft_s)
        if "[tool]" in prompt and last is not None and not last.tool_results:
            block = ToolCallBlock(id=f"call_{next(_ids)}", name="read_file", input={"path": self.tool_path})
            message = Message(role="assistant", blocks=(block,), origin=PROVIDER)
            yield ModelCompleted(ModelResponse(message, StopReason.TOOL_USE, Usage(input_tokens, 20), model=self.model))
            return
        words: list[str] = []
        gap = 1.0 / self.tokens_per_s if self.tokens_per_s > 0 else 0.0
        for i in range(self.reply_tokens):
            word = f"w{i} "
            words.append(word)
            yield TextDelta(word)
            if gap:
                await self._sleep(gap)
        message = Message(role="assistant", blocks=(TextBlock("".join(words)),), origin=PROVIDER)
        yield ModelCompleted(ModelResponse(message, StopReason.END_TURN, Usage(input_tokens, self.reply_tokens),
                                           model=self.model))
