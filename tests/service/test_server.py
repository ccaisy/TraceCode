"""The server composition root, end to end over HTTP with a scripted model."""

from __future__ import annotations

import pytest
from conftest import serve, sse_events

from tracecode.adapters.llm.fake_llm import FakeLLM, LoadTestLLM, call_tools, reply
from tracecode.server import ServerConfig, create_server_app, load_server_config

A = {"Authorization": "Bearer ka"}
B = {"Authorization": "Bearer kb"}


def config(tmp_path, **kw) -> ServerConfig:
    defaults = dict(data=tmp_path / "data", api_keys="ka=acme:alice,kb=acme:bob", rate_per_minute=600,
                    approval_timeout_s=5)
    return ServerConfig(**{**defaults, **kw})


async def turn(c, sid, prompt, headers=A, answer=None):
    seen = []
    async with c.stream("POST", f"/sessions/{sid}/turns", json={"prompt": prompt}, headers=headers) as r:
        assert r.status_code == 200
        async for name, data in sse_events(r):
            seen.append((name, data))
            if name == "approval_required" and answer:
                await c.post(f"/approvals/{data['approval_id']}", json={"answer": answer}, headers=headers)
    return seen


async def test_owner_workspaces_traces_and_allow_always_across_turns(tmp_path):
    cfg = config(tmp_path)
    llm = FakeLLM([
        call_tools(("write_file", {"path": "a.txt", "content": "A"})), reply("wrote a"),
        call_tools(("write_file", {"path": "b.txt", "content": "B"})), reply("wrote b"),
        call_tools(("list_dir", {"path": "."})), reply("bob sees his own dir"),
    ])
    app = create_server_app(cfg, llm=llm)
    async with serve(app) as c:
        sid = (await c.post("/sessions", headers=A)).json()["id"]
        first = await turn(c, sid, "write a", answer="allow_always")
        assert "approval_required" in [n for n, _ in first]
        second = await turn(c, sid, "write b")
        assert "approval_required" not in [n for n, _ in second]  # "always" outlived the turn
        assert (cfg.data / "workspaces/acme/alice/a.txt").read_text() == "A"
        assert (cfg.data / "workspaces/acme/alice/b.txt").read_text() == "B"
        assert len(list((cfg.data / "traces/acme/alice").glob("*.jsonl"))) == 1
        assert (cfg.data / "sessions/acme/alice" / f"{sid}.jsonl").is_file()

        bob_sid = (await c.post("/sessions", headers=B)).json()["id"]
        seen = dict(await turn(c, bob_sid, "list", headers=B))
        assert "a.txt" not in seen["tool_call_finished"]["output"]["content"]  # Bob's workspace is his own
        tools = {t.name for t in llm.requests[0].tools}
        assert "shell" not in tools and {"remember", "recall"} <= tools  # multi-user: shell off unless configured


async def test_loadtest_provider_runs_a_tool_turn(tmp_path):
    cfg = config(tmp_path, provider="loadtest", memory=False)
    app = create_server_app(cfg, llm=LoadTestLLM(ttft_s=0, tokens_per_s=0, reply_tokens=3))
    async with serve(app) as c:
        sid = (await c.post("/sessions", headers=A)).json()["id"]
        seen = await turn(c, sid, "[tool] look")
        names = [n for n, _ in seen]
        assert names.count("model_call_finished") == 2 and "tool_call_finished" in names
        assert seen[-1][1]["outcome"] == "done"


def test_config_needs_api_keys(tmp_path):
    with pytest.raises(ValueError, match="no API keys"):
        create_server_app(config(tmp_path, api_keys=""))


def test_load_server_config_reads_env(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)  # no .env here
    monkeypatch.setenv("TRACECODE_DATA", str(tmp_path / "d"))
    monkeypatch.setenv("TRACECODE_REDIS_URL", "redis://r:6379/0")
    monkeypatch.setenv("TRACECODE_SHELL", "docker")
    monkeypatch.setenv("TRACECODE_MEMORY", "off")
    cfg, host, port = load_server_config(["--port", "9000", "--provider", "loadtest"])
    assert (cfg.data, cfg.redis_url, cfg.shell, cfg.memory, cfg.provider, port) == \
        (tmp_path / "d", "redis://r:6379/0", "docker", False, "loadtest", 9000)


# --- local single-user mode ------------------------------------------------------------------------------------------

