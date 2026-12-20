"""What the chat page shows, as plain data: turn events and stored messages -> items.

No NiceGUI here, so the event mapping is tested offline. Every item has an `id`
and a `rev` that grows on each change; the page keeps one element per item and
redraws only items whose `rev` it has not seen (see `app.ChatView.sync`).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any


@dataclass(kw_only=True)
class Item:
    id: int = 0
    rev: int = 0


@dataclass(kw_only=True)
class UserText(Item):
    text: str


@dataclass(kw_only=True)
class AssistantText(Item):
    text: str = ""
    discarded: bool = False  # the model call failed after streaming this and was retried


@dataclass(kw_only=True)
class Reasoning(Item):
    text: str = ""


@dataclass(kw_only=True)
class Approval:
    approval_id: str
    effect: str = ""
    timeout_s: float | None = None
    deadline: float | None = None  # monotonic seconds, set by whoever received the frame
    answer: str | None = None  # allow_once | allow_always | deny, once closed
    reason: str = ""  # answered | timeout


@dataclass(kw_only=True)
class ToolCard(Item):
    call_id: str
    name: str
    input: dict[str, Any] = field(default_factory=dict)
    # awaiting (approval) | queued | running | ok | error | denied | invalid | unanswered (history: no result)
    status: str = "queued"
    output: str = ""
    detail: str = ""
    approval: Approval | None = None
    agent: str = ""  # the sub-agent that made the call ("" = the main agent)


@dataclass(kw_only=True)
class Injected(Item):
    """Text the harness added to a user message (memories, reminders): shown folded."""

    text: str


@dataclass(kw_only=True)
class Note(Item):
    level: str  # info | warning | error
    text: str


@dataclass(kw_only=True)
class TurnSummary(Item):
    outcome: str
    steps: int = 0
    usage: dict[str, Any] = field(default_factory=dict)
    latency_ms: float = 0.0
    detail: str = ""


TOOL_DONE = ("ok", "error", "denied", "invalid", "unanswered")


class Transcript:
    """Items of one session's conversation, built from history and then from live events."""

    def __init__(self) -> None:
        self.items: list[Item] = []
        self.version = 0  # grows on every change; the page polls it
        self._next_id = 1
        self._text: AssistantText | None = None  # the bubble text deltas go to
        self._reasoning: Reasoning | None = None
        self._tools: dict[str, ToolCard] = {}
        self._approvals: dict[str, ToolCard] = {}

    # --- building -------------------------------------------------------------------------------------------------

    def _add(self, item: Item) -> Item:
        item.id, item.rev = self._next_id, 1
        self._next_id += 1
        self.items.append(item)
        self.version += 1
        return item

    def _touch(self, item: Item) -> None:
        item.rev += 1
        self.version += 1

    def _close_stream(self) -> None:
        self._text = self._reasoning = None

    def _tool(self, call: dict[str, Any]) -> ToolCard:
        call_id = str(call.get("id") or call.get("call_id") or "")
        card = self._tools.get(call_id) if call_id else None
        if card is None:
            self._close_stream()
            card = ToolCard(call_id=call_id, name=str(call.get("name", "?")), input=dict(call.get("input") or {}))
            self._add(card)
            if call_id:
                self._tools[call_id] = card
        return card

    def user(self, text: str) -> UserText:
        self._close_stream()
        item = UserText(text=text)
        self._add(item)
        return item

    def note(self, level: str, text: str) -> Note:
        self._close_stream()
        item = Note(level=level, text=text)
        self._add(item)
        return item

    def pending_approvals(self) -> list[ToolCard]:
        return [c for c in self._approvals.values() if c.approval is not None and c.approval.answer is None]

    def close_open_tools(self, status: str = "unanswered", detail: str = "") -> None:
        """The stream ended (cancelled, broke off): nothing more arrives for unfinished cards."""
        for card in self._tools.values():
            if card.status not in TOOL_DONE:
                card.status, card.detail = status, detail
                if card.approval is not None and card.approval.answer is None:
                    card.approval.answer, card.approval.reason = "deny", "closed"
                self._touch(card)
        self._close_stream()

    # --- live events ----------------------------------------------------------------------------------------------

    def apply(self, name: str, data: dict[str, Any], *, now: float | None = None) -> None:
        """One SSE frame of a turn (`name` = event, `data` = its JSON body). Unknown events are ignored."""
        d = data
        match name:
            case "text_delta":
                if self._text is None:
                    self._reasoning = None
                    self._text = AssistantText()
                    self._add(self._text)
                self._text.text += d.get("text", "")
                self._touch(self._text)
            case "reasoning_delta":
                if self._reasoning is None:
                    self._text = None
                    self._reasoning = Reasoning()
                    self._add(self._reasoning)
                self._reasoning.text += d.get("text", "")
                self._touch(self._reasoning)
            case "approval_required":
                card = self._tool(d.get("call") or {})
                timeout = d.get("timeout_s")
                card.approval = Approval(
                    approval_id=str(d.get("approval_id", "")), effect=str(d.get("effect", "")), timeout_s=timeout,
                    deadline=None if now is None or timeout is None else now + float(timeout))
                card.status = "awaiting"
                self._approvals[card.approval.approval_id] = card
                self._touch(card)
            case "approval_closed":
                card = self._approvals.get(str(d.get("approval_id", "")))
                if card is not None and card.approval is not None:
                    card.approval.answer = str(d.get("answer", "deny"))
                    card.approval.reason = str(d.get("reason", ""))
                    if card.status == "awaiting":
                        card.status = "queued"
                    self._touch(card)
            case "tool_call_started":
                card = self._tool(d.get("call") or {})
                card.status = "running"
                self._touch(card)
            case "tool_call_finished":
                card = self._tool(d.get("call") or {})
                out = d.get("output") or {}
                card.status = "error" if out.get("is_error") else "ok"
                card.output = str(out.get("content", ""))
                card.detail = f"{float(d.get('latency_ms') or 0):.0f} ms"
                self._touch(card)
            case "tool_call_denied":
                card = self._tool(d.get("call") or {})
                card.status = "denied"
                card.detail = f"{d.get('by', 'user')}: {d.get('reason', '')}"
                self._touch(card)
            case "tool_call_invalid":
                card = self._tool({"id": d.get("call_id"), "name": d.get("name")})
                card.status = "invalid"
                card.output = str(d.get("error", ""))
                self._touch(card)
            case "model_retrying":
                if d.get("partial_output") and self._text is not None:
                    self._text.discarded = True
                    self._touch(self._text)
                self.note("warning", f"model error: {d.get('error')}; retry {d.get('attempt')}/"
                                     f"{d.get('max_retries')} in {float(d.get('delay_s') or 0):.1f}s")
            case "context_injected" if d.get("error"):
                self.note("warning", f"{d.get('source')} failed: {d['error']}")
            case "context_injected" if d.get("item_ids"):
                self.note("info", f"{d.get('source')}: {len(d['item_ids'])} recalled")
            case "compaction_started":
                self.note("info", f"compacting the conversation ({d.get('reason')}, "
                                  f"~{int(d.get('tokens_before') or 0):,} tokens)...")
            case "context_compacted" if d.get("error"):
                self.note("warning", f"compaction failed: {d['error']}")
            case "context_compacted":
                before, after = int(d.get("tokens_before") or 0), int(d.get("tokens_after") or 0)
                self.note("info", f"compacted: {d.get('summarized')} message(s) summarized, {d.get('kept')} kept; "
                                  f"~{before:,} -> ~{after:,} tokens")
            case "notice":
                self.note("warning", str(d.get("message", "")))
            case "error":
                self.note("error", f"server error: {d.get('type')}: {d.get('message')}")
            case "subagent_event":
                self._subagent(d)
            case "turn_finished":
                self._close_stream()
                self._add(TurnSummary(outcome=str(d.get("outcome", "")), steps=int(d.get("steps") or 0),
                                      usage=dict(d.get("usage") or {}), latency_ms=float(d.get("latency_ms") or 0),
                                      detail=str(d.get("detail", ""))))

    def _subagent(self, d: dict[str, Any]) -> None:
        """A sub-agent's progress: its tool calls become cards labelled with the agent,
        its start / end and problems become notes."""
        agent, name, inner = str(d.get("agent", "?")), str(d.get("name", "")), d.get("event") or {}
        if name in ("tool_call_started", "tool_call_finished", "tool_call_denied", "tool_call_invalid"):
            self.apply(name, inner)
            call = inner.get("call") or {"id": inner.get("call_id")}
            card = self._tools.get(str(call.get("id") or ""))
            if card is not None and card.agent != agent:
                card.agent = agent
                self._touch(card)
        elif name == "turn_started":
            self.note("info", f"sub-agent {agent} ({d.get('role', '?')}) started")
        elif name == "turn_finished":
            usage = inner.get("usage") or {}
            self.note("info" if inner.get("outcome") == "done" else "warning",
                      f"sub-agent {agent} {inner.get('outcome', '?')}: {inner.get('steps', 0)} step(s), "
                      f"{float(inner.get('latency_ms') or 0) / 1000:.1f}s, in {usage.get('input_tokens', 0)} / "
                      f"out {usage.get('output_tokens', 0)} tokens")
        elif name == "notice":
            self.note("warning", f"[{agent}] {inner.get('message', '')}")
        elif name == "model_retrying":
            self.note("warning", f"[{agent}] model error: {inner.get('error')}; retry {inner.get('attempt')}")

    # --- stored history -------------------------------------------------------------------------------------------

    @classmethod
    def from_history(cls, messages: list[dict[str, Any]]) -> Transcript:
        """Items for a session's stored messages (`GET /sessions/{id}`). The first text of a user
        message that carries no tool results is the user's prompt; any other user text was added
        by the harness (memories, reminders) and is shown folded."""
        t = cls()
        results = {b.get("call_id"): b for m in messages for b in m.get("blocks", []) if b.get("type") == "tool_result"}
        for m in messages:
            blocks = m.get("blocks", [])
            if m.get("role") == "user":
                prompt_seen = any(b.get("type") == "tool_result" for b in blocks)
                for b in blocks:
                    if b.get("type") != "text":
                        continue
                    if not prompt_seen:
                        t.user(b.get("text", ""))
                        prompt_seen = True
                    else:
                        t._add(Injected(text=b.get("text", "")))
                continue
            for b in blocks:
                kind = b.get("type")
                if kind == "text" and b.get("text"):
                    t.apply("text_delta", {"text": b["text"]})
                    t._close_stream()
                elif kind == "reasoning" and b.get("text"):
                    t.apply("reasoning_delta", {"text": b["text"]})
                    t._close_stream()
                elif kind == "tool_call":
                    card = t._tool({"id": b.get("id"), "name": b.get("name"), "input": b.get("input")})
                    r = results.get(b.get("id"))
                    if r is None:
                        card.status = "unanswered"
                    else:
                        card.status = "error" if r.get("is_error") else "ok"
                        card.output = str(r.get("content", ""))
        t._close_stream()
        return t


def call_summary(name: str, args: Any, width: int = 120) -> str:
    text = json.dumps(args, ensure_ascii=False)
    return f"{name}({text if len(text) <= width else text[: width - 3] + '...'})"


def usage_line(s: TurnSummary) -> str:
    u = s.usage
    tag = "" if s.outcome == "done" else f" · {s.outcome}"
    detail = f": {s.detail}" if s.detail and s.outcome != "done" else ""
    return (f"{s.steps} step(s) · {s.latency_ms / 1000:.1f}s · in {int(u.get('input_tokens') or 0):,} "
            f"(cache {int(u.get('cache_read_tokens') or 0):,}) / out {int(u.get('output_tokens') or 0):,} tokens"
            f"{tag}{detail}")
