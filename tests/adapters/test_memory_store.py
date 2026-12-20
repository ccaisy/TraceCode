"""MemoryStorePort contract. Every store implementation is added to `store`'s params."""

import pytest

from tracecode.adapters.embedding import HashingEmbedding
from tracecode.adapters.memory import InMemoryMemoryStore, SqliteMemoryStore
from tracecode.application import MemoryNotFoundError, MemoryQuery
from tracecode.domain import (
    MemoryInvariantError,
    MemoryItem,
    MemoryKind,
    MemoryScope,
    MemoryStatus,
    rrf_fuse,
)

DAY = 86_400.0
T0 = 1_790_000_000.0


def mem(id: str, content: str, user: str = "u1", **kw) -> MemoryItem:
    kw.setdefault("created_at", T0)
    return MemoryItem(id=id, user_id=user, kind=kw.pop("kind", MemoryKind.FACT), content=content, **kw)


def q(text: str, **kw) -> MemoryQuery:
    kw.setdefault("user_id", "u1")
    kw.setdefault("workspace_id", None)
    kw.setdefault("now", T0 + DAY)
    return MemoryQuery(text=text, **kw)


@pytest.fixture(params=["memory", "sqlite"])
def store(request, tmp_path):
    if request.param == "memory":
        yield InMemoryMemoryStore()
        return
    s = SqliteMemoryStore(tmp_path / "memory.db", embedding_model=HashingEmbedding().name)
    yield s
    s.close()


class TestWritesAndReads:
    async def test_upsert_get_and_owner_isolation(self, store):
        await store.upsert(mem("m1", "prefers pytest"))
        assert (await store.get("u1", "m1")).content == "prefers pytest"
        assert await store.get("u2", "m1") is None
        with pytest.raises(MemoryNotFoundError):
            await store.retract("u2", "m1", T0)
        with pytest.raises(MemoryNotFoundError):
            await store.upsert(mem("m1", "hijack", user="u2"))

    async def test_list_by_scope_filters_workspace_and_inactive(self, store):
        await store.upsert(mem("a", "user level"))
        await store.upsert(
            mem("b", "run make test", kind=MemoryKind.PROCEDURE, scope=MemoryScope.WORKSPACE, workspace_id="ws1",
                created_at=T0 + 1)
        )
        await store.upsert(mem("c", "other ws", scope=MemoryScope.WORKSPACE, workspace_id="ws2"))
        await store.retract("u1", "a", T0 + 2)
        assert [m.id for m in await store.list_by_scope("u1", "ws1")] == ["b"]
        assert [m.id for m in await store.list_by_scope("u1", "ws1", include_inactive=True)] == ["b", "a"]


class TestVersioning:
    async def test_supersede_keeps_history_and_live_search_sees_only_new(self, store):
        await store.upsert(mem("old", "uses Python 3.11"))
        closed = await store.supersede(
            "u1", "old", mem("new", "upgraded to Python 3.12", created_at=T0 + 10 * DAY), now=T0 + 10 * DAY
        )
        assert closed.status is MemoryStatus.SUPERSEDED and closed.superseded_by == "new"
        assert (await store.get("u1", "old")).valid_to == T0 + 10 * DAY

        live = await store.search(q("Python", now=T0 + 11 * DAY))
        assert set(live.items) == {"new"}

        past = await store.search(q("Python", as_of=T0 + DAY, now=T0 + 11 * DAY))
        assert set(past.items) == {"old"}

        assert [m.id for m in await store.history("u1", "new")] == ["old", "new"]

    async def test_supersede_rejects_bad_transitions(self, store):
        await store.upsert(mem("a", "x"))
        await store.upsert(mem("b", "y"))
        with pytest.raises(MemoryInvariantError):
            await store.supersede("u1", "a", mem("b", "dup id"), now=T0)
        with pytest.raises(MemoryNotFoundError):
            await store.supersede("u1", "missing", mem("c", "z"), now=T0)
        assert (await store.get("u1", "a")).status is MemoryStatus.ACTIVE  # nothing half-applied

    async def test_retract_is_soft_and_restorable(self, store):
        await store.upsert(mem("m1", "likes tabs"))
        await store.retract("u1", "m1", T0 + 1)
        assert (await store.search(q("tabs"))).items == {}
        assert (await store.get("u1", "m1")).status is MemoryStatus.RETRACTED
        await store.restore("u1", "m1", T0 + 2)
        assert set((await store.search(q("tabs"))).items) == {"m1"}

    async def test_purge_removes_whole_lineage_only(self, store):
        await store.upsert(mem("a", "v1"))
        await store.supersede("u1", "a", mem("b", "v2", created_at=T0 + 1), now=T0 + 1)
        await store.upsert(mem("z", "unrelated"))
        assert await store.purge("u1", "b") == 2
        assert await store.get("u1", "a") is None and await store.get("u1", "b") is None
        assert await store.get("u1", "z") is not None
        with pytest.raises(MemoryNotFoundError):
            await store.purge("u1", "a")

    async def test_purge_all_by_user_or_workspace(self, store):
        await store.upsert(mem("a", "x"))
        await store.upsert(mem("b", "y", scope=MemoryScope.WORKSPACE, workspace_id="ws1"))
        await store.upsert(mem("c", "z", user="u2"))
        assert await store.purge_all("u1", workspace_id="ws1") == 1
        assert await store.purge_all("u1") == 1
        assert await store.get("u2", "c") is not None


