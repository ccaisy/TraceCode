"""Turn events and stored messages -> chat items (offline, no NiceGUI)."""

from tracecode.web.transcript import (
    AssistantText,
    Injected,
    Note,
    Reasoning,
    ToolCard,
    Transcript,
    TurnSummary,
    UserText,
    usage_line,
)

CALL = {"id": "c1", "name": "write", "input": {"x": "a.txt"}}


def kinds(t):
    return [type(i).__name__ for i in t.items]


def test_deltas_grow_one_bubble_until_something_else_arrives():
    t = Transcript()
    t.user("hi")
    t.apply("text_delta", {"text": "Hel"})
    t.apply("text_delta", {"text": "lo"})
    t.apply("tool_call_started", {"call": CALL})
    t.apply("tool_call_finished", {"call": CALL, "output": {"content": "wrote a.txt", "is_error": False},
                                   "latency_ms": 12.4})
    t.apply("text_delta", {"text": "done"})
    t.apply("turn_finished", {"outcome": "done", "steps": 2, "usage": {"input_tokens": 1200, "output_tokens": 30},
                              "latency_ms": 2500})
    assert kinds(t) == ["UserText", "AssistantText", "ToolCard", "AssistantText", "TurnSummary"]
    first, card, second, summary = t.items[1:]
    assert first.text == "Hello" and second.text == "done" and first.rev == 3  # added + 2 deltas
    assert card.status == "ok" and card.output == "wrote a.txt" and card.detail == "12 ms"
    assert usage_line(summary) == "2 step(s) · 2.5s · in 1,200 (cache 0) / out 30 tokens"


def test_reasoning_and_text_alternate_into_separate_items():
    t = Transcript()
    t.apply("reasoning_delta", {"text": "think"})
    t.apply("reasoning_delta", {"text": "ing"})
    t.apply("text_delta", {"text": "answer"})
    assert [type(i) for i in t.items] == [Reasoning, AssistantText]
    assert t.items[0].text == "thinking"


def test_approval_lifecycle_with_a_deadline():
    t = Transcript()
    t.apply("approval_required", {"approval_id": "ap1", "call": CALL, "effect": "destructive", "timeout_s": 300},
            now=100.0)
    [card] = t.items
    assert isinstance(card, ToolCard) and card.status == "awaiting"
    assert card.approval.deadline == 400.0 and t.pending_approvals() == [card]
    t.apply("approval_closed", {"approval_id": "ap1", "answer": "allow_once", "reason": "answered"})
    assert card.status == "queued" and card.approval.answer == "allow_once" and t.pending_approvals() == []
    t.apply("tool_call_started", {"call": CALL})
    t.apply("tool_call_finished", {"call": CALL, "output": {"content": "boom", "is_error": True}})
    assert len(t.items) == 1 and card.status == "error"  # same card all the way


def test_denied_and_invalid_calls():
    t = Transcript()
    t.apply("approval_required", {"approval_id": "ap1", "call": CALL, "timeout_s": 5})
    t.apply("approval_closed", {"approval_id": "ap1", "answer": "deny", "reason": "timeout"})
    t.apply("tool_call_denied", {"call": CALL, "reason": "declined", "by": "user"})
    t.apply("tool_call_invalid", {"call_id": "c2", "name": "nope", "error": "unknown tool"})
    denied, invalid = t.items
    assert denied.status == "denied" and denied.approval.reason == "timeout" and denied.detail == "user: declined"
    assert invalid.status == "invalid" and invalid.name == "nope" and invalid.output == "unknown tool"


def test_a_retried_call_marks_its_partial_text_discarded():
    t = Transcript()
    t.apply("text_delta", {"text": "partial"})
    t.apply("model_retrying", {"error": "overloaded", "attempt": 1, "max_retries": 3, "delay_s": 1.5,
                               "partial_output": True})
    t.apply("text_delta", {"text": "full"})
    text, note, again = t.items
    assert text.discarded and isinstance(note, Note) and note.level == "warning" and "retry 1/3" in note.text
    assert again.text == "full" and not again.discarded


