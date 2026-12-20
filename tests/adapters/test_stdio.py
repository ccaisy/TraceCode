"""The local TUI's stdio protocol: JSON lines in, JSON lines out (adapters/stdio)."""

import asyncio
import io
import json
import os
import subprocess
import sys

import pytest

from tracecode.adapters.llm.fake_llm import FakeLLM, call_tools, reply
from tracecode.adapters.stdio import LineWriter, StdioApproval, StdioEventSink, StdioOptions, StdioServer
from tracecode.bootstrap import Config, build_agent, build_memory, build_store, close_memory
from tracecode.domain import Session


class Pipe:
    """Both ends of one UI connection: `send` writes a command line, `wait` reads messages."""

    def __init__(self) -> None:
        self.buffer = io.BytesIO()
        self.out = LineWriter(self.buffer)
        self.lines: asyncio.Queue[bytes | None] = asyncio.Queue()
        self.read = 0
        self.seen: list[dict] = []
        self._ids = 0

    async def incoming(self):
        while (line := await self.lines.get()) is not None:
            yield line

    def send(self, op: str, **fields) -> int:
        self._ids += 1
        self.lines.put_nowait(json.dumps({"id": self._ids, "op": op, **fields}).encode() + b"\n")
        return self._ids

    def raw(self, line: bytes) -> None:
        self.lines.put_nowait(line)

    def close(self) -> None:
        self.lines.put_nowait(None)

    def _drain(self) -> None:
        data = self.buffer.getvalue()
        for line in data[self.read:].splitlines():
            self.seen.append(json.loads(line))
        self.read = len(data)

    async def wait(self, match, timeout: float = 5.0) -> dict:
        """The first message (since the last wait) that `match` accepts."""
        deadline = asyncio.get_running_loop().time() + timeout
        start = getattr(self, "_cursor", 0)
        while True:
            self._drain()
            for i in range(start, len(self.seen)):
                if match(self.seen[i]):
                    self._cursor = i + 1
                    return self.seen[i]
            if asyncio.get_running_loop().time() > deadline:
                raise AssertionError(f"no matching message in {self.seen[start:]}")
            await asyncio.sleep(0.005)

    async def reply(self, request_id: int) -> dict:
        return await self.wait(lambda m: m["type"] == "reply" and m["id"] == request_id)

    async def event(self, name: str) -> dict:
        return (await self.wait(lambda m: m["type"] == "event" and m["name"] == name))["data"]

    def events(self) -> list[str]:
        self._drain()
        return [m["name"] for m in self.seen if m["type"] == "event"]


def serve(tmp_path, script, *, memory=None, session=None):
    cfg = Config(home=tmp_path / "home", workspace=tmp_path, memory=memory is not None, trace=False)
    pipe = Pipe()
    approval = StdioApproval(pipe.out)
    store = build_store(cfg)
    agent = build_agent(cfg, llm=FakeLLM(script), store=store, memory=memory,
                        sink=StdioEventSink(pipe.out), approval=approval)
    server = StdioServer(agent, session or Session(), pipe.out, approval, StdioOptions({"workspace": str(tmp_path)}),
                         store=store, memory=memory)
    task = asyncio.ensure_future(server.serve(pipe.incoming()))
    return pipe, server, task, store


async def test_turn_with_approval_streams_events_then_replies(tmp_path):
    script = [call_tools(("write_file", {"path": "a.txt", "content": "hi"})), reply("written")]
    pipe, server, task, store = serve(tmp_path, script)
    ready = await pipe.wait(lambda m: m["type"] == "ready")
    assert ready["protocol"] == 1 and ready["workspace"] == str(tmp_path)
    assert ready["session"] == {"id": server.session.id, "messages": []}
    assert {"help", "new", "sessions", "resume", "compact", "context", "plan"} <= set(ready["commands"])

    turn = pipe.send("turn", prompt="write a.txt")
    asked = await pipe.event("approval_required")
    assert asked["call"]["name"] == "write_file" and asked["effect"] and "raw" not in asked["call"]
    pipe.send("answer", approval_id=asked["approval_id"], answer="allow_once")
    done = await pipe.reply(turn)
    assert done["ok"] and done["data"]["outcome"] == "done" and done["data"]["steps"] == 2
    assert (tmp_path / "a.txt").read_text() == "hi"
    names = pipe.events()
    assert names.index("approval_closed") < names.index("tool_call_finished") < names.index("turn_finished")
    assert "text_delta" in names
    assert len(store.load(server.session.id)) == 4  # saved like the REPL's sessions

    pipe.close()
    await task


async def test_cancel_while_waiting_for_approval_closes_the_call(tmp_path):
    script = [call_tools(("write_file", {"path": "a.txt", "content": "hi"})), reply("next turn")]
    pipe, server, task, _ = serve(tmp_path, script)
    turn = pipe.send("turn", prompt="write it")
    asked = await pipe.event("approval_required")
    busy = pipe.send("turn", prompt="again")
    assert (await pipe.reply(busy))["error"]["type"] == "busy"

    cancel = pipe.send("cancel")
    assert (await pipe.reply(cancel))["data"] == {"cancelled": True}
    assert (await pipe.event("turn_finished"))["outcome"] == "cancelled"  # events come before the reply
    stopped = await pipe.reply(turn)
    assert not stopped["ok"] and stopped["error"]["type"] == "cancelled"
    late = pipe.send("answer", approval_id=asked["approval_id"], answer="allow_once")
    assert (await pipe.reply(late))["error"]["type"] == "not_found"
    assert not (tmp_path / "a.txt").exists()

    again = pipe.send("turn", prompt="hello")
    assert (await pipe.reply(again))["ok"]
    assert server.session.messages[2].blocks[0].is_error  # the dangling call got an error result
    pipe.close()
    await task


