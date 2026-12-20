import dataclasses
import json

import pytest

from tracecode.adapters.llm.fake_llm import FakeLLM, reply
from tracecode.application import FanoutSink, SessionNotFoundError
from tracecode.bootstrap import (
    LATEST,
    MEMORY_ALLOW_RULES,
    Config,
    build_agent,
    build_curator,
    build_embedder,
    build_memory,
    build_store,
    build_tracing,
    load_config,
    load_memory_settings,
    load_permission_rules,
    load_prices,
    resume_session,
)
from tracecode.domain import Decision, MemoryKind, Message, ModelPrice, PermissionRule, Session


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def test_permission_rules_from_user_and_workspace_settings(tmp_path):
    user, project = tmp_path / "home" / "settings.json", tmp_path / "ws" / ".tracecode" / "settings.json"
    write(user, {"permissions": {"deny": ["shell(rm *)"]}})
    write(project, {"permissions": {"allow": ["shell(git status*)"], "ask": ["read_file(.env*)"]}})
    rules = load_permission_rules([user, project, tmp_path / "missing.json"])
    assert rules == (
        PermissionRule("shell", "rm *", Decision.DENY),
        PermissionRule("shell", "git status*", Decision.ALLOW),
        PermissionRule("read_file", ".env*", Decision.ASK),
    )


@pytest.mark.parametrize(
    "content, fragment",
    [
        ("{not json", "invalid JSON"),
        ({"permissions": []}, "must be an object"),
        ({"permissions": {"allwo": []}}, "unknown permissions key"),
        ({"permissions": {"allow": "shell"}}, "list of strings"),
        ({"permissions": {"allow": ["shell("]}}, "invalid permission rule"),
    ],
)
def test_invalid_settings_are_reported_with_the_file(tmp_path, content, fragment):
    path = tmp_path / "settings.json"
    path.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")
    with pytest.raises(ValueError, match=fragment) as info:
        load_permission_rules([path])
    assert str(path) in str(info.value)


def test_load_config_flags(monkeypatch, tmp_path):
    monkeypatch.setenv("TRACECODE_HOME", str(tmp_path))
    monkeypatch.delenv("TRACECODE_SAVE_SESSIONS", raising=False)
    cfg, _ = load_config(["--resume", "--max-retries", "5"])
    assert cfg.resume == LATEST and cfg.max_retries == 5 and cfg.home == tmp_path and cfg.save_sessions
    cfg, _ = load_config(["--resume", "abc", "--no-save"])
    assert cfg.resume == "abc" and not cfg.save_sessions
    cfg, _ = load_config([])
    assert cfg.resume is None


def test_resume_latest_and_by_id(tmp_path):
    cfg = Config(home=tmp_path / "home", workspace=tmp_path)
    store = build_store(cfg)
    assert resume_session(cfg, store).messages == ()  # no --resume: fresh session
    with pytest.raises(SessionNotFoundError):
        resume_session(Config(home=cfg.home, workspace=tmp_path, resume=LATEST), store)

    store.sync(Session.restore("abcdef", [Message.user_text("hi")]))
    assert resume_session(Config(home=cfg.home, workspace=tmp_path, resume=LATEST), store).id == "abcdef"
    assert resume_session(Config(home=cfg.home, workspace=tmp_path, resume="abc"), store).id == "abcdef"
    with pytest.raises(SessionNotFoundError):
        resume_session(Config(resume="abc", save_sessions=False), None)


def test_build_agent_wires_rules_retry_and_store(tmp_path):
    write(tmp_path / ".tracecode" / "settings.json", {"permissions": {"allow": ["shell(ls)"]}})
    cfg = Config(home=tmp_path / "home", workspace=tmp_path, max_retries=7)
    store = build_store(cfg)
    agent = build_agent(cfg, llm=FakeLLM([]), store=store)
    assert agent.policy.rules == (PermissionRule("shell", "ls", Decision.ALLOW),)
    assert agent.retry.max_retries == 7 and agent.store is store
    assert build_store(Config(save_sessions=False)) is None