class TestSearch:
    async def test_keyword_channel_matches_exact_codes_and_versions(self, store):
        await store.upsert(mem("a", "build fails with E1234 on CI"))
        await store.upsert(mem("b", "uses Python 3.12"))
        await store.upsert(mem("c", "uses Python 3.11"))
        assert (await store.search(q("E1234"))).ranked["bm25"] == ["a"]
        assert (await store.search(q("3.12"))).ranked["bm25"] == ["b"]

    async def test_keyword_channel_handles_chinese(self, store):
        await store.upsert(mem("a", "用户偏好用 pytest 写测试"))
        await store.upsert(mem("b", "部署前要先跑迁移"))
        assert (await store.search(q("测试框架"))).ranked["bm25"][0] == "a"

    async def test_vector_channel_and_fusion(self, store):
        emb = HashingEmbedding()
        texts = {"a": "prefers pytest fixtures", "b": "deploy with docker compose", "c": "pytest is the test runner"}
        vecs = await emb.embed(list(texts.values()))
        for (mid, text), v in zip(texts.items(), vecs, strict=True):
            await store.upsert(mem(mid, text), vector=v)
        [qv] = await emb.embed(["pytest"])
        hits = await store.search(q("pytest", vector=qv))
        assert set(hits.ranked) == {"bm25", "vector"}
        assert hits.ranked["vector"][-1] == "b"
        fused = [mid for mid, _ in rrf_fuse(hits.ranked)]
        assert set(fused[:2]) == {"a", "c"}
        assert set(hits.items) == set(fused)

    async def test_search_respects_scope_kind_ttl_and_top_n(self, store):
        await store.upsert(mem("u", "pytest user", kind=MemoryKind.PREFERENCE))
        await store.upsert(mem("w1", "pytest ws1", scope=MemoryScope.WORKSPACE, workspace_id="ws1"))
        await store.upsert(mem("w2", "pytest ws2", scope=MemoryScope.WORKSPACE, workspace_id="ws2"))
        await store.upsert(mem("e", "pytest episode", kind=MemoryKind.EPISODE, expires_at=T0 + 1))
        await store.upsert(mem("x", "pytest other user", user="u2"))
        hits = await store.search(q("pytest", workspace_id="ws1"))
        assert set(hits.items) == {"u", "w1"}
        only_prefs = await store.search(q("pytest", workspace_id="ws1", kinds=frozenset({MemoryKind.PREFERENCE})))
        assert set(only_prefs.items) == {"u"}
        assert len((await store.search(q("pytest", workspace_id="ws1", top_n=1))).ranked["bm25"]) == 1

    async def test_no_vector_means_no_vector_channel(self, store):
        await store.upsert(mem("a", "pytest"))
        assert set((await store.search(q("pytest"))).ranked) == {"bm25"}

    async def test_mark_used_updates_last_used_for_owner_only(self, store):
        await store.upsert(mem("a", "x"))
        await store.mark_used("u2", ["a"], T0 + 5)
        assert (await store.get("u1", "a")).last_used_at is None
        await store.mark_used("u1", ["a", "missing"], T0 + 5)
        assert (await store.get("u1", "a")).last_used_at == T0 + 5


