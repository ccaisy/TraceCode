"""SQLite MemoryStorePort: FTS5 (trigram) keyword channel + sqlite-vec vector channel.

Keyword channel. `query_terms` splits the query into ASCII words and Chinese
bigrams. Terms of 3+ characters go through the trigram FTS5 index (`MATCH`, which
gives BM25); shorter ones (most Chinese words, `ci`, `go`) cannot be indexed by
trigrams and fall back to `LIKE`. Rows rank by number of matched terms, then BM25.
Per-user stores are small, so the `LIKE` scan is cheap.

Vector channel. Vectors are float32 BLOBs on the row, tagged with the model that
produced them; only rows embedded by the store's current model are compared.
Distances come from sqlite-vec's `vec_distance_cosine` as a scalar function under
ordinary SQL filters (owner, scope, status), so filtering is exact. An ANN index
(vec0 KNN filters after the k nearest are picked, losing recall) is left to the
phase 5 vector database. If the extension cannot load, a pure Python function of
the same name is registered instead.

Calls are synchronous inside the async methods: local SQLite operations on a
personal store take well under a millisecond.
"""

from __future__ import annotations

import math
import sqlite3
import struct
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

from ...application.ports import MemoryHits, MemoryNotFoundError, MemoryQuery
from ...domain import (
    MemoryInvariantError,
    MemoryItem,
    MemoryKind,
    MemoryScope,
    MemoryStatus,
    Provenance,
    lineage,
    merge,
    query_terms,
    restore,
    retract,
    supersede,
)

_FIELDS = (
    "id", "user_id", "kind", "content", "created_at", "scope", "workspace_id", "importance", "provenance",
    "source_session", "status", "superseded_by", "valid_from", "valid_to", "updated_at", "last_used_at",
    "expires_at", "use_count",
)
_COLS = ", ".join(_FIELDS)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS memories (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at REAL NOT NULL,
    scope TEXT NOT NULL,
    workspace_id TEXT,
    importance REAL NOT NULL,
    provenance TEXT NOT NULL,
    source_session TEXT,
    status TEXT NOT NULL,
    superseded_by TEXT,
    valid_from REAL NOT NULL,
    valid_to REAL,
    updated_at REAL NOT NULL,
    last_used_at REAL,
    expires_at REAL,
    use_count INTEGER NOT NULL DEFAULT 0,
    embedding BLOB,
    embedding_model TEXT
);
CREATE INDEX IF NOT EXISTS memories_owner ON memories (user_id, status, workspace_id);
CREATE INDEX IF NOT EXISTS memories_successor ON memories (superseded_by);
CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
    content, content='memories', content_rowid='rowid', tokenize='{tokenizer}'
);
CREATE TRIGGER IF NOT EXISTS memories_ai AFTER INSERT ON memories BEGIN
    INSERT INTO memories_fts (rowid, content) VALUES (new.rowid, new.content);
END;
CREATE TRIGGER IF NOT EXISTS memories_ad AFTER DELETE ON memories BEGIN
    INSERT INTO memories_fts (memories_fts, rowid, content) VALUES ('delete', old.rowid, old.content);
END;
CREATE TRIGGER IF NOT EXISTS memories_au AFTER UPDATE OF content ON memories BEGIN
    INSERT INTO memories_fts (memories_fts, rowid, content) VALUES ('delete', old.rowid, old.content);
    INSERT INTO memories_fts (rowid, content) VALUES (new.rowid, new.content);
