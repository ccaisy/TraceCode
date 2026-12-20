import itertools
import json

import pytest

from tracecode.adapters.cli import handle_memory_command, run_repl
from tracecode.adapters.embedding import HashingEmbedding
from tracecode.adapters.llm.fake_llm import FakeLLM, ManualClock, reply
from tracecode.adapters.memory import InMemoryMemoryStore
from tracecode.application import AgentLoop, Hook, MemoryCurator, MemoryService, ToolRegistry
from tracecode.domain import DEFAULT_PRIVACY_RULES, MemoryKind


def answers(*replies):
    asked = []

    async def confirm(question):
        asked.append(question)
        return replies[len(asked) - 1]

    confirm.asked = asked
    return confirm


@pytest.fixture
async def svc():
    ids = (f"m{i:03d}aaaa" for i in itertools.count(1))
    s = MemoryService(InMemoryMemoryStore(), user_id="u1", workspace_id="ws1", clock=ManualClock(),
                      new_id=lambda: next(ids))
    await s.remember("prefers pytest", MemoryKind.PREFERENCE)
    await s.remember("run make test", MemoryKind.PROCEDURE)
    return s


async def test_list_and_all(svc):
    await svc.forget("m001aaaa")
    out = await handle_memory_command(svc, "", answers())
    assert "run make test" in out and "prefers pytest" not in out
    out = await handle_memory_command(svc, "list --all", answers())
    assert "prefers pytest  [retracted; valid" in out
    assert await handle_memory_command(svc, "--all", answers()) == out


async def test_history_restore_by_prefix(svc):
    await svc.revise("m001aaaa", "prefers pytest with xdist")
    out = await handle_memory_command(svc, "history m001", answers())
    assert out.index("prefers pytest  [superseded") < out.index("prefers pytest with xdist")
    await svc.forget("m002aaaa")
    assert "(restored)" in await handle_memory_command(svc, "restore m002", answers())
    assert "cannot restore" in await handle_memory_command(svc, "restore m002", answers())
    assert "no memory matches" in await handle_memory_command(svc, "history zzzz", answers())
    assert "usage" in await handle_memory_command(svc, "history", answers())


async def test_forget_is_permanent_and_confirmed(svc):
    await svc.revise("m001aaaa", "v2")
    no = answers(False)
    assert await handle_memory_command(svc, "forget m001", no) == "(cancelled)"
    assert "2 version(s)" in no.asked[0]
    assert await handle_memory_command(svc, "forget m001", answers(True)) == "(deleted 2 rows)"
    assert await svc.get("m001aaaa") is None and await svc.get("m003aaaa") is None


async def test_clear_workspace_or_everything(svc):
    assert await handle_memory_command(svc, "clear --workspace", answers(True)) == "(deleted 1 memories)"
    confirm = answers(True)
    assert await handle_memory_command(svc, "clear", confirm) == "(deleted 1 memories)"
    assert "ALL your memories" in confirm.asked[0]


async def test_reindex_and_unknown(svc):
    assert "no embedding model" in await handle_memory_command(svc, "reindex", answers())
    svc.embedder = HashingEmbedding()
    assert "re-embedded 2 memories with hashing-64" in await handle_memory_command(svc, "reindex", answers())
    assert "/memory history <id>" in await handle_memory_command(svc, "frobnicate", answers())


async def test_consolidate_and_sweep(svc):
    assert "disabled" in await handle_memory_command(svc, "consolidate", answers())
    await svc.remember("prefers pytest for tests", MemoryKind.PREFERENCE)
    await svc.remember("prefers pytest for unit tests", MemoryKind.PREFERENCE)
    curator = MemoryCurator(svc, FakeLLM([reply(json.dumps({"groups": [
        {"group": 0, "merge": True, "content": "prefers pytest", "reason": "dup"}]}))]))
    out = await handle_memory_command(svc, "consolidate", answers(), curator)
    assert out.startswith("(merged m001aaaa, m003aaaa, m004aaaa -> ")
    assert "nothing merged" in await handle_memory_command(svc, "consolidate", answers(), curator)

    svc.privacy = ()
    await svc.remember("phone 13812345678")
    svc.privacy = DEFAULT_PRIVACY_RULES
    assert await handle_memory_command(svc, "sweep", answers(False)) == "(cancelled)"
    assert await handle_memory_command(svc, "sweep", answers(True)) == "(purged 1 rows; stored 1 redacted copies)"
    assert any(m.content == "phone [cn_phone]" for m in await svc.list())


async def test_repl_drains_background_work_on_exit(monkeypatch, capsys):
    class Observer(Hook):
        drained = False

        async def drain(self):
            Observer.drained = True

    def eof(_prompt=""):
        raise EOFError

    monkeypatch.setattr("builtins.input", eof)
    loop = AgentLoop(FakeLLM([]), ToolRegistry(), hooks=[Observer()])
    await run_repl(loop, "banner")
    assert Observer.drained