async def test_local_mode_works_in_the_project_with_a_host_shell(tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    (project / "README.md").write_text("hi")
    cfg = config(tmp_path, api_keys="ka=acme:alice,ka2=acme:alice", local_workspace=project)  # one user, two keys
    assert cfg.shell_mode == "host"
    llm = FakeLLM([call_tools(("list_dir", {"path": "."})), reply("found it")])
    app = create_server_app(cfg, llm=llm)
    async with serve(app) as c:
        info = (await c.get("/info", headers=A)).json()
        assert info == {"user": "alice", "tenant": "acme", "mode": "local", "workspace": str(project),
                        "shell": "host", "provider": llm.name, "model": llm.model}
        sid = (await c.post("/sessions", headers=A)).json()["id"]
        seen = dict(await turn(c, sid, "list"))
        assert "README.md" in seen["tool_call_finished"]["output"]["content"]  # the project, not data/workspaces
        assert not (cfg.data / "workspaces").exists()
        request = llm.requests[0]
        assert "shell" in {t.name for t in request.tools}
        assert str(project) in request.system and "runs commands in the workspace on the user's machine" \
            in request.system


async def test_multi_user_mode_hides_the_path_and_has_no_shell_by_default(tmp_path):
    cfg = config(tmp_path)
    assert cfg.shell == "auto" and cfg.shell_mode == "none"
    llm = FakeLLM([reply("ok")])
    app = create_server_app(cfg, llm=llm)
    async with serve(app) as c:
        info = (await c.get("/info", headers=B)).json()
        assert (info["mode"], info["workspace"], info["shell"], info["user"]) == ("multi-user", None, "none", "bob")
        assert (await c.get("/info")).status_code == 401
        sid = (await c.post("/sessions", headers=A)).json()["id"]
        await turn(c, sid, "hi")
        system = llm.requests[0].system
        assert "private directory" in system and "There is no shell tool" in system and str(cfg.data) not in system


def test_local_mode_refuses_several_users_or_a_missing_directory(tmp_path):
    with pytest.raises(ValueError, match="serves one user.*acme:alice, acme:bob"):
        create_server_app(config(tmp_path, local_workspace=tmp_path))
    with pytest.raises(ValueError, match="not a directory"):
        create_server_app(config(tmp_path, api_keys="ka=acme:alice", local_workspace=tmp_path / "nope"))


def test_load_server_config_local_mode(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("TRACECODE_SHELL", raising=False)
    monkeypatch.delenv("TRACECODE_WORKSPACE", raising=False)
    cfg, _, _ = load_server_config([])
    assert (cfg.local, cfg.shell, cfg.shell_mode) == (False, "auto", "none")
    cfg, _, _ = load_server_config(["--workspace", "."])
    assert (cfg.local_workspace, cfg.shell_mode) == (tmp_path.resolve(), "host")
    assert cfg.settings_files[-1] == tmp_path.resolve() / ".tracecode" / "settings.json"
    monkeypatch.setenv("TRACECODE_WORKSPACE", str(tmp_path))
    cfg, _, _ = load_server_config(["--shell", "none"])
    assert (cfg.local, cfg.shell_mode) == (True, "none")  # an explicit choice wins


async def test_subagents_over_http_stream_progress_and_nest_in_the_trace(tmp_path):
    from tracecode.adapters.observability import JsonlTraceStore

    cfg = config(tmp_path, memory=False)
    llm = FakeLLM([
        call_tools(("spawn_agent", {"task": "list the workspace", "role": "explorer"})),
        call_tools(("list_dir", {"path": "."}), text="child text is not streamed"),
        reply("the workspace is empty"),
        reply("my sub-agent says it is empty"),
    ])
    app = create_server_app(cfg, llm=llm)
    async with serve(app) as c:
        sid = (await c.post("/sessions", headers=A)).json()["id"]
        seen = await turn(c, sid, "what is in the workspace?")
    sub = [d for n, d in seen if n == "subagent_event"]
    assert [d["name"] for d in sub] == ["turn_started", "model_call_started", "model_call_finished",
                                        "tool_call_started", "tool_call_finished", "model_call_started",
                                        "model_call_finished", "turn_finished"]
    assert {d["agent"] for d in sub} == {"explorer-1"} and sub[0]["role"] == "explorer" and sub[0]["depth"] == 1
    assert all("child text" not in str(d) for n, d in seen if n == "text_delta")
    spawned = next(d for n, d in seen if n == "tool_call_finished" and d["call"]["name"] == "spawn_agent")
    assert spawned["output"]["content"].endswith("the workspace is empty")
    assert seen[-1][1]["usage"]["input_tokens"] == 40  # 2 main + 2 sub-agent calls
    child_system = llm.requests[1].system
    assert "sub-agent" in child_system and "private directory" in child_system  # the workspace note is kept
    assert "spawn_agent" in llm.requests[0].system  # the delegation note
    [trace] = JsonlTraceStore(cfg.data / "traces/acme/alice").load(sid)
    assert [s.attributes["role"] for s in trace.subagents()] == ["explorer"]


async def test_agents_can_be_switched_off(tmp_path):
    cfg = config(tmp_path, memory=False, agents=False)
    llm = FakeLLM([reply("hi")])
    app = create_server_app(cfg, llm=llm)
    async with serve(app) as c:
        sid = (await c.post("/sessions", headers=A)).json()["id"]
        await turn(c, sid, "hello")
    assert "spawn_agent" not in {t.name for t in llm.requests[0].tools}
