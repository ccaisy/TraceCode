import json
from datetime import UTC, datetime

import pytest

from tracecode.adapters.llm.anthropic_llm import to_anthropic_messages
from tracecode.adapters.llm.deepseek_llm import to_deepseek_messages
from tracecode.adapters.llm.fake_llm import FakeLLM, call_tools, reply
from tracecode.adapters.persistence import JsonlSessionRepository, decode_message, encode_message, session_dir_for
from tracecode.application import AgentLoop, SessionNotFoundError, ToolRegistry
from tracecode.domain import (
    Message,
    OpaqueBlock,
    ReasoningBlock,
    Session,
    TextBlock,
    ToolCallBlock,
    ToolOutput,
    ToolResultBlock,
    ToolSpec,
)

THINKING = {"type": "thinking", "thinking": "hmm", "signature": "sig=="}
ANTHROPIC_TURN = Message(
    "assistant",
    (
        ReasoningBlock("hmm", "anthropic", raw=THINKING),
        TextBlock("Reading."),
        ToolCallBlock("toolu_1", "read_file", {"path": "a"}),
        OpaqueBlock("anthropic", "fallback", raw={"type": "fallback", "to": {"model": "x"}}),
    ),
    origin="anthropic",
)
DEEPSEEK_TURN = Message(
    "assistant",
    (
        ReasoningBlock("why", "deepseek"),
        ToolCallBlock("call_0", "shell", {"command": "dir"}, raw={"arguments": '{"command":  "dir"}'}),
        ToolCallBlock("call_1", "shell", None, parse_error="bad json", raw={"arguments": "{bad"}),
    ),
    origin="deepseek",
)


def history():
    return [
        Message.user_text("go 中文"),
        ANTHROPIC_TURN,
        Message("user", (ToolResultBlock("toolu_1", "data"),)),
        DEEPSEEK_TURN,
        Message("user", (ToolResultBlock("call_0", "out"), ToolResultBlock("call_1", "INVALID_JSON", True))),
    ]


def repo(tmp_path, **kw):
    return JsonlSessionRepository(tmp_path / "sessions", **kw)


class TestCodec:
    def test_round_trip_keeps_raw_and_origin(self):
        for m in history():
            back = decode_message(json.loads(json.dumps(encode_message(m))))
            assert back == m and back.origin == m.origin
            assert [b.raw for b in back.blocks] == [b.raw for b in m.blocks]

    def test_unknown_block_type_is_rejected(self):
        with pytest.raises(ValueError):
            decode_message({"role": "user", "blocks": [{"type": "nope"}]})