END;
"""


def _pack(vector: Sequence[float]) -> bytes:
    return struct.pack(f"{len(vector)}f", *vector)


def _py_cosine_distance(a: bytes | None, b: bytes | None) -> float | None:
    if a is None or b is None or len(a) != len(b):
        return None
    va = struct.unpack(f"{len(a) // 4}f", a)
    vb = struct.unpack(f"{len(b) // 4}f", b)
    dot = sum(x * y for x, y in zip(va, vb, strict=True))
    na = math.sqrt(sum(x * x for x in va))
    nb = math.sqrt(sum(y * y for y in vb))
    return 1.0 - dot / (na * nb) if na and nb else None


def _like_escape(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _fts_phrase(term: str) -> str:
    return '"' + term.replace('"', '""') + '"'


class SqliteMemoryStore:
    def __init__(self, path: Path | str, embedding_model: str | None = None, tokenizer: str = "trigram") -> None:
        """`embedding_model` names the model whose vectors this store compares;
        rows embedded by another model are skipped until re-embedded.

        `tokenizer` is fixed when the database is created: "trigram" (default) or
        "unicode61" (word tokens; Chinese runs stay whole - the 3c ablation)."""
        if tokenizer not in TOKENIZERS:
            raise ValueError(f"unknown tokenizer {tokenizer!r} (expected one of {', '.join(TOKENIZERS)})")
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.embedding_model = embedding_model
        self._db = sqlite3.connect(str(path), isolation_level=None)  # explicit transactions below
        self._db.row_factory = sqlite3.Row
        self.vector_backend = self._load_vec()
        self._db.executescript(_SCHEMA.replace("{tokenizer}", tokenizer))
        self._migrate()
        self.tokenizer = self._fts_tokenizer()
        if self.tokenizer != tokenizer:
            self._db.close()
            raise ValueError(f"{path} was created with the {self.tokenizer} tokenizer, not {tokenizer}")

    def close(self) -> None:
        self._db.close()

    def _migrate(self) -> None:
        """Add columns introduced after a database was created (3a -> 3b: use_count)."""
        columns = {r["name"] for r in self._db.execute("PRAGMA table_info(memories)")}
        if "use_count" not in columns:
            self._db.execute("ALTER TABLE memories ADD COLUMN use_count INTEGER NOT NULL DEFAULT 0")

    def _fts_tokenizer(self) -> str:
        row = self._db.execute("SELECT sql FROM sqlite_master WHERE name = 'memories_fts'").fetchone()
        return next((t for t in TOKENIZERS if f"tokenize='{t}'" in row["sql"]), "unknown")

    def _load_vec(self) -> str:
        try:
            import sqlite_vec

            self._db.enable_load_extension(True)
            try:
                sqlite_vec.load(self._db)
            finally:
                self._db.enable_load_extension(False)
            return "sqlite-vec"
        except Exception:  # missing wheel, or a Python built without extension loading
            self._db.create_function("vec_distance_cosine", 2, _py_cosine_distance, deterministic=True)
            return "python"

    # ---------------------------------------------------------------- writes

    async def upsert(self, item: MemoryItem, vector: Sequence[float] | None = None) -> None:
        with self._tx():
            owner = self._db.execute("SELECT user_id FROM memories WHERE id = ?", (item.id,)).fetchone()
            if owner is not None and owner["user_id"] != item.user_id:
                raise MemoryNotFoundError(item.id)  # never overwrite another user's row
            self._write(item, vector)

    async def supersede(
        self, user_id: str, old_id: str, new: MemoryItem, now: float, vector: Sequence[float] | None = None
    ) -> MemoryItem:
        with self._tx():
            old = self._owned(user_id, old_id)
            if self._db.execute("SELECT 1 FROM memories WHERE id = ?", (new.id,)).fetchone():
                raise MemoryInvariantError(f"replacement id {new.id} already exists")
            closed, new = supersede(old, new, now)
            self._write(closed, None)
            self._write(new, vector)
        return closed

    async def merge(
        self, user_id: str, old_ids: Sequence[str], new: MemoryItem, now: float,
        vector: Sequence[float] | None = None,
    ) -> list[MemoryItem]:
        with self._tx():
            olds = [self._owned(user_id, mid) for mid in old_ids]
            if self._db.execute("SELECT 1 FROM memories WHERE id = ?", (new.id,)).fetchone():
                raise MemoryInvariantError(f"replacement id {new.id} already exists")
            closed = merge(olds, new, now)
            for c in closed:
                self._write(c, None)
            self._write(new, vector)
        return closed

    async def retract(self, user_id: str, memory_id: str, now: float) -> MemoryItem:
        with self._tx():
            item = retract(self._owned(user_id, memory_id), now)
            self._write(item, None)
        return item

    async def restore(self, user_id: str, memory_id: str, now: float) -> MemoryItem:
        with self._tx():
            item = restore(self._owned(user_id, memory_id), now)
            self._write(item, None)
        return item

    async def purge(self, user_id: str, memory_id: str) -> int:
        with self._tx():
            self._owned(user_id, memory_id)
            ids = [m.id for m in lineage(self._component(user_id, memory_id), memory_id)]
            return self._delete(user_id, ids)

    async def purge_all(self, user_id: str, workspace_id: str | None = None) -> int:
        with self._tx():
            if workspace_id is None:
                cur = self._db.execute("DELETE FROM memories WHERE user_id = ?", (user_id,))
            else:
                cur = self._db.execute(
                    "DELETE FROM memories WHERE user_id = ? AND workspace_id = ?", (user_id, workspace_id)
                )
            return cur.rowcount

    async def mark_used(self, user_id: str, memory_ids: Sequence[str], now: float) -> None:
        if not memory_ids:
            return
        marks = ",".join("?" * len(memory_ids))
        with self._tx():
            self._db.execute(
                "UPDATE memories SET last_used_at = ?, use_count = use_count + 1 "
                f"WHERE user_id = ? AND id IN ({marks})",
                (now, user_id, *memory_ids),
            )

    # ----------------------------------------------------------------- reads

    async def get(self, user_id: str, memory_id: str) -> MemoryItem | None:
        row = self._db.execute(
            f"SELECT {_COLS} FROM memories WHERE id = ? AND user_id = ?", (memory_id, user_id)
        ).fetchone()
        return _item(row) if row else None

    async def history(self, user_id: str, memory_id: str) -> list[MemoryItem]:
        if await self.get(user_id, memory_id) is None:
            return []
        return lineage(self._component(user_id, memory_id), memory_id)

    async def list_by_scope(
        self, user_id: str, workspace_id: str | None, include_inactive: bool = False
    ) -> list[MemoryItem]:
        sql = f"SELECT {_COLS} FROM memories WHERE user_id = ? AND (scope = 'user' OR workspace_id IS ?)"
        args: list[Any] = [user_id, workspace_id]
        if not include_inactive:
            sql += " AND status = 'active'"
        rows = self._db.execute(sql + " ORDER BY created_at DESC, id", args).fetchall()
        return [_item(r) for r in rows]

    async def search(self, query: MemoryQuery) -> MemoryHits:
        where, args = self._eligible(query)
        ranked: dict[str, list[str]] = {}
        scores: dict[str, dict[str, float]] = {}

        terms = query_terms(query.text, cjk=query.cjk_terms)
        if terms:
            keyword = self._keyword(terms, where, args, query.top_n)
            ranked["bm25"] = [mid for mid, _ in keyword]
            scores["bm25"] = dict(keyword)

        if query.vector is not None and self.embedding_model is not None:
            rows = self._db.execute(
                f"SELECT id, vec_distance_cosine(embedding, ?) AS d FROM memories m "
                f"WHERE {where} AND embedding IS NOT NULL AND embedding_model = ? "
                f"ORDER BY d IS NULL, d, created_at DESC, id LIMIT ?",
                (_pack(query.vector), *args, self.embedding_model, query.top_n),
            ).fetchall()
            ranked["vector"] = [r["id"] for r in rows if r["d"] is not None]
            scores["vector"] = {r["id"]: 1.0 - r["d"] for r in rows if r["d"] is not None}

        ids = sorted({mid for lst in ranked.values() for mid in lst})
        items: dict[str, MemoryItem] = {}
        if ids:
            marks = ",".join("?" * len(ids))
            for row in self._db.execute(f"SELECT {_COLS} FROM memories WHERE id IN ({marks})", ids):
                items[row["id"]] = _item(row)
        return MemoryHits(ranked=ranked, items=items, scores=scores)

    def ids_needing_embedding(self, user_id: str) -> list[str]:
        """Active memories without a vector from the current model (after a model switch)."""
        rows = self._db.execute(
            "SELECT id FROM memories WHERE user_id = ? AND status = 'active' "
            "AND (embedding IS NULL OR embedding_model IS NOT ?)",
            (user_id, self.embedding_model),
        ).fetchall()
        return [r["id"] for r in rows]

    # --------------------------------------------------------------- helpers

    def _tx(self):  # noqa: ANN202 - context manager
        return _Transaction(self._db)

    def _write(self, item: MemoryItem, vector: Sequence[float] | None) -> None:
        values = [getattr(item, f) for f in _FIELDS]
        placeholders = ",".join("?" * len(_FIELDS))
        updates = ", ".join(f"{f} = excluded.{f}" for f in _FIELDS if f != "id")
        self._db.execute(
            f"INSERT INTO memories ({_COLS}) VALUES ({placeholders}) ON CONFLICT(id) DO UPDATE SET {updates}",
            values,
        )
        if vector is not None:
            self._db.execute(
                "UPDATE memories SET embedding = ?, embedding_model = ? WHERE id = ?",
                (_pack(vector), self.embedding_model, item.id),
            )

    def _owned(self, user_id: str, memory_id: str) -> MemoryItem:
        row = self._db.execute(
            f"SELECT {_COLS} FROM memories WHERE id = ? AND user_id = ?", (memory_id, user_id)
        ).fetchone()
        if row is None:
            raise MemoryNotFoundError(memory_id)
        return _item(row)

    def _component(self, user_id: str, memory_id: str) -> list[MemoryItem]:
        """Rows reachable from `memory_id` along superseded_by links (either direction)."""
        rows = self._db.execute(
            f"""
            WITH RECURSIVE linked(id) AS (
                SELECT ?
                UNION
                SELECT m.superseded_by FROM memories m JOIN linked l ON m.id = l.id
                    WHERE m.user_id = ? AND m.superseded_by IS NOT NULL
                UNION
                SELECT m.id FROM memories m JOIN linked l ON m.superseded_by = l.id WHERE m.user_id = ?
            )
            SELECT {_COLS} FROM memories WHERE user_id = ? AND id IN (SELECT id FROM linked)
            """,
            (memory_id, user_id, user_id, user_id),
        ).fetchall()
        return [_item(r) for r in rows]

    def _delete(self, user_id: str, ids: Iterable[str]) -> int:
        ids = list(ids)
        if not ids:
            return 0
        marks = ",".join("?" * len(ids))
        return self._db.execute(f"DELETE FROM memories WHERE user_id = ? AND id IN ({marks})", (user_id, *ids)).rowcount

    @staticmethod
    def _eligible(q: MemoryQuery) -> tuple[str, list[Any]]:
        where = "m.user_id = ? AND (m.scope = 'user' OR m.workspace_id IS ?)"
        args: list[Any] = [q.user_id, q.workspace_id]
        if q.kinds is not None:
            where += f" AND m.kind IN ({','.join('?' * len(q.kinds))})"
            args.extend(sorted(k.value for k in q.kinds))
        if q.as_of is None:
            where += " AND m.status = 'active' AND (m.expires_at IS NULL OR m.expires_at > ?)"
            args.append(q.now)
        else:
            where += " AND m.status != 'retracted' AND m.valid_from <= ? AND (m.valid_to IS NULL OR m.valid_to > ?)"
            args.extend([q.as_of, q.as_of])
        return where, args

    def _keyword(self, terms: Sequence[str], where: str, args: list[Any], top_n: int) -> list[tuple[str, float]]:
        """(id, share of query terms matched), best first; ties by BM25 (MATCH terms), then id."""
        # trigram cannot index terms under 3 chars, so those use LIKE; unicode61 indexes words of any length
        cutoff = 3 if self.tokenizer == "trigram" else 0
        long_terms = [t for t in terms if len(t) >= cutoff]
        short_terms = [t for t in terms if len(t) < cutoff]
        bm25: dict[str, float] = {}
        candidates: dict[str, str] = {}  # id -> content
        if long_terms:
            match = " OR ".join(_fts_phrase(t) for t in long_terms)
            for row in self._db.execute(
                f"SELECT m.id, m.content, bm25(memories_fts) AS score FROM memories_fts "
                f"JOIN memories m ON m.rowid = memories_fts.rowid WHERE memories_fts MATCH ? AND {where}",
                (match, *args),
            ):
                bm25[row["id"]] = row["score"]  # lower is better
                candidates[row["id"]] = row["content"]
        if short_terms:
            likes = " OR ".join("m.content LIKE ? ESCAPE '\\'" for _ in short_terms)
            for row in self._db.execute(
                f"SELECT m.id, m.content FROM memories m WHERE {where} AND ({likes})",
                (*args, *(f"%{_like_escape(t)}%" for t in short_terms)),
            ):
                candidates[row["id"]] = row["content"]
        scored = [
            (sum(t in content.lower() for t in terms), bm25.get(mid, 0.0), mid) for mid, content in candidates.items()
        ]
        scored.sort(key=lambda s: (-s[0], s[1], s[2]))
        return [(mid, matched / len(terms)) for matched, _, mid in scored[:top_n]]


TOKENIZERS = ("trigram", "unicode61")


class _Transaction:
    def __init__(self, db: sqlite3.Connection) -> None:
        self._db = db

    def __enter__(self) -> None:
        self._db.execute("BEGIN IMMEDIATE")

    def __exit__(self, exc_type, exc, tb) -> None:  # noqa: ANN001
        self._db.execute("COMMIT" if exc_type is None else "ROLLBACK")


def _item(row: sqlite3.Row) -> MemoryItem:
    return MemoryItem(
        id=row["id"],
        user_id=row["user_id"],
        kind=MemoryKind(row["kind"]),
        content=row["content"],
        created_at=row["created_at"],
        scope=MemoryScope(row["scope"]),
        workspace_id=row["workspace_id"],
        importance=row["importance"],
        provenance=Provenance(row["provenance"]),
        source_session=row["source_session"],
        status=MemoryStatus(row["status"]),
        superseded_by=row["superseded_by"],
        valid_from=row["valid_from"],
        valid_to=row["valid_to"],
        updated_at=row["updated_at"],
        last_used_at=row["last_used_at"],
        expires_at=row["expires_at"],
        use_count=row["use_count"],
    )


__all__ = ["SqliteMemoryStore"]
