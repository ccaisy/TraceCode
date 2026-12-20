import itertools
from datetime import UTC, datetime

import pytest

from tracecode.adapters.llm.fake_llm import FakeLLM, ManualClock, call_tools, reply
from tracecode.adapters.memory import InMemoryMemoryStore
from tracecode.adapters.tools import ForgetTool, RecallTool, RememberTool, memory_tools
from tracecode.application import AgentLoop, MemoryService, ToolRegistry
from tracecode.application.ports import ToolContext
from tracecode.domain import (
    Decision,
    MemoryKind,
    MemoryScope,
    MemoryStatus,
    PermissionPolicy,
    PermissionRule,
    Provenance,
    Session,
    ToolResultBlock,
    validate_input,
)

DAY = 86_400.0
CTX = ToolContext(call_id="c1", session_id="s1")


@pytest.fixture
def clock():
    return ManualClock()


@pytest.fixture
def svc(clock):
    ids = (f"m{i:03d}" for i in itertools.count(1))
    return MemoryService(InMemoryMemoryStore(), user_id="u1", workspace_id="ws1", clock=clock,
                         new_id=lambda: next(ids))


async def test_remember_records_provenance_session_and_valid_time(svc, clock):
    out = await RememberTool(svc).run(
        {"content": "uses Python 3.12", "kind": "fact", "valid_since": "2026-08-01"}, CTX
    )
    assert not out.is_error and out.content.startswith("saved [mem:m001] fact (since 2026-08-01)")
    item = await svc.get("m001")
    assert item.provenance is Provenance.MODEL and item.source_session == "s1"
    assert item.created_at == clock.wall() and item.valid_from < item.created_at


async def test_remember_procedure_defaults_to_workspace(svc):
    await RememberTool(svc).run({"content": "run make test", "kind": "procedure"}, CTX)
    item = await svc.get("m001")
    assert item.kind is MemoryKind.PROCEDURE and item.scope is MemoryScope.WORKSPACE


async def test_remember_with_replaces_versions_instead_of_duplicating(svc, clock):
    await svc.remember("uses Python 3.11", importance=0.9)
    clock.advance(DAY)
    out = await RememberTool(svc).run({"content": "upgraded to Python 3.12", "replaces": "m001"}, CTX)
    assert "replaces m001" in out.content
    assert (await svc.get("m001")).status is MemoryStatus.SUPERSEDED
    assert (await svc.get("m002")).importance == 0.9  # inherited when not given
    out = await RememberTool(svc).run({"content": "x", "replaces": "m002", "importance": 0}, CTX)
    assert (await svc.get("m003")).importance == 0.0  # explicit zero is honoured


@pytest.mark.parametrize(
    "args, error",
    [
        ({"content": "  "}, "empty"),
        ({"content": "x", "valid_since": "last month"}, "valid_since must be a date"),
        ({"content": "x", "replaces": "nope"}, "no memory with id"),
    ],
)
async def test_remember_errors_are_results(svc, args, error):
    out = await RememberTool(svc).run(args, CTX)
    assert out.is_error and error in out.content


async def test_recall_lists_matches_and_point_in_time(svc, clock):
    start = clock.wall()
    await svc.remember("prefers unittest")
    clock.advance(40 * DAY)
    await svc.revise("m001", "prefers pytest")
    out = await RecallTool(svc).run({"query": "prefers"}, CTX)
    assert "[mem:m002]" in out.content and "m001" not in out.content
    day = datetime.fromtimestamp(start + DAY, UTC).strftime("%Y-%m-%d")
    past = await RecallTool(svc).run({"query": "prefers", "as_of": day}, CTX)
    assert "[mem:m001]" in past.content and "[superseded]" in past.content
    assert (await RecallTool(svc).run({"query": "docker"}, CTX)).content == "(no matching memories)"
    assert (await RecallTool(svc).run({"query": "x", "as_of": "soon"}, CTX)).is_error


async def test_forget_retracts_softly(svc):
    await svc.remember("likes tabs")
    out = await ForgetTool(svc).run({"id": "mem:m001"}, CTX)
    assert out.content == "retracted m001: likes tabs"
    assert (await svc.get("m001")).status is MemoryStatus.RETRACTED
    assert (await ForgetTool(svc).run({"id": "m001"}, CTX)).is_error  # already retracted
    assert (await ForgetTool(svc).run({"id": "zzz"}, CTX)).is_error


def test_schemas_validate_their_own_examples(svc):
    by_name = {t.spec.name: t.spec for t in memory_tools(svc)}
    assert validate_input(by_name["remember"].input_schema, {"content": "x", "kind": "procedure"}) == []
    assert validate_input(by_name["remember"].input_schema, {"content": "x", "kind": "secret"}) != []
    assert validate_input(by_name["recall"].input_schema, {"query": "x", "limit": 3}) == []


async def test_model_driven_remember_runs_without_approval_under_default_allow_rules(svc):
    allow = tuple(PermissionRule.parse(n, Decision.ALLOW) for n in ("remember", "forget"))
    llm = FakeLLM([call_tools(("remember", {"content": "prefers pytest", "kind": "preference"})), reply("noted")])
    loop = AgentLoop(llm, ToolRegistry(memory_tools(svc)), policy=PermissionPolicy(rules=allow))
    session = Session()
    await loop.run_turn(session, "I prefer pytest over unittest")
    [result] = [b for m in session.messages for b in m.blocks if isinstance(b, ToolResultBlock)]
    assert not result.is_error
    assert [m.content for m in await svc.list()] == ["prefers pytest"]
