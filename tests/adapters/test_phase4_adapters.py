"""Phase 4 adapters: checkpoint persistence, todo tool, output store, audit log,
overflow detection, the line reader and Ctrl+C cancellation in the REPL."""

import asyncio
import json
import signal

from tests.adapters.test_persistence import history
from tracecode.adapters.cli import LineReader
from tracecode.adapters.cli.repl import describe_context, run_once
from tracecode.adapters.llm._errors import is_context_overflow
from tracecode.adapters.llm.anthropic_llm import to_anthropic_messages
from tracecode.adapters.llm.deepseek_llm import to_deepseek_messages
from tracecode.adapters.llm.fake_llm import FakeLLM, call_tools, reply
from tracecode.adapters.observability import PermissionAuditLog
from tracecode.adapters.persistence import JsonlSessionRepository
from tracecode.adapters.tools import TodoWriteTool, Workspace, WorkspaceOutputStore, default_tools
from tracecode.application import AgentLoop, ToolCheck, ToolContext, ToolRegistry, context_messages
from tracecode.domain import (
    Checkpoint,
    Decision,
    Effect,
    Session,
    ToolCall,
    ToolOutput,
    ToolSpec,
    TurnOutcome,
)

CTX = ToolContext("call_1", "s1")


# ---------------------------------------------------------- persistence


def test_checkpoints_persist_and_the_view_serializes_byte_identically(tmp_path):
    r = JsonlSessionRepository(tmp_path / "sessions")
    s = Session.restore("abc", history())
    r.sync(s)
    s.add_checkpoint(Checkpoint(3, "summary of the first three", created_at=12.5, reason="auto", tokens_before=999))
    r.sync(s)
    r.sync(s)  # idempotent
    lines = (tmp_path / "sessions" / "abc.jsonl").read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["type"] for line in lines].count("checkpoint") == 1

    loaded = JsonlSessionRepository(tmp_path / "sessions").load("abc")
    assert loaded.checkpoints == s.checkpoints and loaded.messages == s.messages
    view, original = context_messages(loaded), context_messages(s)
    assert to_anthropic_messages(view) == to_anthropic_messages(original)
    assert to_deepseek_messages("sys", view) == to_deepseek_messages("sys", original)
    # The kept DeepSeek turn still carries its reasoning (required when tools are present).
    assert to_deepseek_messages("sys", view)[2]["reasoning_content"]


def test_old_readers_ignore_checkpoint_records(tmp_path):
    r = JsonlSessionRepository(tmp_path / "sessions")
    s = Session.restore("abc", history())
    s.add_checkpoint(Checkpoint(3, "sum"))
    r.sync(s)
    sid, messages = r.read_messages("abc")
    assert messages == list(s.messages)
    assert r.list_sessions()[0].message_count == len(s)


# ----------------------------------------------------------------- tools


async def test_todo_write_validates_and_renders_the_plan():
    tool = TodoWriteTool()
    ok = await tool.run({"items": [{"content": "read", "status": "done"},
                                   {"content": "fix", "status": "in_progress"}]}, CTX)
    assert not ok.is_error and ok.content == "Plan updated (1/2 done).\n[x] read\n[>] fix"
    bad = await tool.run({"items": [{"content": "a", "status": "in_progress"},
                                    {"content": "b", "status": "in_progress"}]}, CTX)
    assert bad.is_error and "one item" in bad.content
    assert (await tool.run({"items": []}, CTX)).content == "Plan cleared."
    assert tool.spec.effect is Effect.READ_ONLY


def test_default_tools_switches(tmp_path):
    names = {t.spec.name for t in default_tools(Workspace(tmp_path), planning=True)}
    assert "todo_write" in names
    assert "todo_write" not in {t.spec.name for t in default_tools(Workspace(tmp_path))}
    read = next(t for t in default_tools(Workspace(tmp_path)) if t.spec.name == "read_file")
    assert read.spec.offload is False


async def test_read_file_pages_by_characters(tmp_path):
    (tmp_path / "wide.txt").write_text("\n".join("x" * 1000 for _ in range(100)), encoding="utf-8")
    read = next(t for t in default_tools(Workspace(tmp_path)) if t.spec.name == "read_file")
    out = await read.run({"path": "wide.txt"}, CTX)
    assert len(out.content) < 42_000 and "continue with offset=" in out.content


