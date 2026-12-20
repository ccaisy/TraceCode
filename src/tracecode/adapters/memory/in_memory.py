"""Dict-backed MemoryStorePort: the reference implementation and test double.

Keyword channel: number of `query_terms` found in the content (a stand-in for
BM25; the SQLite store uses FTS5 with the same terms). Vector channel: cosine similarity over stored vectors.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence

from ...application.ports import MemoryHits, MemoryNotFoundError, MemoryQuery
from ...domain import (
    MemoryInvariantError,
    MemoryItem,
    MemoryStatus,
    lineage,
    merge,
    query_terms,
    restore,
    retract,
    supersede,
    touch,
)


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


class InMemoryMemoryStore:
    def __init__(self) -> None:
        self.items: dict[str, MemoryItem] = {}
        self.vectors: dict[str, list[float]] = {}

    # ---------------------------------------------------------------- writes

    async def upsert(self, item: MemoryItem, vector: Sequence[float] | None = None) -> None:
        existing = self.items.get(item.id)
        if existing is not None and existing.user_id != item.user_id:
            raise MemoryNotFoundError(item.id)  # never overwrite another user's row
        self.items[item.id] = item
        if vector is not None:
            self.vectors[item.id] = list(vector)

    async def supersede(
        self, user_id: str, old_id: str, new: MemoryItem, now: float, vector: Sequence[float] | None = None
    ) -> MemoryItem:
        old = self._owned(user_id, old_id)
        if new.id in self.items:
            raise MemoryInvariantError(f"replacement id {new.id} already exists")
        closed, new = supersede(old, new, now)
        self.items[closed.id] = closed
        await self.upsert(new, vector)
        return closed

    async def merge(
        self, user_id: str, old_ids: Sequence[str], new: MemoryItem, now: float,
        vector: Sequence[float] | None = None,
    ) -> list[MemoryItem]:
        olds = [self._owned(user_id, mid) for mid in old_ids]
        if new.id in self.items:
            raise MemoryInvariantError(f"replacement id {new.id} already exists")
        closed = merge(olds, new, now)
        for c in closed:
            self.items[c.id] = c
        await self.upsert(new, vector)
        return closed

    async def retract(self, user_id: str, memory_id: str, now: float) -> MemoryItem:
        item = retract(self._owned(user_id, memory_id), now)
        self.items[item.id] = item
        return item

    async def restore(self, user_id: str, memory_id: str, now: float) -> MemoryItem:
        item = restore(self._owned(user_id, memory_id), now)
        self.items[item.id] = item
        return item

    async def purge(self, user_id: str, memory_id: str) -> int:
        self._owned(user_id, memory_id)
        mine = [i for i in self.items.values() if i.user_id == user_id]
        return self._delete(m.id for m in lineage(mine, memory_id))

    async def purge_all(self, user_id: str, workspace_id: str | None = None) -> int:
        return self._delete(
            i.id
            for i in list(self.items.values())
            if i.user_id == user_id and (workspace_id is None or i.workspace_id == workspace_id)
        )

    async def mark_used(self, user_id: str, memory_ids: Sequence[str], now: float) -> None:
        for mid in memory_ids:
            item = self.items.get(mid)
            if item is not None and item.user_id == user_id:
                self.items[mid] = touch(item, now)

    # ----------------------------------------------------------------- reads

    async def get(self, user_id: str, memory_id: str) -> MemoryItem | None:
        item = self.items.get(memory_id)
        return item if item is not None and item.user_id == user_id else None

    async def history(self, user_id: str, memory_id: str) -> list[MemoryItem]:
        mine = [i for i in self.items.values() if i.user_id == user_id]
        try:
            return lineage(mine, memory_id)
        except KeyError:
            return []

    async def list_by_scope(
        self, user_id: str, workspace_id: str | None, include_inactive: bool = False
    ) -> list[MemoryItem]:
        found = [
            i
            for i in self.items.values()
            if i.visible_to(user_id, workspace_id) and (include_inactive or i.status is MemoryStatus.ACTIVE)
        ]
        return sorted(found, key=lambda i: (-i.created_at, i.id))

    async def search(self, query: MemoryQuery) -> MemoryHits:
        pool = [i for i in self.items.values() if self._eligible(i, query)]
        ranked: dict[str, list[str]] = {}
        scores: dict[str, dict[str, float]] = {}

        terms = query_terms(query.text, cjk=query.cjk_terms)
        if terms:
            scored = [(sum(t in i.content.lower() for t in terms), i) for i in pool]
            hits = sorted((s for s in scored if s[0] > 0), key=lambda s: (-s[0], -s[1].created_at, s[1].id))
            ranked["bm25"] = [i.id for _, i in hits[: query.top_n]]
            scores["bm25"] = {i.id: n / len(terms) for n, i in hits[: query.top_n]}

        if query.vector is not None:
            scored_v = [(_cosine(query.vector, self.vectors[i.id]), i) for i in pool if i.id in self.vectors]
            hits_v = sorted(scored_v, key=lambda s: (-s[0], -s[1].created_at, s[1].id))
            ranked["vector"] = [i.id for _, i in hits_v[: query.top_n]]
            scores["vector"] = {i.id: sim for sim, i in hits_v[: query.top_n]}

        ids = {mid for lst in ranked.values() for mid in lst}
        return MemoryHits(ranked=ranked, items={mid: self.items[mid] for mid in ids}, scores=scores)

    # --------------------------------------------------------------- helpers

    def _owned(self, user_id: str, memory_id: str) -> MemoryItem:
        item = self.items.get(memory_id)
        if item is None or item.user_id != user_id:
            raise MemoryNotFoundError(memory_id)
        return item

    def _delete(self, ids: Iterable[str]) -> int:
        n = 0
        for mid in list(ids):
            if self.items.pop(mid, None) is not None:
                n += 1
            self.vectors.pop(mid, None)
        return n

    @staticmethod
    def _eligible(item: MemoryItem, q: MemoryQuery) -> bool:
        if not item.visible_to(q.user_id, q.workspace_id):
            return False
        if q.kinds is not None and item.kind not in q.kinds:
            return False
        return item.held_at(q.as_of) if q.as_of is not None else item.is_live(q.now)


__all__ = ["InMemoryMemoryStore"]
