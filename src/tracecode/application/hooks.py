"""Hook pipeline (phase 4): extension points around the agent loop.

    before_model  the request about to be sent; may return a replacement (not stored)
    before_tool   a validated call with its permission verdict; may block an allowed call
    after_tool    the tool's output; may return a replacement (e.g. a preview + file path)
    turn_end      after a turn returned normally (not on cancel / error); must not block
    drain         finish background work before the process exits

Hooks run in registration order; each sees the previous one's result. A hook
that raises is reported once (Notice) and skipped, so a broken hook degrades a
feature instead of failing the turn. Implementations in this repo:
`ToolOutputOffloader` (after_tool, below), `MemoryCurator` (turn_end + drain) and
the permission audit log (before_tool, `adapters/observability/audit.py`).
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from ..domain import Decision, Notice, Session, ToolCall, ToolOutput, ToolSpec, TurnFinished
from .ports import EventSinkPort, ModelRequest, OutputStorePort


@dataclass(frozen=True, slots=True)
class ToolCheck:
    """What `before_tool` sees: a call that passed validation, and its permission verdict."""

    call: ToolCall
    spec: ToolSpec
    session_id: str
    decision: Decision  # ALLOW or DENY (ASK has already been answered)
    decided_by: str  # auto (effect) | always (session) | rule | user | policy
    rule: str | None = None  # the configured rule that decided, if any


class Hook:
    """Base class: override only the stages you need."""

    async def before_model(self, session: Session, request: ModelRequest, step: int) -> ModelRequest | None:
        return None

    async def before_tool(self, check: ToolCheck) -> str | None:
        """Return a reason to block an allowed call (ignored for denied calls)."""
        return None

    async def after_tool(self, call: ToolCall, spec: ToolSpec, output: ToolOutput) -> ToolOutput | None:
        return None

    async def turn_end(self, session: Session, start_index: int, result: TurnFinished) -> None:
        return None

    async def drain(self) -> None:
        return None


class HookPipeline:
    def __init__(self, hooks: Sequence[Hook], events: EventSinkPort) -> None:
        self.hooks = tuple(hooks)
        self._events = events
        self._reported: set[tuple[int, str]] = set()

    def _failed(self, index: int, stage: str, exc: Exception) -> None:
        if (index, stage) in self._reported:
            return
        self._reported.add((index, stage))
        name = type(self.hooks[index]).__name__
        self._events.publish(Notice(f"hook {name}.{stage} failed (skipped; reported once): "
                                    f"{type(exc).__name__}: {exc}"))

    async def before_model(self, session: Session, request: ModelRequest, step: int) -> ModelRequest:
        for i, hook in enumerate(self.hooks):
            try:
                request = await hook.before_model(session, request, step) or request
            except Exception as exc:
                self._failed(i, "before_model", exc)
        return request

    async def before_tool(self, check: ToolCheck) -> tuple[str, str] | None:
        """(hook name, reason) of the first hook that blocks the call, or None."""
        blocked: tuple[str, str] | None = None
        for i, hook in enumerate(self.hooks):
            try:
                reason = await hook.before_tool(check)
            except Exception as exc:
                self._failed(i, "before_tool", exc)
                continue
            if reason and blocked is None and check.decision is Decision.ALLOW:
                blocked = (type(hook).__name__, reason)
        return blocked

    async def after_tool(self, call: ToolCall, spec: ToolSpec, output: ToolOutput) -> ToolOutput:
        for i, hook in enumerate(self.hooks):
            try:
                output = await hook.after_tool(call, spec, output) or output
            except Exception as exc:
                self._failed(i, "after_tool", exc)
        return output

    async def turn_end(self, session: Session, start_index: int, result: TurnFinished) -> None:
        for i, hook in enumerate(self.hooks):
            try:
                await hook.turn_end(session, start_index, result)
            except Exception as exc:
                self._failed(i, "turn_end", exc)

    async def drain(self) -> None:
        for i, hook in enumerate(self.hooks):
            try:
                await hook.drain()
            except Exception as exc:
                self._failed(i, "drain", exc)


# ------------------------------------------------------- output offloading

_SAFE = re.compile(r"[^A-Za-z0-9_-]+")


@dataclass(frozen=True, slots=True)
class OffloadConfig:
    threshold_chars: int = 12_000  # larger outputs are moved to a file
    head_chars: int = 2_500
    tail_chars: int = 1_500


def _cut_head(text: str, limit: int) -> str:
    head = text[:limit]
    newline = head.rfind("\n")
    return head[:newline] if newline > limit // 2 else head


def _cut_tail(text: str, limit: int) -> str:
    tail = text[-limit:] if limit else ""
    newline = tail.find("\n")
    return tail[newline + 1:] if 0 <= newline < limit // 2 else tail


def preview(content: str, path: str, config: OffloadConfig) -> str:
    head, tail = _cut_head(content, config.head_chars), _cut_tail(content, config.tail_chars)
    lines = content.count("\n") + 1
    note = (
        f"[output too large for the context: {len(content):,} characters, {lines:,} lines. "
        f"The full output is saved in {path} - read parts of it with read_file (offset/limit) "
        f"or search it with grep. Showing the first {len(head):,} and last {len(tail):,} characters.]"
    )
    return f"{head}\n\n... {note} ...\n\n{tail}"


class ToolOutputOffloader(Hook):
    """after_tool: replace a large output with its head and tail plus the path of
    the full text, so one `cat` of a big log cannot fill the context window.
    The status (error or not) is kept; tools with `spec.offload=False` are left alone."""

    def __init__(self, store: OutputStorePort, config: OffloadConfig | None = None,
                 new_name: Callable[[ToolCall], str] | None = None) -> None:
        self.store = store
        self.config = config or OffloadConfig()
        self._name = new_name or (lambda call: _SAFE.sub("_", call.id)[:80] or "output")

    async def after_tool(self, call: ToolCall, spec: ToolSpec, output: ToolOutput) -> ToolOutput | None:
        if not spec.offload or len(output.content) <= self.config.threshold_chars:
            return None
        path = self.store.save(self._name(call), output.content)
        return ToolOutput(preview(output.content, path, self.config), is_error=output.is_error)