class TestSqliteSpecifics:
    async def test_survives_reopen_with_history(self, tmp_path):
        path = tmp_path / "m.db"
        s = SqliteMemoryStore(path)
        await s.upsert(mem("a", "uses Python 3.11"))
        await s.supersede("u1", "a", mem("b", "uses Python 3.12", created_at=T0 + 1), now=T0 + 1)
        s.close()
        s = SqliteMemoryStore(path)
        assert [m.id for m in await s.history("u1", "a")] == ["a", "b"]
        assert (await s.get("u1", "a")) == mem(
            "a", "uses Python 3.11", status=MemoryStatus.SUPERSEDED, superseded_by="b",
            valid_to=T0 + 1, updated_at=T0 + 1,
        )
        s.close()

    async def test_fts_index_follows_purge(self, tmp_path):
        s = SqliteMemoryStore(tmp_path / "m.db")
        await s.upsert(mem("a", "deploy with docker compose"))
        await s.purge("u1", "a")
        await s.upsert(mem("b", "unrelated"))
        assert (await s.search(q("docker"))).ranked["bm25"] == []
        s.close()

    async def test_vectors_from_another_model_are_ignored_until_reembedded(self, tmp_path):
        path = tmp_path / "m.db"
        emb = HashingEmbedding()
        [v] = await emb.embed(["pytest"])
        old = SqliteMemoryStore(path, embedding_model="old-model")
        await old.upsert(mem("a", "pytest"), vector=v)
        old.close()
        s = SqliteMemoryStore(path, embedding_model=emb.name)
        assert (await s.search(q("x", vector=v))).ranked["vector"] == []
        assert s.ids_needing_embedding("u1") == ["a"]
        await s.upsert(await s.get("u1", "a"), vector=v)
        assert (await s.search(q("x", vector=v))).ranked["vector"] == ["a"]
        assert s.ids_needing_embedding("u1") == []
        s.close()

    async def test_python_cosine_fallback_matches_sqlite_vec(self, tmp_path, monkeypatch):
        emb = HashingEmbedding()
        texts = ["prefers pytest fixtures", "deploy with docker compose", "pytest is the test runner"]
        vecs = await emb.embed(texts)
        [qv] = await emb.embed(["pytest runner"])
        results = []
        for backend in ("native", "python"):
            if backend == "python":
                monkeypatch.setitem(__import__("sys").modules, "sqlite_vec", None)
            s = SqliteMemoryStore(tmp_path / f"{backend}.db", embedding_model=emb.name)
            assert s.vector_backend == ("sqlite-vec" if backend == "native" else "python")
            for i, (t, v) in enumerate(zip(texts, vecs, strict=True)):
                await s.upsert(mem(f"m{i}", t), vector=v)
            results.append((await s.search(q("", vector=qv))).ranked["vector"])
            s.close()
        assert results[0] == results[1]

    async def test_short_and_long_terms_combine(self, tmp_path):
        s = SqliteMemoryStore(tmp_path / "m.db")
        await s.upsert(mem("a", "CI 上的 pytest 很慢"))
        await s.upsert(mem("b", "本地 pytest 很快"))
        await s.upsert(mem("c", "CI uses GitHub Actions"))
        hits = (await s.search(q("CI 的 pytest"))).ranked["bm25"]
        assert hits[0] == "a" and set(hits) == {"a", "b", "c"}
        s.close()


