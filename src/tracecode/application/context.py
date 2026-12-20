from __future__ import annotations

import json
from collections.abc import Sequence

from ..domain import (
    Checkpoint,
    Message,
    OpaqueBlock,
    ReasoningBlock,
    Session,
    TextBlock,
    ToolCallBlock,
    ToolResultBlock,
    ToolSpec,
)
from .ports import ModelRequest
from .registry import ToolRegistry

DEFAULT_SYSTEM_PROMPT = """\
You are TraceCode, a coding agent working inside the user's workspace.
Use the available tools to inspect files and run commands when that helps you \
answer accurately. Prefer reading before changing anything. When a tool fails, \
read the error and adjust instead of repeating the same call. Keep final \
answers concise and say plainly what you did and did not verify."""

PLANNING_NOTE = """

Planning: for a task that needs more than a few steps, first write a short plan \
with todo_write (3-10 concrete items), keep exactly one item in_progress, and \
update it as items are done or the plan changes. Skip it for quick questions. \
Messages may carry <system-reminder> blocks from the harness (remaining budget, \
plan checks); follow them, and do not mention them to the user."""

COMPACTION_NOTE = """

Long conversations are compacted automatically: older messages are replaced by \
a summary in a <compacted-context> block. Trust the summary, and re-read files \
when you need their exact current content."""

def workspace_note(path: str | None, shell: str) -> str:
    """Where file tools work and whether commands can run (config-dependent, so byte-stable).
    `path` is the workspace's location when it may be shown (local mode); `shell` is
    host | docker | none."""
    where = (f"Your workspace is {path} on the user's machine; every file tool path is relative to it "
             "(`.` is that directory)." if path else
             "Your workspace is a private directory for this user; every file tool path is relative to it "
             "(`.` is that directory).")
    match shell:
        case "host":
            run = "The shell tool runs commands in the workspace on the user's machine."
        case "docker":
            run = ("The shell tool runs each command in a fresh sandbox container with the workspace "
                   "mounted and no network access.")
        case _:
            run = ("There is no shell tool here: you cannot run commands. If the user asks for something "
                   "that needs one, say so plainly.")
    return f"\n\n{where} {run}"


SUMMARY_TAG = "compacted-context"
REMINDER_TAG = "system-reminder"


def system_reminder(text: str) -> str:
    """Harness guidance carried in a user message (never in the frozen system prompt)."""
    return f"<{REMINDER_TAG}>\n{text.strip()}\n</{REMINDER_TAG}>"


def format_summary(checkpoint: Checkpoint) -> str:
    return (
        f"<{SUMMARY_TAG}>\n"
        f"The first {checkpoint.upto} messages of this conversation were compacted to save context. "
        "Summary of them:\n\n"
        f"{checkpoint.summary.strip()}\n"
        f"</{SUMMARY_TAG}>"
    )


def context_messages(session: Session) -> tuple[Message, ...]:
    """What requests carry: the latest summary, then the messages after its cut.

    The summary is a user message of its own, or - when the kept part starts with a
    user prompt - the first block of that prompt's message, so roles still alternate.
    `Session.add_checkpoint` guarantees the kept part never starts with tool results."""
    checkpoint = session.checkpoint
    if checkpoint is None:
        return session.messages
    summary = TextBlock(format_summary(checkpoint))
    tail = session.live_messages()
    if tail and tail[0].role == "user":
        first = tail[0]
        return (Message("user", (summary, *first.blocks), origin=first.origin), *tail[1:])
    return (Message("user", (summary,)), *tail)


class ContextBuilder:
    """Assembles a ModelRequest.

    The system prompt is frozen at construction: volatile values (timestamps,
    request ids) must never go in it, or every request misses the prompt cache.
    Volatile guidance goes into user messages as `<system-reminder>` blocks, and
    compaction changes the *view* (summary + recent messages), never the history.
    """

    def __init__(self, registry: ToolRegistry, system_prompt: str = DEFAULT_SYSTEM_PROMPT) -> None:
        self._registry = registry
        self._system = system_prompt

    @property
    def system(self) -> str:
        return self._system

    def build(self, session: Session) -> ModelRequest:
        return ModelRequest(
            system=self._system,
            messages=context_messages(session),
            tools=self._registry.specs(),
        )


# ------------------------------------------------------------ estimation

_BLOCK_OVERHEAD = 4  # role / block framing, roughly


def estimate_tokens(text: str) -> int:
    """Rough token count without a tokenizer: ~4 ASCII characters per token and
    one token per other character (CJK runs close to that). Errs on the high side.

    Counted in C (`isascii`, `encode(..., "ignore")`): a per-character Python loop
    here was the server's top CPU cost under load (phase 5d, docs/reports/load.md)."""
    if text.isascii():
        return (len(text) + 3) // 4
    ascii_chars = len(text.encode("ascii", "ignore"))
    return (ascii_chars + 3) // 4 + (len(text) - ascii_chars)


def estimate_message_tokens(message: Message) -> int:
    total = _BLOCK_OVERHEAD
    for b in message.blocks:
        match b:
            case TextBlock(text=text) | ReasoningBlock(text=text):
                total += estimate_tokens(text) + _BLOCK_OVERHEAD
            case ToolCallBlock(name=name, input=inp, parse_error=err):
                body = json.dumps(dict(inp), ensure_ascii=False) if inp is not None else (err or "")
                total += estimate_tokens(name) + estimate_tokens(body) + _BLOCK_OVERHEAD
            case ToolResultBlock(content=content):
                total += estimate_tokens(content) + _BLOCK_OVERHEAD
            case OpaqueBlock():
                total += _BLOCK_OVERHEAD
    return total


def estimate_messages_tokens(messages: Sequence[Message]) -> int:
    return sum(estimate_message_tokens(m) for m in messages)


def estimate_tools_tokens(tools: Sequence[ToolSpec]) -> int:
    return sum(
        estimate_tokens(t.name) + estimate_tokens(t.description)
        + estimate_tokens(json.dumps(dict(t.input_schema), ensure_ascii=False)) + _BLOCK_OVERHEAD
        for t in tools
    )


def estimate_request_tokens(request: ModelRequest) -> int:
    return (estimate_tokens(request.system) + estimate_tools_tokens(request.tools)
            + estimate_messages_tokens(request.messages))
