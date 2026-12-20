"""Context compaction (phase 4).

Storage stays append-only: compaction appends a `Checkpoint` (summary + cut
index) to the session, and `ContextBuilder` sends "summary + messages after the
cut" from then on. The full history is still on disk for replay and audit.

The agent loop decides *when* (estimated prompt size over a share of the window,
or the provider rejected the prompt as too long); `Compactor` decides *where to
cut* and *how to summarize*:

- where: the most recent messages that fit in `keep_recent` x window stay verbatim,
  cut at a point where the kept part is still a valid conversation (never between
  a tool call and its result);
- how ("prefix" mode): the same system prompt, tools and messages as the request
  that was about to go out, plus an instruction appended to the last user
  message, so the summary call itself reuses the cached prefix;
- if that request would not fit the window ("transcript" mode): the part being
  folded is rendered as plain text with tool outputs clipped, and summarized
  with a small dedicated prompt and no tools.

The summary is structured (goal / completed / key files / open issues / next
steps). The latest user request (verbatim) and the current plan are appended
mechanically, since those must survive any number of compactions unchanged.
"""

from __future__ import annotations

import asyncio
import json
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from ..domain import (
    Message,
    RetryPolicy,
    Session,
    TextBlock,
    ToolCallBlock,
    ToolResultBlock,
    Usage,
    is_finished,
    latest_plan,
    render_plan,
)
from .context import (
    estimate_message_tokens,
    estimate_request_tokens,
    estimate_tokens,
    format_summary,
    system_reminder,
)
from .ports import LLMError, LLMPort, ModelCompleted, ModelRequest, ModelResponse

SUMMARY_INSTRUCTION = """\
The conversation above is about to be compacted: everything before this point will be \
replaced by your summary, and the summary is all that will be left of it. Do not call any \
tools now. Write the summary in exactly these sections:

## Goal
What the user asked for, with every explicit requirement and constraint (exact names, \
paths, numbers, formats, things not to do).
## Completed
What has been done so far and what was verified (tests run, results).
## Key files
Each relevant path with one line on what it holds or what was changed in it.
## Open issues
Errors not yet resolved, failed approaches to avoid, open questions.
## Next steps
The concrete next actions, in order.

Be specific and concise (at most about {words} words). Keep exact identifiers, commands, \
error messages and values that will matter later; leave out pleasantries and anything \
already finished that will not matter again. If an earlier <compacted-context> summary is \
present, fold it in: the new summary replaces it."""

TRANSCRIPT_SYSTEM = """\
You summarize the working transcript of a coding agent so the agent can continue the task \
from your summary alone. Be accurate and specific; never invent progress that the \
transcript does not show."""

_CLIP_STEPS = (2000, 600, 200)  # per tool result in transcript mode, tried in order
_REQUEST_CHARS = 3000  # verbatim latest request kept in the summary


@dataclass(frozen=True, slots=True)
class CompactionConfig:
    threshold: float = 0.75  # compact when the next request is estimated above this share of the window
    keep_recent: float = 0.15  # share of the window kept verbatim after the cut
    keep_recent_tokens: int = 8_000  # used instead when the window is unknown (manual /compact)
    summary_words: int = 600
    summary_reserve_tokens: int = 4_000  # room left for the instruction and the summary itself
    transcript_share: float = 0.5  # transcript-mode input budget, as a share of the window


@dataclass(frozen=True, slots=True)
class Compaction:
    summary: str  # what goes into the checkpoint
    upto: int
    summarized: int  # messages newly folded in
    kept: int  # messages kept verbatim
    mode: str  # prefix | transcript
    model: str
    usage: Usage


class CompactionError(RuntimeError):
    def __init__(self, message: str, usage: Usage = Usage()) -> None:  # noqa: B008 - immutable default
        super().__init__(message)
        self.usage = usage


def choose_cut(session: Session, keep_tokens: int) -> int | None:
    """Smallest valid cut after the current checkpoint whose kept tail fits `keep_tokens`.
    None when nothing new could be folded in (no progress possible)."""
    messages = session.messages
    start = session.checkpoint.upto if session.checkpoint else 0
    best: int | None = None
    tail = 0
    for i in range(len(messages), start, -1):
        if i < len(messages):
            tail += estimate_message_tokens(messages[i])
            if tail > keep_tokens:
                break
        if session.can_cut_at(i):
            best = i
    return best


def _clip(text: str, limit: int) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    half = limit // 2
    return f"{text[:half]}\n...[{len(text) - limit} chars omitted]...\n{text[-half:]}"


def render_transcript(session: Session, upto: int, result_chars: int) -> str:
    """The part being folded in, as plain text: the previous summary, then each message."""
    lines: list[str] = []
    previous = session.checkpoint
    if previous is not None:
        lines.append(format_summary(previous))
    start = previous.upto if previous else 0
    for m in session.messages[start:upto]:
        for b in m.blocks:
            if isinstance(b, TextBlock) and b.text.strip():
                who = "USER" if m.role == "user" else "ASSISTANT"
                lines.append(f"{who}: {_clip(b.text, 4 * result_chars)}")
            elif isinstance(b, ToolCallBlock):
                args = json.dumps(dict(b.input), ensure_ascii=False) if b.input is not None else b.parse_error
                lines.append(f"ASSISTANT called {b.name} [{b.id}]: {_clip(str(args), 600)}")
            elif isinstance(b, ToolResultBlock):
                status = " (error)" if b.is_error else ""
                lines.append(f"TOOL RESULT [{b.call_id}]{status}: {_clip(b.content, result_chars)}")
    return "\n\n".join(lines)