def test_stream_end_closes_unfinished_cards():
    t = Transcript()
    t.apply("approval_required", {"approval_id": "ap1", "call": CALL, "timeout_s": 5})
    t.close_open_tools("unanswered", "turn stopped")
    [card] = t.items
    assert card.status == "unanswered" and card.approval.answer == "deny" and t.pending_approvals() == []


def test_versions_grow_and_unknown_events_are_ignored():
    t = Transcript()
    v = t.version
    t.apply("model_call_started", {"step": 1})
    t.apply("context_injected", {"source": "memory", "item_ids": []})
    assert t.version == v and t.items == []
    t.apply("error", {"type": "RuntimeError", "message": "x"})
    assert t.version > v and t.items[0].level == "error"


def test_history_pairs_results_and_folds_injected_text():
    messages = [
        {"role": "user", "blocks": [{"type": "text", "text": "fix it"},
                                    {"type": "text", "text": "<memory>\n[mem:1] prefers pytest\n</memory>"}]},
        {"role": "assistant", "blocks": [{"type": "reasoning", "text": "hmm", "provider": "x"},
                                         {"type": "text", "text": "Looking."},
                                         {"type": "tool_call", "id": "c1", "name": "read_file",
                                          "input": {"path": "a"}},
                                         {"type": "tool_call", "id": "c2", "name": "write", "input": {"x": "b"}}]},
        {"role": "user", "blocks": [{"type": "tool_result", "call_id": "c1", "content": "data", "is_error": False},
                                    {"type": "tool_result", "call_id": "c2", "content": "nope", "is_error": True},
                                    {"type": "text", "text": "<system-reminder>3 steps left</system-reminder>"}]},
        {"role": "assistant", "blocks": [{"type": "tool_call", "id": "c3", "name": "write", "input": {}}]},
    ]
    t = Transcript.from_history(messages)
    assert [type(i) for i in t.items] == [UserText, Injected, Reasoning, AssistantText, ToolCard, ToolCard, Injected,
                                          ToolCard]
    c1, c2, c3 = (i for i in t.items if isinstance(i, ToolCard))
    assert (c1.status, c1.output) == ("ok", "data") and c2.status == "error" and c3.status == "unanswered"
    # live events after history start a new bubble
    t.apply("text_delta", {"text": "next"})
    assert isinstance(t.items[-1], AssistantText) and t.items[-1].text == "next"


def test_summary_line_shows_a_non_done_outcome():
    s = TurnSummary(outcome="max_steps", steps=50, detail="budget", usage={})
    assert usage_line(s).endswith("· max_steps: budget")


def test_subagent_events_become_labelled_cards_and_notes():
    t = Transcript()
    t.user("survey")
    call = {"id": "s1", "name": "grep", "input": {"pattern": "x"}}

    def sub(name, event):
        return {"agent": "explorer-1", "role": "explorer", "depth": 1, "call_id": "c1", "name": name,
                "event": event}

    t.apply("subagent_event", sub("turn_started", {"session_id": "x", "message_index": 0}))
    t.apply("subagent_event", sub("tool_call_started", {"call": call}))
    t.apply("subagent_event", sub("tool_call_finished", {"call": call, "output": {"content": "a.py:1",
                                                                                 "is_error": False}}))
    t.apply("subagent_event", sub("model_call_started", {"step": 2}))  # ignored
    t.apply("subagent_event", sub("turn_finished", {"outcome": "done", "steps": 2, "latency_ms": 1200,
                                                    "usage": {"input_tokens": 50, "output_tokens": 9}}))
    assert kinds(t) == ["UserText", "Note", "ToolCard", "Note"]
    card = t.items[2]
    assert card.agent == "explorer-1" and card.status == "ok" and card.output == "a.py:1"
    assert t.items[1].text == "sub-agent explorer-1 (explorer) started"
    assert t.items[3].text == "sub-agent explorer-1 done: 2 step(s), 1.2s, in 50 / out 9 tokens"
