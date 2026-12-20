import pytest

from tracecode.domain import (
    Budget,
    Decision,
    Effect,
    Message,
    PermissionPolicy,
    Session,
    SessionInvariantError,
    TextBlock,
    ToolCall,
    ToolCallBlock,
    ToolResultBlock,
    ToolSpec,
    Usage,
    validate_input,
)


def _assistant_calling(*ids: str) -> Message:
    return Message("assistant", tuple(ToolCallBlock(i, "t", {}) for i in ids))


class TestSession:
    def test_append_only_view_is_immutable(self):
        s = Session()
        s.append(Message.user_text("hi"))
        assert isinstance(s.messages, tuple)

    def test_tool_calls_must_be_answered(self):
        s = Session()
        s.append(Message.user_text("go"))
        s.append(_assistant_calling("a", "b"))
        assert [c.id for c in s.pending_tool_calls()] == ["a", "b"]
        with pytest.raises(SessionInvariantError):
            s.append(Message("user", (ToolResultBlock("a", "ok"),)))
        with pytest.raises(SessionInvariantError):
            s.append(Message("assistant", (TextBlock("no"),)))
        s.append(Message("user", (ToolResultBlock("a", "ok"), ToolResultBlock("b", "ok"))))
        assert s.pending_tool_calls() == ()

    def test_results_without_calls_rejected(self):
        s = Session()
        with pytest.raises(SessionInvariantError):
            s.append(Message("user", (ToolResultBlock("x", "ok"),)))

    def test_close_pending_writes_error_results(self):
        s = Session()
        s.append(Message.user_text("go"))
        s.append(_assistant_calling("a"))
        s.close_pending("nope")
        last = s.messages[-1]
        assert last.tool_results[0].is_error and last.tool_results[0].call_id == "a"


class TestValidateInput:
    schema = {
        "type": "object",
        "properties": {"path": {"type": "string"}, "n": {"type": "integer"}, "mode": {"enum": ["a", "b"]}},
        "required": ["path"],
        "additionalProperties": False,
    }

    def test_valid(self):
        assert validate_input(self.schema, {"path": "x", "n": 3, "mode": "a"}) == []

    @pytest.mark.parametrize(
        "value, fragment",
        [
            ({}, "missing required property 'path'"),
            ({"path": 1}, "$.path: expected string"),
            ({"path": "x", "n": True}, "$.n: expected integer"),
            ({"path": "x", "extra": 1}, "unexpected property 'extra'"),
            ({"path": "x", "mode": "c"}, "not in"),
            ([], "expected object"),
        ],
    )
    def test_invalid(self, value, fragment):
        errors = validate_input(self.schema, value)
        assert any(fragment in e for e in errors), errors


class TestPolicy:
    ro = ToolSpec("r", "", {}, Effect.READ_ONLY)
    rw = ToolSpec("w", "", {}, Effect.DESTRUCTIVE)
    call = ToolCall("1", "w", {})

    def test_defaults(self):
        p = PermissionPolicy()
        assert p.decide(self.ro, self.call) is Decision.ALLOW
        assert p.decide(self.rw, self.call) is Decision.ASK

    def test_always_allow_and_deny(self):
        p = PermissionPolicy(denied_tools=frozenset({"r"}))
        p.always_allow("w")
        assert p.decide(self.rw, self.call) is Decision.ALLOW
        assert p.decide(self.ro, self.call) is Decision.DENY

    def test_budget(self):
        b = Budget(max_steps=2, max_output_tokens=100)
        assert not b.exhausted(1, Usage(0, 10))
        assert b.exhausted(2, Usage())
        assert b.exhausted(0, Usage(0, 100))