def test_tracing_flags(monkeypatch, tmp_path):
    monkeypatch.setenv("TRACECODE_HOME", str(tmp_path))
    for var in ("TRACECODE_TRACE", "TRACECODE_OTEL", "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://collector:4318/")
    cfg, _ = load_config([])
    assert cfg.trace and not cfg.otel and cfg.otel_endpoint == "http://collector:4318/v1/traces"
    cfg, _ = load_config(["--no-trace", "--otel"])
    assert not cfg.trace and cfg.otel
    monkeypatch.setenv("TRACECODE_TRACE", "off")
    assert not load_config([])[0].trace


def test_prices_from_settings_override_defaults(tmp_path):
    user, project = tmp_path / "home" / "settings.json", tmp_path / "ws" / ".tracecode" / "settings.json"
    write(user, {"pricing": {"my-model": {"input": 1, "output": 2}}})
    write(project, {"pricing": {"deepseek-flash": {"input": 0.15, "output": 0.6, "cache_read": 0.003}}})
    prices = load_prices([user, project])
    assert prices["my-model"] == ModelPrice(1, 2, 1, 1)
    assert prices["deepseek-flash"].cache_read == 0.003 and "claude-opus-5-5" in prices
    write(project, {"pricing": {"x": {"input": 1}}})
    with pytest.raises(ValueError, match="pricing.x"):
        load_prices([project])


async def test_build_tracing_writes_traces_and_stats(tmp_path):
    cfg = Config(home=tmp_path / "home", workspace=tmp_path)
    assert cfg.trace_dir.parent == cfg.home / "traces"
    assert build_tracing(Config(trace=False)) is None
    tracing = build_tracing(cfg)
    agent = build_agent(cfg, llm=FakeLLM([reply("hi")]), tracing=tracing)
    assert isinstance(agent.events, FanoutSink) and agent.clock is tracing.tracer.clock
    session = Session()
    await agent.run_turn(session, "hello")
    assert (cfg.trace_dir / f"{session.id}.jsonl").is_file()
    assert "turns 1" in tracing.stats(session) and "step 1" in tracing.stats(session, True)
    tracing.close()


