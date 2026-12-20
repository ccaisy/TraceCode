"""Session aggregate: an append-only conversation history.

Invariants:
1. History is append-only - there is no API to edit or delete messages.
   Prompt caching is prefix-matched and newer models bind thinking blocks
   to the conversation prefix, so rewriting history breaks both.
2. Every tool call must be answered by a tool result in the next user message.
3. Compaction never rewrites history either: it appends a `Checkpoint` (summary +
   cut index). Requests are built from "latest summary + messages after the cut"
   (see `ContextBuilder`); the stored messages stay complete.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field

from .messages import Message, ToolCallBlock, ToolResultBlock


class SessionInvariantError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class Checkpoint:
    """A compaction checkpoint: in model requests, `messages[:upto]` are replaced
    by `summary`. Appended like messages, never edited; the latest one wins."""

    upto: int
    summary: str
    created_at: float = 0.0  # wall clock (Unix seconds)
    reason: str = "auto"  # auto (threshold) | overflow (the provider rejected the prompt) | manual
    tokens_before: int = 0  # estimated prompt size that triggered it


@dataclass
class Session:
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    _messages: list[Message] = field(default_factory=list)
    _checkpoints: list[Checkpoint] = field(default_factory=list)

    @classmethod
    def restore(
        cls, session_id: str, messages: Iterable[Message], checkpoints: Iterable[Checkpoint] = ()
    ) -> Session:
        """Rebuild a session from stored messages and checkpoints, re-checking every invariant."""
        session = cls(id=session_id)
        for message in messages:
            session.append(message)
        for checkpoint in checkpoints:
            session.add_checkpoint(checkpoint)
        return session

    @property
    def messages(self) -> tuple[Message, ...]:
        return tuple(self._messages)

    @property
    def checkpoints(self) -> tuple[Checkpoint, ...]:
        return tuple(self._checkpoints)

    @property
    def checkpoint(self) -> Checkpoint | None:
        """The latest checkpoint, which defines what requests contain."""
        return self._checkpoints[-1] if self._checkpoints else None

    def live_messages(self) -> tuple[Message, ...]:
        """Messages after the latest checkpoint: the part requests carry verbatim."""
        cp = self.checkpoint
        return tuple(self._messages[cp.upto:]) if cp else tuple(self._messages)

    def can_cut_at(self, index: int) -> bool:
        """Whether a checkpoint may end at `index`: the kept messages must still form a
        valid conversation once the summary (a user message) is put in front of them."""
        if not 0 < index <= len(self._messages):
            return False
        if index == len(self._messages):
            return not self.pending_tool_calls()  # pending calls would lose their message
        return not self._messages[index].tool_results  # results must follow their calls

    def add_checkpoint(self, checkpoint: Checkpoint) -> None:
        previous = self.checkpoint
        if previous is not None and checkpoint.upto <= previous.upto:
            raise SessionInvariantError(
                f"checkpoint must move forward (upto {checkpoint.upto} <= {previous.upto})"
            )
        if not self.can_cut_at(checkpoint.upto):
            raise SessionInvariantError(f"cannot cut the conversation at message {checkpoint.upto}")
        if not checkpoint.summary.strip():
            raise SessionInvariantError("checkpoint summary is empty")
        self._checkpoints.append(checkpoint)

    def __len__(self) -> int:
        return len(self._messages)

    def append(self, message: Message) -> None:
        pending = self.pending_tool_calls()
        if pending:
            if message.role != "user":
                raise SessionInvariantError(
                    "tool calls must be answered by a user message with tool results"
                )
            answered = {r.call_id for r in message.tool_results}
            missing = [c.id for c in pending if c.id not in answered]
            if missing:
                raise SessionInvariantError(f"unanswered tool calls: {missing}")
        elif message.tool_results:
            raise SessionInvariantError("tool results without pending tool calls")
        self._messages.append(message)

    def pending_tool_calls(self) -> tuple[ToolCallBlock, ...]:
        """Tool calls in the last assistant message that have no result yet."""
        if not self._messages or self._messages[-1].role != "assistant":
            return ()
        return self._messages[-1].tool_calls

    def close_pending(self, reason: str) -> None:
        """Answer every dangling tool call with an error result (keeps invariant 2)."""
        pending = self.pending_tool_calls()
        if pending:
            self.append(
                Message(
                    role="user",
                    blocks=tuple(
                        ToolResultBlock(call_id=c.id, content=reason, is_error=True)
                        for c in pending
                    ),
                )
            )