class TestJsonlRepository:
    def test_sync_is_incremental_and_load_is_exact(self, tmp_path):
        r = repo(tmp_path)
        s = Session()
        msgs = history()
        for m in msgs[:3]:
            s.append(m)
        r.sync(s)
        r.sync(s)  # idempotent
        for m in msgs[3:]:
            s.append(m)
        r.sync(s)
        lines = (tmp_path / "sessions" / f"{s.id}.jsonl").read_text(encoding="utf-8").splitlines()
        assert len(lines) == 1 + len(msgs) and json.loads(lines[0])["type"] == "session"

        loaded = repo(tmp_path).load(s.id)
        assert loaded.id == s.id and loaded.messages == s.messages

    def test_resumed_session_serializes_byte_identically(self, tmp_path):
        """The point of storing raw: provider wire payloads survive a restart."""
        s = Session.restore("abc", history())
        repo(tmp_path).sync(s)
        loaded = repo(tmp_path).load("abc")
        assert to_anthropic_messages(loaded.messages) == to_anthropic_messages(s.messages)
        assert to_deepseek_messages("sys", loaded.messages) == to_deepseek_messages("sys", s.messages)
        assert to_anthropic_messages(loaded.messages)[1]["content"][0] == THINKING

    def test_load_by_prefix_and_errors(self, tmp_path):
        r = repo(tmp_path)
        for sid in ("aaaa1111", "aaaa2222", "bbbb3333"):
            r.sync(Session.restore(sid, [Message.user_text(sid)]))
        assert r.load("bbbb").id == "bbbb3333"
        with pytest.raises(SessionNotFoundError, match="ambiguous"):
            r.load("aaaa")
        with pytest.raises(SessionNotFoundError):
            r.load("cccc")
        with pytest.raises(SessionNotFoundError):
            r.load("../etc")

    def test_truncated_last_line_is_repaired(self, tmp_path):
        r = repo(tmp_path)
        s = Session.restore("abc", history()[:3])
        r.sync(s)
        path = tmp_path / "sessions" / "abc.jsonl"
        with path.open("ab") as f:
            f.write(b'{"type":"message","message":{"role":"assis')  # crash mid-write
        loaded = repo(tmp_path).load("abc")
        assert loaded.messages == s.messages
        assert path.read_bytes().endswith(b"\n")
        loaded.append(Message("assistant", (TextBlock("next"),)))
        repo(tmp_path).sync(loaded)
        assert repo(tmp_path).load("abc").messages[-1].text == "next"

    def test_corrupt_middle_line_raises(self, tmp_path):
        r = repo(tmp_path)
        r.sync(Session.restore("abc", history()[:3]))
        path = tmp_path / "sessions" / "abc.jsonl"
        lines = path.read_text(encoding="utf-8").splitlines()
        lines[1] = "{not json"
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        with pytest.raises(ValueError, match="corrupt"):
            r.load("abc")

    def test_dangling_tool_call_is_closed_on_load(self, tmp_path):
        r = repo(tmp_path)
        r.sync(Session.restore("abc", history()[:2]))  # crash before tool results were written
        loaded = r.load("abc")
        assert loaded.pending_tool_calls() == ()
        assert loaded.messages[-1].tool_results[0].is_error
        loaded.append(Message.user_text("continue"))  # usable again
        r.sync(loaded)
        assert len(repo(tmp_path).load("abc")) == 4

    def test_list_sessions(self, tmp_path):
        clock = iter([datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 1, 2, tzinfo=UTC)])
        r = repo(tmp_path, workspace=tmp_path, clock=lambda: next(clock))
        r.sync(Session.restore("first", [Message.user_text("  fix   the\nbug  ")]))
        r.sync(Session.restore("second", history()))
        summaries = {s.id: s for s in r.list_sessions()}
        assert summaries["first"].title == "fix the bug"
        assert summaries["first"].created_at.startswith("2026-01-01")
        assert summaries["second"].message_count == 5
        assert repo(tmp_path / "empty").list_sessions() == []

    def test_title_ignores_injected_context_blocks(self, tmp_path):
        r = repo(tmp_path, workspace=tmp_path)
        user = Message("user", (TextBlock("hi"), TextBlock("\n\n<memory>\n- [mem:abcd] fact: x\n</memory>")))
        r.sync(Session.restore("m", [user]))
        [summary] = r.list_sessions()
        assert summary.title == "hi"
        assert repo(tmp_path, workspace=tmp_path).load("m").messages[0] == user  # both blocks round-trip

    def test_session_dir_is_stable_per_workspace(self, tmp_path):
        a = session_dir_for(tmp_path, tmp_path / "proj")
        assert a == session_dir_for(tmp_path, tmp_path / "proj" / ".")
        assert a != session_dir_for(tmp_path, tmp_path / "other")
        assert a.parent == tmp_path / "sessions" and a.name.startswith("proj-")


async def test_agent_loop_end_to_end_resume(tmp_path):
    class Echo:
        spec = ToolSpec("echo", "echo", {"type": "object"})

        async def run(self, input, ctx):
            return ToolOutput("ok")

    r = repo(tmp_path)
    loop = AgentLoop(FakeLLM([call_tools(("echo", {})), reply("done")]), ToolRegistry([Echo()]), store=r)
    s = Session()
    await loop.run_turn(s, "first")

    resumed = repo(tmp_path).load(s.id[:6])
    assert resumed.messages == s.messages
    llm = FakeLLM([reply("again")])
    await AgentLoop(llm, ToolRegistry([Echo()]), store=r).run_turn(resumed, "second")
    assert [m.text for m in llm.requests[0].messages if m.role == "user" and m.text] == ["first", "second"]
    assert len(repo(tmp_path).load(s.id)) == 6