def test_memory_flags(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    for key in ("TRACECODE_MEMORY", "TRACECODE_MEMORY_INJECT", "TRACECODE_EMBEDDING", "TRACECODE_USER"):
        monkeypatch.delenv(key, raising=False)
    cfg, _ = load_config([])
    assert (cfg.memory, cfg.memory_inject, cfg.embedding, cfg.user_id) == (True, True, "none", "local")
    cfg, _ = load_config(["--no-memory", "--embedding", "api"])
    assert not cfg.memory and cfg.embedding == "api"
    monkeypatch.setenv("TRACECODE_MEMORY_INJECT", "off")
    monkeypatch.setenv("TRACECODE_EMBEDDING", "local")
    monkeypatch.setenv("TRACECODE_USER", "alice")
    cfg, _ = load_config([])
    assert (cfg.memory_inject, cfg.embedding, cfg.user_id) == (False, "local", "alice")


def test_api_embedding_needs_a_key(monkeypatch, tmp_path):
    monkeypatch.delenv("TRACECODE_EMBEDDING_API_KEY", raising=False)
    with pytest.raises(ValueError, match="TRACECODE_EMBEDDING_API_KEY"):
        build_embedder(Config(embedding="api", home=tmp_path))
    monkeypatch.setenv("TRACECODE_EMBEDDING_API_KEY", "k")
    emb = build_embedder(Config(embedding="api", home=tmp_path, embedding_model="bge-x"))
    assert emb.name == "bge-x"
    assert build_embedder(Config(home=tmp_path)) is None


async def test_build_agent_with_memory_registers_tools_provider_and_allow_rules(tmp_path, capsys):
    cfg = Config(home=tmp_path / "home", workspace=tmp_path / "ws")
    (tmp_path / "ws").mkdir()
    memory = build_memory(cfg)
    assert cfg.memory_db.exists()
    agent = build_agent(cfg, llm=FakeLLM([reply("ok")]), memory=memory)
    names = {s.name for s in agent.registry.specs()}
    assert {"recall", "remember", "forget"} <= names
    assert len(agent.context_providers) == 1
    assert set(MEMORY_ALLOW_RULES) <= set(agent.policy.rules)
    memory.notify("embedding unavailable")  # routed to the agent's event sink as a Notice
    assert "embedding unavailable" in capsys.readouterr().out
    memory.store.close()


async def test_memory_persists_across_builds_and_is_scoped_by_workspace(tmp_path):
    home = tmp_path / "home"
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    a = build_memory(Config(home=home, workspace=tmp_path / "a"))
    await a.remember("prefers pytest", MemoryKind.PREFERENCE)
    await a.remember("run make test", MemoryKind.PROCEDURE)
    a.store.close()
    b = build_memory(Config(home=home, workspace=tmp_path / "b"))
    assert [m.content for m in await b.list()] == ["prefers pytest"]
    b.store.close()
    a2 = build_memory(Config(home=home, workspace=tmp_path / "a"))
    assert {m.content for m in await a2.list()} == {"prefers pytest", "run make test"}
    a2.store.close()


def test_no_memory_means_no_memory_tools(tmp_path):
    cfg = Config(home=tmp_path, memory=False)
    assert build_memory(cfg) is None
    agent = build_agent(cfg, llm=FakeLLM([reply("ok")]))
    assert not {"recall", "remember", "forget"} & {s.name for s in agent.registry.specs()}
    assert agent.context_providers == ()


def test_memory_settings_from_files(tmp_path):
    user, project = tmp_path / "u.json", tmp_path / "p.json"
    write(user, {"memory": {"min_importance": 0.5, "episode_ttl_days": None,
                            "privacy": [{"name": "email", "action": "off"}]}})
    write(project, {"memory": {"consolidate_every": 0,
                               "privacy": [{"name": "codename", "pattern": "falcon", "action": "reject"}]}})
    s = load_memory_settings([user, project, tmp_path / "missing.json"])
    assert (s.min_importance, s.episode_ttl_days, s.consolidate_every) == (0.5, None, 0)
    names = {r.name for r in s.privacy}
    assert "email" not in names and "codename" in names and "api_key" in names


@pytest.mark.parametrize(
    "content, fragment",
    [
        ({"memory": []}, "must be an object"),
        ({"memory": {"min_importanc": 1}}, "unknown memory settings"),
        ({"memory": {"privacy": [{"pattern": "x"}]}}, "needs 'name' and 'action'"),
        ({"memory": {"privacy": [{"name": "x", "pattern": "(", "action": "reject"}]}}, "invalid pattern"),
        ({"memory": {"privacy": [{"name": "x", "pattern": "a", "action": "drop"}]}}, "memory:"),
    ],
)
def test_invalid_memory_settings(tmp_path, content, fragment):
    path = tmp_path / "settings.json"
    write(path, content)
    with pytest.raises(ValueError, match=fragment):
        load_memory_settings([path])


@pytest.mark.parametrize("provider, model", [("deepseek", "deepseek-flash"), ("anthropic", "claude-haiku-5-5")])
def test_curator_uses_a_cheap_model_at_low_effort(tmp_path, monkeypatch, provider, model):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "k")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    cfg = Config(provider=provider, home=tmp_path, workspace=tmp_path)
    memory = build_memory(cfg)
    curator = build_curator(cfg, memory)
    assert curator.llm.model == model
    assert build_curator(dataclasses.replace(cfg, memory_model="custom"), memory).llm.model == "custom"
    assert build_curator(dataclasses.replace(cfg, memory_extract=False), memory) is None
    assert build_curator(cfg, None) is None
    memory.store.close()