async def test_bad_requests_get_error_replies(tmp_path):
    pipe, _, task, _ = serve(tmp_path, [])
    pipe.raw(b"{not json\n")
    assert (await pipe.wait(lambda m: m["type"] == "reply"))["error"]["type"] == "bad_request"
    for op, fields, kind in [
        ("dance", {}, "bad_request"),
        ("turn", {"prompt": "  "}, "bad_request"),
        ("answer", {"approval_id": "x", "answer": "maybe"}, "bad_request"),
        ("answer", {"approval_id": "x", "answer": "deny"}, "not_found"),
        ("confirm", {"confirm_id": "x", "yes": True}, "not_found"),
        ("command", {"text": "/nope"}, "unknown_command"),
    ]:
        assert (await pipe.reply(pipe.send(op, **fields)))["error"]["type"] == kind, op
    assert (await pipe.reply(pipe.send("cancel")))["data"] == {"cancelled": False}
    pipe.close()
    await task


async def test_commands_switch_sessions(tmp_path):
    pipe, server, task, store = serve(tmp_path, [reply("first answer")])
    first = server.session.id
    assert (await pipe.reply(pipe.send("turn", prompt="first question")))["ok"]

    help_text = (await pipe.reply(pipe.send("command", text="/help")))["data"]["text"]
    assert "/compact" in help_text
    assert "messages 2" in (await pipe.reply(pipe.send("command", text="/context")))["data"]["text"]
    assert "no plan" in (await pipe.reply(pipe.send("command", text="/plan")))["data"]["text"]

    new = (await pipe.reply(pipe.send("command", text="/new")))["data"]
    assert new["session"]["id"] != first and new["session"]["messages"] == []
    assert first[:8] in (await pipe.reply(pipe.send("command", text="/sessions")))["data"]["text"]

    resumed = (await pipe.reply(pipe.send("command", text=f"/resume {first[:6]}")))["data"]
    assert resumed["session"]["id"] == first
    texts = [b["text"] for m in resumed["session"]["messages"] for b in m["blocks"] if b["type"] == "text"]
    assert texts == ["first question", "first answer"]
    assert all("raw" not in b for m in resumed["session"]["messages"] for b in m["blocks"])
    missing = await pipe.reply(pipe.send("command", text="/resume zzzz"))
    assert missing["error"]["type"] == "not_found" and server.session.id == first
    pipe.close()
    await task


async def test_memory_command_asks_the_ui_to_confirm(tmp_path):
    memory = build_memory(Config(home=tmp_path / "home", workspace=tmp_path))
    try:
        pipe, _, task, _ = serve(tmp_path, [], memory=memory)
        ready = await pipe.wait(lambda m: m["type"] == "ready")
        assert "memory" in ready["commands"]
        clear = pipe.send("command", text="/memory clear")
        question = await pipe.event("confirm_required")
        assert "delete" in question["question"]
        pipe.send("confirm", confirm_id=question["confirm_id"], yes=False)
        assert (await pipe.reply(clear))["data"]["text"] == "(cancelled)"
        pipe.close()
        await task
    finally:
        close_memory(memory)


async def test_eof_cancels_the_running_turn(tmp_path):
    pipe, server, task, store = serve(tmp_path, [call_tools(("write_file", {"path": "a.txt", "content": "x"}))])
    turn = pipe.send("turn", prompt="go")
    await pipe.event("approval_required")
    pipe.close()
    await asyncio.wait_for(task, 5)
    assert (await pipe.reply(turn))["error"]["type"] == "cancelled"
    assert len(store.load(server.session.id)) == 3  # prompt, call, "not executed" result


def run_stdio(tmp_path, env_extra, stdin=b""):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("TRACECODE_", "DEEPSEEK_", "ANTHROPIC_"))}
    env.update({"TRACECODE_HOME": str(tmp_path / "home"), "TRACECODE_MEMORY": "off", **env_extra})
    return subprocess.run(
        [sys.executable, "-m", "tracecode", "--stdio", "--workspace", str(tmp_path)],
        input=stdin, capture_output=True, cwd=tmp_path, env=env, timeout=60, check=False,
    )


@pytest.mark.parametrize("key", [None, "sk-test"])
def test_process_stdout_carries_only_protocol_lines(tmp_path, key):
    done = run_stdio(tmp_path, {"DEEPSEEK_API_KEY": key} if key else {})
    lines = [json.loads(line) for line in done.stdout.splitlines()]
    if key is None:  # no API key: one fatal line, the details on stderr
        assert done.returncode == 2 and [m["type"] for m in lines] == ["fatal"]
        assert b"config error" in done.stderr
    else:  # stdin closed at once: ready, then a clean exit
        assert done.returncode == 0, done.stderr
        assert [m["type"] for m in lines] == ["ready"]
        assert lines[0]["workspace"] == str(tmp_path.resolve()) and lines[0]["shell"] == "host"
        assert lines[0]["provider"] == "deepseek" and lines[0]["model"]