class TestPhase3bStore:
    async def test_merge_is_atomic_and_keeps_lineage(self, store):
        await store.upsert(mem("a", "prefers pytest for tests"))
        await store.upsert(mem("b", "prefers pytest for unit tests", created_at=T0 + 1))
        closed = await store.merge("u1", ["a", "b"], mem("n", "prefers pytest", created_at=T0 + 2), now=T0 + 2)
        assert [c.superseded_by for c in closed] == ["n", "n"]
        assert set((await store.search(q("pytest"))).items) == {"n"}
        assert [m.id for m in await store.history("u1", "a")] == ["a", "b", "n"]
        assert await store.purge("u1", "n") == 3

    async def test_merge_failures_change_nothing(self, store):
        await store.upsert(mem("a", "x"))
        await store.upsert(mem("b", "y"))
        await store.retract("u1", "b", T0)
        with pytest.raises(MemoryInvariantError):  # b is not active
            await store.merge("u1", ["a", "b"], mem("n", "z"), now=T0)
        with pytest.raises(MemoryNotFoundError):
            await store.merge("u1", ["a", "missing"], mem("n", "z"), now=T0)
        assert (await store.get("u1", "a")).status is MemoryStatus.ACTIVE
        assert await store.get("u1", "n") is None

    async def test_mark_used_counts(self, store):
        await store.upsert(mem("a", "x"))
        await store.mark_used("u1", ["a"], T0 + 1)
        await store.mark_used("u1", ["a"], T0 + 2)
        got = await store.get("u1", "a")
        assert (got.use_count, got.last_used_at) == (2, T0 + 2)


async def test_sqlite_store_migrates_a_phase_3a_database(tmp_path):
    import sqlite3

    path = tmp_path / "old.db"
    db = sqlite3.connect(path)
    db.executescript("""
        CREATE TABLE memories (
            id TEXT PRIMARY KEY, user_id TEXT NOT NULL, kind TEXT NOT NULL, content TEXT NOT NULL,
            created_at REAL NOT NULL, scope TEXT NOT NULL, workspace_id TEXT, importance REAL NOT NULL,
            provenance TEXT NOT NULL, source_session TEXT, status TEXT NOT NULL, superseded_by TEXT,
            valid_from REAL NOT NULL, valid_to REAL, updated_at REAL NOT NULL, last_used_at REAL,
            expires_at REAL, embedding BLOB, embedding_model TEXT);
        INSERT INTO memories VALUES ('a', 'u1', 'fact', 'uses Python 3.11', 1, 'user', NULL, 0.5, 'user', NULL,
            'active', NULL, 1, NULL, 1, NULL, NULL, NULL, NULL);
    """)
    db.close()
    s = SqliteMemoryStore(path)
    item = await s.get("u1", "a")
    assert item.use_count == 0
    await s.mark_used("u1", ["a"], 5)
    assert (await s.get("u1", "a")).use_count == 1
    s.close()


class TestScoresAndTokenizers:
    async def test_scores_accompany_rankings(self, store):
        emb = HashingEmbedding()
        for mid, text in (("a", "prefers pytest fixtures"), ("b", "pytest")):
            [v] = await emb.embed([text])
            await store.upsert(mem(mid, text), vector=v)
        [qv] = await emb.embed(["pytest fixtures"])
        hits = await store.search(q("pytest fixtures", vector=qv))
        assert hits.scores["bm25"] == {"a": 1.0, "b": 0.5}
        assert set(hits.scores["vector"]) == {"a", "b"}
        assert hits.scores["vector"]["a"] > hits.scores["vector"]["b"] > 0


async def test_unicode61_tokenizer_misses_chinese_inside_runs(tmp_path):
    texts = {"a": "用户偏好用 pytest 写测试", "b": "uses Python 3.12", "c": "build fails with E1234"}
    found = {}
    for tok in ("trigram", "unicode61"):
        s = SqliteMemoryStore(tmp_path / f"{tok}.db", tokenizer=tok)
        assert s.tokenizer == tok
        for mid, text in texts.items():
            await s.upsert(mem(mid, text))
        found[tok] = {qq: (await s.search(q(qq))).ranked["bm25"] for qq in ("测试", "3.12", "E1234")}
        s.close()
    assert found["trigram"] == {"测试": ["a"], "3.12": ["b"], "E1234": ["c"]}
    assert found["unicode61"] == {"测试": [], "3.12": ["b"], "E1234": ["c"]}


def test_tokenizer_is_fixed_at_creation(tmp_path):
    SqliteMemoryStore(tmp_path / "m.db").close()
    with pytest.raises(ValueError, match="trigram tokenizer"):
        SqliteMemoryStore(tmp_path / "m.db", tokenizer="unicode61")
    with pytest.raises(ValueError, match="unknown tokenizer"):
        SqliteMemoryStore(tmp_path / "x.db", tokenizer="jieba")
