"""Phase 4 domain: compaction checkpoints on the append-only session, and plans."""

import pytest

from tracecode.domain import (
    TODO_TOOL,
    Checkpoint,
    Message,
    PlanItem,
    PlanStatus,
    Session,
    SessionInvariantError,
    TextBlock,
    ToolCallBlock,
    ToolResultBlock,
    latest_plan,
    parse_plan,
    render_plan,
)


def assistant_call(call_id, name="echo", inp=None):
    return Message("assistant", (ToolCallBlock(call_id, name, inp if inp is not None else {}),))


def results(*call_ids, error=False):
    return Message("user", tuple(ToolResultBlock(c, "ok", is_error=error) for c in call_ids))


def conversation():
    s = Session()
    s.append(Message.user_text("go"))  # 0
    s.append(assistant_call("c1"))  # 1
    s.append(results("c1"))  # 2
    s.append(Message("assistant", (TextBlock("done"),)))  # 3
    s.append(Message.user_text("next"))  # 4
    return s


def test_cut_points_never_separate_calls_from_results():
    s = conversation()
    assert [i for i in range(len(s) + 1) if s.can_cut_at(i)] == [1, 3, 4, 5]
    s.append(assistant_call("c2"))
    assert not s.can_cut_at(len(s))  # the pending call would lose its message


def test_checkpoints_append_forward_only_and_never_touch_messages():
    s = conversation()
    before = s.messages
    s.add_checkpoint(Checkpoint(3, "summary one"))
    assert s.messages == before
    assert s.live_messages() == before[3:]
    with pytest.raises(SessionInvariantError, match="forward"):
        s.add_checkpoint(Checkpoint(3, "again"))
    with pytest.raises(SessionInvariantError, match="cannot cut"):
        s.add_checkpoint(Checkpoint(6, "beyond"))
    with pytest.raises(SessionInvariantError, match="empty"):
        s.add_checkpoint(Checkpoint(4, "  "))
    s.add_checkpoint(Checkpoint(4, "summary two", reason="manual"))
    assert s.checkpoint.summary == "summary two" and len(s.checkpoints) == 2


def test_cut_before_tool_results_is_rejected():
    s = conversation()
    with pytest.raises(SessionInvariantError):
        s.add_checkpoint(Checkpoint(2, "would orphan c1's result"))


def test_restore_reapplies_checkpoints_after_messages():
    s = conversation()
    s.add_checkpoint(Checkpoint(3, "sum", created_at=5.0, tokens_before=900))
    r = Session.restore(s.id, s.messages, s.checkpoints)
    assert r.checkpoints == s.checkpoints and r.live_messages() == s.live_messages()


def test_parse_plan_validates_for_the_model():
    plan = parse_plan([{"content": "read", "status": "done"}, {"content": "fix", "status": "in_progress"},
                       {"content": "test", "status": "pending"}])
    assert render_plan(plan) == "[x] read\n[>] fix\n[ ] test"
    with pytest.raises(ValueError, match="one item may be in_progress"):
        parse_plan([{"content": "a", "status": "in_progress"}, {"content": "b", "status": "in_progress"}])
    with pytest.raises(ValueError, match="status"):
        parse_plan([{"content": "a", "status": "later"}])
    assert parse_plan([{"content": "a", "status": "completed"}])[0].status is PlanStatus.DONE  # common alias
    with pytest.raises(ValueError, match="empty"):
        parse_plan([{"content": " ", "status": "pending"}])
    with pytest.raises(ValueError, match="list"):
        parse_plan("a, b")


def test_latest_plan_is_the_last_successful_todo_write():
    first = {"items": [{"content": "a", "status": "in_progress"}]}
    second = {"items": [{"content": "a", "status": "done"}, {"content": "b", "status": "in_progress"}]}
    s = Session()
    s.append(Message.user_text("go"))
    s.append(assistant_call("t1", TODO_TOOL, first))
    s.append(results("t1"))
    s.append(assistant_call("t2", TODO_TOOL, second))
    s.append(results("t2", error=True))  # rejected by the tool: does not count
    s.append(assistant_call("e1"))
    s.append(results("e1"))
    state = latest_plan(s.messages)
    assert state.plan == (PlanItem("a", PlanStatus.IN_PROGRESS),)
    assert (state.message_index, state.steps_since) == (1, 2)
    assert latest_plan(s.messages[:1]) is None