def _latest_request(session: Session, upto: int) -> str:
    """The user's own words of the last prompt that is being folded in, if any."""
    for m in reversed(session.messages[:upto]):
        if m.role == "user" and not m.tool_results:
            own = next((b.text for b in m.blocks if isinstance(b, TextBlock)), "")
            return own.strip()
    return ""


def finalize_summary(text: str, session: Session, upto: int) -> str:
    parts = [text.strip()]
    request = _latest_request(session, upto)
    if request:
        if len(request) > _REQUEST_CHARS:
            request = request[:_REQUEST_CHARS] + " ...[truncated]"
        quoted = "\n".join(f"> {line}" for line in request.splitlines())
        parts.append(f"## Latest user request (verbatim)\n{quoted}")
    state = latest_plan(session.messages)
    if state is not None and not is_finished(state.plan):
        parts.append(f"## Plan (todo_write, as last written)\n{render_plan(state.plan)}")
    return "\n\n".join(parts)


class Compactor:
    def __init__(self, llm: LLMPort, config: CompactionConfig | None = None) -> None:
        self.llm = llm
        self.config = config or CompactionConfig()

    def keep_tokens(self, window: int | None) -> int:
        return int(window * self.config.keep_recent) if window else self.config.keep_recent_tokens

    async def compact(
        self,
        session: Session,
        request: ModelRequest,
        upto: int,
        window: int | None,
        *,
        retry: RetryPolicy | None = None,
        sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
        rng: Callable[[], float] = random.random,
    ) -> Compaction:
        """Summarize so that a checkpoint can be put at `upto`. Raises CompactionError
        (or LLMError) on failure; the session is never modified here."""
        retry = retry or RetryPolicy()
        start = session.checkpoint.upto if session.checkpoint else 0
        mode = "prefix"
        prefix = self._prefix_request(request)
        if window and estimate_request_tokens(prefix) + self.config.summary_reserve_tokens > window:
            mode = "transcript"
        response: ModelResponse | None = None
        if mode == "prefix":
            try:
                response = await self._complete(prefix, retry, sleep, rng)
            except LLMError as exc:
                if not exc.context_overflow:
                    raise
                mode = "transcript"  # the estimate was too optimistic
        if response is None:
            response = await self._complete(self._transcript_request(session, upto, window), retry, sleep, rng)
        usage = response.usage
        text = response.message.text.strip()
        if not text:
            raise CompactionError("the model returned an empty summary", usage)
        return Compaction(
            summary=finalize_summary(text, session, upto),
            upto=upto,
            summarized=upto - start,
            kept=len(session) - upto,
            mode=mode,
            model=response.model or self.llm.model,
            usage=usage,
        )

    # ------------------------------------------------------------ requests

    def _prefix_request(self, request: ModelRequest) -> ModelRequest:
        instruction = TextBlock(system_reminder(SUMMARY_INSTRUCTION.format(words=self.config.summary_words)))
        messages = list(request.messages)
        if messages and messages[-1].role == "user":
            last = messages[-1]
            messages[-1] = Message("user", (*last.blocks, instruction), origin=last.origin)
        else:
            messages.append(Message("user", (instruction,)))
        return ModelRequest(system=request.system, messages=tuple(messages), tools=request.tools)

    def _transcript_request(self, session: Session, upto: int, window: int | None) -> ModelRequest:
        budget = int(window * self.config.transcript_share) if window else None
        transcript = ""
        for clip in _CLIP_STEPS:
            transcript = render_transcript(session, upto, clip)
            if budget is None or estimate_tokens(transcript) <= budget:
                break
        else:
            assert budget is not None
            # Still too long: keep the beginning (the task) and the end (the latest state).
            keep = max(1000, budget * 3)  # characters, ~3 per token on mixed text
            transcript = f"{transcript[:keep // 3]}\n\n...[middle of the transcript omitted]...\n\n" \
                         f"{transcript[-(keep - keep // 3):]}"
        instruction = SUMMARY_INSTRUCTION.format(words=self.config.summary_words).replace(
            "The conversation above", "The transcript above")
        text = f"<transcript>\n{transcript}\n</transcript>\n\n{instruction}"
        return ModelRequest(system=TRANSCRIPT_SYSTEM, messages=(Message.user_text(text),), tools=())

    async def _complete(
        self, request: ModelRequest, retry: RetryPolicy, sleep: Callable[[float], Awaitable[object]],
        rng: Callable[[], float],
    ) -> ModelResponse:
        attempt = 0
        while True:
            try:
                final: ModelResponse | None = None
                async for event in self.llm.stream(request):
                    if isinstance(event, ModelCompleted):
                        final = event.response
                if final is None:
                    raise CompactionError(f"LLM adapter '{self.llm.name}' ended without ModelCompleted")
                return final
            except LLMError as exc:
                if not exc.retryable or attempt >= retry.max_retries:
                    raise
                attempt += 1
                await sleep(retry.delay(attempt, exc.retry_after, rng()))