def test_output_store_writes_inside_the_protected_dir(tmp_path):
    store = WorkspaceOutputStore(tmp_path)
    path = store.save("toolu_01/../x", "full output")
    assert path == ".tracecode/outputs/toolu_01_.._x.txt"
    assert (tmp_path / path).read_text(encoding="utf-8") == "full output"
    assert (tmp_path / ".tracecode/outputs/.gitignore").read_text(encoding="utf-8") == "*\n"


async def test_offloaded_file_is_readable_but_not_writable_by_the_agent(tmp_path):
    store = WorkspaceOutputStore(tmp_path)
    path = store.save("c1", "\n".join(f"row {i}" for i in range(10)))
    tools = {t.spec.name: t for t in default_tools(Workspace(tmp_path))}
    page = await tools["read_file"].run({"path": path, "offset": 5, "limit": 2}, CTX)
    assert "row 4" in page.content and "row 6" not in page.content
    denied = await tools["write_file"].run({"path": path, "content": "x"}, CTX)
    assert denied.is_error


async def test_audit_log_records_permission_decisions(tmp_path):
    log = PermissionAuditLog(tmp_path / "audit.jsonl", clock=lambda: "T")
    shell = ToolSpec("shell", "", {}, Effect.DESTRUCTIVE, permission_key="command")
    read = ToolSpec("read_file", "", {}, Effect.READ_ONLY, permission_key="path")
    await log.before_tool(ToolCheck(ToolCall("c1", "shell", {"command": "git push"}), shell, "s1",
                                    Decision.DENY, "rule", "shell(git push*)"))
    await log.before_tool(ToolCheck(ToolCall("c2", "read_file", {"path": "a"}), read, "s1", Decision.ALLOW, "auto"))
    rows = [json.loads(x) for x in (tmp_path / "audit.jsonl").read_text(encoding="utf-8").splitlines()]
    assert rows == [{"ts": "T", "session_id": "s1", "call_id": "c1", "tool": "shell", "effect": "destructive",
                     "subject": "git push", "decision": "deny", "by": "rule", "rule": "shell(git push*)"}]


# --------------------------------------------------------------- errors


def test_context_overflow_messages_are_recognized():
    assert is_context_overflow(400, "prompt is too long: 210000 tokens > 200000 maximum")
    assert is_context_overflow(400, "This model's maximum context length is 131072 tokens. However, ...")
    assert not is_context_overflow(400, "invalid tool schema")
    assert not is_context_overflow(500, "prompt is too long")


# ------------------------------------------------------------------- CLI


async def test_line_reader_reuses_a_read_left_behind_by_cancellation():
    lines: asyncio.Queue = asyncio.Queue()
    loop = asyncio.get_running_loop()
    prompts = []

    def read(prompt):
        prompts.append(prompt)
        return asyncio.run_coroutine_threadsafe(lines.get(), loop).result()

    class Out:
        written = []

        def write(self, s):
            self.written.append(s)

        def flush(self):
            pass

    reader = LineReader(read, out=Out())
    first = asyncio.ensure_future(reader.readline("approve? "))
    await asyncio.sleep(0.05)
    first.cancel()  # e.g. Ctrl+C during an approval prompt
    second = asyncio.ensure_future(reader.readline(">>> "))
    await lines.put("hello")
    assert await second == "hello"
    assert prompts == ["approve? "] and Out.written == [">>> "]  # one reader thread, prompt re-printed


class Blocking:
    spec = ToolSpec("wait", "wait", {"type": "object"}, Effect.READ_ONLY)

    async def run(self, input, ctx):
        await asyncio.sleep(3600)
        return ToolOutput("never")


async def test_ctrl_c_cancels_the_turn_not_the_program(capsys):
    loop = AgentLoop(FakeLLM([call_tools(("wait", {}))]), ToolRegistry([Blocking()]))
    s = Session()
    previous = signal.getsignal(signal.SIGINT)
    asyncio.get_running_loop().call_later(0.05, signal.raise_signal, signal.SIGINT)
    assert await run_once(loop, s, "go") is False
    assert "turn cancelled" in capsys.readouterr().out
    assert s.pending_tool_calls() == () and s.messages[-1].tool_results[0].is_error
    assert signal.getsignal(signal.SIGINT) is previous  # handler restored
    # The session is still usable.
    loop.llm = FakeLLM([reply("fine")])
    assert (await loop.run_turn(s, "again")).outcome is TurnOutcome.DONE


def test_describe_context_reports_window_share():
    loop = AgentLoop(FakeLLM([]), ToolRegistry(), context_window=10_000)
    text = describe_context(loop, Session())
    assert "of 10,000" in text and "compaction is off" in text