def test_build_agent_registers_the_curator_as_a_hook(tmp_path, capsys):
    cfg = Config(home=tmp_path, workspace=tmp_path)
    memory = build_memory(cfg)
    curator = build_curator(cfg, memory, llm=FakeLLM([]))
    agent = build_agent(cfg, llm=FakeLLM([reply("ok")]), memory=memory, curator=curator)
    assert curator in agent.hooks.hooks
    system = agent.context.build(Session()).system
    assert "long-term memory" in system and "saved automatically" in system
    plain = build_agent(dataclasses.replace(cfg, memory=False), llm=FakeLLM([]))
    assert "long-term memory" not in plain.context.build(Session()).system
    curator.notify("automatic memory update failed (x)")
    assert "automatic memory update failed" in capsys.readouterr().out
    memory.store.close()


def test_memory_extract_flag(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TRACECODE_MEMORY_EXTRACT", "off")
    monkeypatch.setenv("TRACECODE_MEMORY_MODEL", "deepseek-v4-pro")
    cfg, _ = load_config([])
    assert (cfg.memory_extract, cfg.memory_model) == (False, "deepseek-v4-pro")


# ------------------------------------------------------------- phase 4


def test_context_settings_merge_and_validate(tmp_path):
    from tracecode.bootstrap import ContextSettings, context_window, load_context_settings

    user, project = tmp_path / "u.json", tmp_path / "p.json"
    write(user, {"context": {"window": 64000, "compact_at": 0.6}})
    write(project, {"context": {"offload_chars": 5000}})
    settings = load_context_settings([user, project])
    assert settings == ContextSettings(window=64000, compact_at=0.6, keep_recent=0.15, offload_chars=5000)
    assert context_window(Config(), settings) == 64000
    assert context_window(Config(context_window=32000), settings) == 32000  # the flag wins
    assert context_window(Config(provider="anthropic"), ContextSettings()) == 200_000
    write(user, {"context": {"compact_at": 1.5}})
    with pytest.raises(ValueError, match="compact_at"):
        load_context_settings([user])
    write(user, {"context": {"windw": 1}})
    with pytest.raises(ValueError, match="unknown context settings"):
        load_context_settings([user])


def test_build_agent_wires_phase4_features(tmp_path):
    from tracecode.adapters.observability import PermissionAuditLog
    from tracecode.application import BudgetReminder, PlanReminder, ToolOutputOffloader

    cfg = Config(home=tmp_path / "home", workspace=tmp_path, memory=False)
    agent = build_agent(cfg, llm=FakeLLM([]))
    assert [type(h) for h in agent.hooks.hooks] == [ToolOutputOffloader, PermissionAuditLog]
    assert [type(r) for r in agent.reminders] == [BudgetReminder, PlanReminder]
    assert agent.compactor is not None and agent.compactor.llm is agent.llm
    assert agent.context_window == 128_000 and not agent.simulate_window
    assert agent.registry.get("todo_write") is not None
    system = agent.context.build(Session()).system
    assert "todo_write" in system and "<compacted-context>" in system

    off = dataclasses.replace(cfg, compact=False, planning=False, offload=False, audit=False)
    agent = build_agent(off, llm=FakeLLM([]))
    assert agent.hooks.hooks == () and agent.compactor is None and agent.registry.get("todo_write") is None
    assert "todo_write" not in agent.context.build(Session()).system


def test_phase4_flags(monkeypatch):
    for name in ("TRACECODE_CONTEXT_WINDOW", "TRACECODE_COMPACT", "TRACECODE_PLANNING"):
        monkeypatch.delenv(name, raising=False)
    cfg, _ = load_config(["--context-window", "50000", "--no-compact", "--no-plan"])
    assert (cfg.context_window, cfg.compact, cfg.planning, cfg.offload) == (50000, False, False, True)
    monkeypatch.setenv("TRACECODE_CONTEXT_WINDOW", "70000")
    monkeypatch.setenv("TRACECODE_OFFLOAD", "off")
    cfg, _ = load_config([])
    assert (cfg.context_window, cfg.compact, cfg.offload) == (70000, True, False)
