"""Memory use cases: write, recall, version, forget; plus per-turn injection.

`MemoryService` is bound to one owner (user + current workspace) and works only
through `MemoryStorePort` / `EmbeddingPort`. Recall asks the store for
per-channel rankings, fuses them with RRF and reranks by recency and importance.

`MemoryContextProvider` is the automatic application path: before each turn it
recalls memories for the user's message and returns a `<memory>` block that the
agent loop appends to that user message - never to the frozen system prompt.
Memories already injected earlier in the session are skipped (they are still in
the context), so a long session does not repeat them every turn.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime

from ..domain import (
    DEFAULT_PRIVACY_RULES,
    MemoryInvariantError,
    MemoryItem,
    MemoryKind,
    MemoryScope,
    MemoryStatus,
    PrivacyRule,
    Provenance,
    RankingConfig,
    Session,
    TextBlock,
    linear_fuse,
    rerank,
    rrf_fuse,
    screen,
)
from .ports import ClockPort, EmbeddingPort, InjectedContext, MemoryNotFoundError, MemoryQuery, MemoryStorePort

MEMORY_TAG = "memory"
_PROFILE_KINDS = frozenset({MemoryKind.PREFERENCE, MemoryKind.PROCEDURE})
_MARK = re.compile(r"\[mem:([0-9a-z]{4,32})\]")
_DAY = 86_400.0


def memory_system_note(automatic: bool, tools: bool = True, inject: bool = True) -> str:
    """Static text appended to the system prompt when memory is on. Static on
    purpose: the system prompt must stay byte-identical across requests. It only
    mentions what is enabled (the 3c ablations turn injection or tools off)."""
    note = "\n\nYou have long-term memory across sessions."
    if inject:
        note += (
            " Memories that may be relevant appear in a <memory> block inside the user's message; "
            "they can be outdated, and the user's current message takes precedence."
        )
    if tools:
        note += " Use the recall, remember and forget tools when they help."
    if automatic:
        note += (
            " Facts and preferences the user states are also saved automatically after each turn, "
            "so do not ask the user whether to remember something."
        )
    return note


def new_memory_id() -> str:
    return uuid.uuid4().hex[:12]


@dataclass(frozen=True)
class MemoryConfig:
    inject: bool = True  # automatic injection (application path A)
    top_k: int = 5  # memories injected / returned by default
    candidates: int = 20  # per-channel candidates fetched before fusion
    ranking: RankingConfig = field(default_factory=RankingConfig)
    channel_weights: Mapping[str, float] | None = None  # None = every channel weighs 1 (ablation knob)
    episode_ttl_days: float | None = 30.0  # episodes stop being recalled after this; None = keep
    fusion: str = "rrf"  # "rrf" | "linear" (min-max normalized weighted sum; 3c ablation)
    # Keyword channel terms when a query vector exists: "exact" = ASCII words, numbers, codes
    # only (meaning is left to the vector channel); "all" = also Chinese bigrams. Without a
    # vector the keyword channel always uses every term. See the 3c retrieval benchmark.
    hybrid_keywords: str = "exact"
    # Standing instructions: up to this many of the most important active preferences and
    # procedures in scope are injected once per session whatever the message is about,
    # since relevance search cannot know that "write a test" needs "tests use unittest".
    # 0 = relevance only (3c ablation).
    profile_k: int = 5


class MemoryRejectedError(MemoryInvariantError):
    """A write was refused by a privacy rule (nothing was stored)."""

    def __init__(self, rules: Sequence[str]) -> None:
        super().__init__(f"refused by privacy rule(s): {', '.join(rules)}")
        self.rules = tuple(rules)


@dataclass(frozen=True, slots=True)
class SweepReport:
    purged: int  # rows physically deleted
    rewritten: int  # memories stored again with personal data redacted


@dataclass(frozen=True, slots=True)
class Recalled:
    item: MemoryItem
    score: float
    channels: tuple[str, ...]  # channels that found it, e.g. ("bm25", "vector")


class MemoryService:
    def __init__(
        self,
        store: MemoryStorePort,
        *,
        user_id: str,
        workspace_id: str | None,
        clock: ClockPort,
        embedder: EmbeddingPort | None = None,
        config: MemoryConfig | None = None,
        new_id: Callable[[], str] = new_memory_id,
        notify: Callable[[str], None] | None = None,
        privacy: Sequence[PrivacyRule] = DEFAULT_PRIVACY_RULES,
    ) -> None:
        self.store = store
        self.user_id = user_id
        self.workspace_id = workspace_id
        self.clock = clock
        self.embedder = embedder
        self.config = config or MemoryConfig()
        self._new_id = new_id
        self.notify: Callable[[str], None] = notify or (lambda _msg: None)
        self._embedding_down = False
        self.privacy = tuple(privacy)

    # ---------------------------------------------------------------- writes

    async def remember(
        self,
        content: str,
        kind: MemoryKind = MemoryKind.FACT,
        *,
        scope: MemoryScope | None = None,
        importance: float = 0.5,
        provenance: Provenance = Provenance.USER,
        source_session: str | None = None,
        valid_from: float | None = None,
        expires_at: float | None = None,
    ) -> MemoryItem:
        """Store a new memory. Procedures default to the current workspace; episodes get
        the configured TTL. Raises MemoryRejectedError if a privacy rule refuses it."""
        item = self._new_item(content, kind, scope, importance, provenance, source_session, valid_from, expires_at)
        await self.store.upsert(item, await self._embed(item.content))
        return item

    async def revise(
        self,
        old_id: str,
        content: str,
        *,
        importance: float | None = None,
        provenance: Provenance = Provenance.USER,
        source_session: str | None = None,
        valid_from: float | None = None,
    ) -> tuple[MemoryItem, MemoryItem]:
        """Write a new version of `old_id` (same kind and scope); the old one becomes
        history. Returns (closed old, new)."""
        old = await self.get(old_id)
        if old is None:
            raise MemoryNotFoundError(old_id)
        new = self._new_item(
            content, old.kind, old.scope, old.importance if importance is None else importance,
            provenance, source_session, valid_from, None,
        )
        vector = await self._embed(new.content)
        closed = await self.store.supersede(self.user_id, old_id, new, self.clock.wall(), vector)
        return closed, new

    async def merge_memories(
        self, memory_ids: Sequence[str], content: str, *, provenance: Provenance = Provenance.MODEL,
    ) -> tuple[list[MemoryItem], MemoryItem]:
        """Consolidate several memories of one kind and scope into a new one that
        holds from the earliest start; the olds become history. Returns (closed, new)."""
        olds = [await self.get(mid) for mid in memory_ids]
        missing = [mid for mid, o in zip(memory_ids, olds, strict=True) if o is None]
        if missing:
            raise MemoryNotFoundError(missing[0])
        present = [o for o in olds if o is not None]
        first = present[0]
        if any((o.kind, o.scope) != (first.kind, first.scope) for o in present):
            raise MemoryInvariantError("only memories of the same kind and scope can be merged")
        new = self._new_item(
            content, first.kind, first.scope, max(o.importance for o in present), provenance, None,
            min(o.valid_from for o in present), None,
        )
        closed = await self.store.merge(
            self.user_id, list(memory_ids), new, self.clock.wall(), await self._embed(new.content)
        )
        return closed, new

    async def forget(self, memory_id: str) -> MemoryItem:
        """Soft delete (what the model may do); restorable."""
        return await self.store.retract(self.user_id, memory_id, self.clock.wall())

    async def restore(self, memory_id: str) -> MemoryItem:
        return await self.store.restore(self.user_id, memory_id, self.clock.wall())

    async def purge(self, memory_id: str) -> int:
        """Physical delete of the memory and all its versions (what the user may do)."""
        return await self.store.purge(self.user_id, memory_id)

    async def purge_all(self, workspace_only: bool = False) -> int:
        if workspace_only:
            if self.workspace_id is None:
                return 0
            return await self.store.purge_all(self.user_id, self.workspace_id)
        return await self.store.purge_all(self.user_id)

    async def sweep_sensitive(self) -> SweepReport:
        """Apply the current privacy rules to stored memories (e.g. after the rules
        changed). Any version that matches gets its whole lineage purged, since
        history would otherwise keep the data; if the current version only needed
        redaction, a redacted copy is stored again."""
        purged = rewritten = 0
        done: set[str] = set()
        for item in await self.list(include_inactive=True):
            if item.id in done or not self._hits(item.content):
                continue
            versions = await self.history(item.id)
            done.update(v.id for v in versions)
            active = next((v for v in versions if v.status is MemoryStatus.ACTIVE), None)
            purged += await self.purge(item.id)
            if active is not None and not screen(active.content, self.privacy).rejected:
                await self.remember(
                    active.content, active.kind, scope=active.scope, importance=active.importance,
                    provenance=active.provenance, source_session=active.source_session,
                    valid_from=active.valid_from, expires_at=active.expires_at,
                )
                rewritten += 1
        return SweepReport(purged, rewritten)

    def _hits(self, text: str) -> bool:
        result = screen(text, self.privacy)
        return result.rejected or bool(result.redacted_by)

    async def reindex(self) -> int:
        """Re-embed every active memory with the current embedder (after a model switch)."""
        if self.embedder is None:
            return 0
        items = await self.list()
        if not items:
            return 0
        vectors = await self.embedder.embed([i.content for i in items])
        for item, vector in zip(items, vectors, strict=True):
            await self.store.upsert(item, vector)
        return len(items)

    # ----------------------------------------------------------------- reads

    async def recall(
        self,
        query: str,
        *,
        limit: int | None = None,
        kinds: frozenset[MemoryKind] | None = None,
        as_of: float | None = None,
        exclude: Sequence[str] | set[str] = (),
    ) -> list[Recalled]:
        now = self.clock.wall()
        vector = await self._embed(query) if query.strip() else None
        hits = await self.store.search(MemoryQuery(
            user_id=self.user_id, workspace_id=self.workspace_id, text=query, now=now, vector=vector,
            top_n=self.config.candidates, as_of=as_of, kinds=kinds,
            cjk_terms=vector is None or self.config.hybrid_keywords == "all",
        ))
        cfg = self.config
        if cfg.fusion == "linear":
            fused = linear_fuse(hits.scores, weights=cfg.channel_weights)
        else:
            fused = rrf_fuse(hits.ranked, k=cfg.ranking.rrf_k, weights=cfg.channel_weights)
        skip = set(exclude)
        out = [
            Recalled(
                hits.items[mid],
                rerank(hits.items[mid], score, now, cfg.ranking),
                tuple(c for c, ids in hits.ranked.items() if mid in ids),
            )
            for mid, score in fused
            if mid not in skip and mid in hits.items
        ]
        out.sort(key=lambda r: (-r.score, r.item.id))
        return out[: limit or cfg.top_k]

    async def profile(self, exclude: Sequence[str] | set[str] = ()) -> list[MemoryItem]:
        """The `profile_k` most important live preferences / procedures in scope
        (importance, then use count, then recency), skipping `exclude`."""
        if self.config.profile_k <= 0:
            return []
        now = self.clock.wall()
        skip = set(exclude)
        pool = [m for m in await self.list() if m.kind in _PROFILE_KINDS and m.is_live(now) and m.id not in skip]
        pool.sort(key=lambda m: (-m.importance, -m.use_count, -m.updated_at, m.id))
        return pool[: self.config.profile_k]

    async def get(self, memory_id: str) -> MemoryItem | None:
        return await self.store.get(self.user_id, memory_id)

    async def resolve(self, id_or_prefix: str) -> MemoryItem | None:
        """Exact id, or a unique prefix among the user's memories in this workspace."""
        exact = await self.get(id_or_prefix)
        if exact is not None or len(id_or_prefix) < 4:
            return exact
        matches = [i for i in await self.list(include_inactive=True) if i.id.startswith(id_or_prefix)]
        return matches[0] if len(matches) == 1 else None

    async def history(self, memory_id: str) -> list[MemoryItem]:
        return await self.store.history(self.user_id, memory_id)

    async def list(self, include_inactive: bool = False) -> list[MemoryItem]:
        return await self.store.list_by_scope(self.user_id, self.workspace_id, include_inactive)

    async def mark_used(self, memory_ids: Sequence[str]) -> None:
        await self.store.mark_used(self.user_id, memory_ids, self.clock.wall())

    # --------------------------------------------------------------- helpers

    def _new_item(
        self,
        content: str,
        kind: MemoryKind,
        scope: MemoryScope | None,
        importance: float,
        provenance: Provenance,
        source_session: str | None,
        valid_from: float | None,
        expires_at: float | None,
    ) -> MemoryItem:
        scope = scope or (MemoryScope.WORKSPACE if kind is MemoryKind.PROCEDURE else MemoryScope.USER)
        if scope is MemoryScope.WORKSPACE and self.workspace_id is None:
            raise MemoryInvariantError("no current workspace for a workspace-scoped memory")
        screened = screen(" ".join(content.split()), self.privacy)
        if screened.rejected:
            raise MemoryRejectedError(screened.rejected_by)
        now = self.clock.wall()
        ttl = self.config.episode_ttl_days
        if kind is MemoryKind.EPISODE and expires_at is None and ttl:
            expires_at = now + ttl * _DAY
        return MemoryItem(
            id=self._new_id(),
            user_id=self.user_id,
            kind=kind,
            content=screened.text,
            created_at=now,
            scope=scope,
            workspace_id=self.workspace_id if scope is MemoryScope.WORKSPACE else None,
            importance=importance,
            provenance=provenance,
            source_session=source_session,
            valid_from=valid_from,
            expires_at=expires_at,
        )

    async def _embed(self, text: str) -> list[float] | None:
        """One vector, or None when there is no embedder or it failed (keyword-only
        recall then). Reports the first failure and the recovery, not every call."""
        if self.embedder is None:
            return None
        try:
            [vector] = await self.embedder.embed([text])
        except Exception as exc:  # degraded, not broken
            if not self._embedding_down:
                self._embedding_down = True
                self.notify(f"embedding unavailable, memory recall is keyword-only ({type(exc).__name__}: {exc})")
            return None
        if self._embedding_down:
            self._embedding_down = False
            self.notify("embedding available again")
        return vector


# ------------------------------------------------------------------ injection


def injected_ids(session: Session) -> set[str]:
    """Ids of memories the model can still see in this session's user messages.
    Blocks folded into a compaction summary no longer count (phase 4), so those
    memories may be injected again when they become relevant."""
    found: set[str] = set()
    for m in session.live_messages():
        if m.role != "user":
            continue
        for b in m.blocks:
            if isinstance(b, TextBlock) and f"<{MEMORY_TAG}>" in b.text:
                found.update(_MARK.findall(b.text))
    return found


def _date(t: float) -> str:
    return datetime.fromtimestamp(t, UTC).strftime("%Y-%m-%d")


def describe(item: MemoryItem) -> str:
    """One line for the model: `[mem:id] kind (scope, since date): content`."""
    notes = []
    if item.scope is MemoryScope.WORKSPACE:
        notes.append("this workspace")
    if item.valid_from < item.created_at - _DAY:
        notes.append(f"since {_date(item.valid_from)}")
    if item.valid_to is not None:
        notes.append(f"until {_date(item.valid_to)}")
    extra = f" ({', '.join(notes)})" if notes else ""
    return f"[mem:{item.id}] {item.kind.value}{extra}: {item.content}"


def format_memory_block(items: Sequence[MemoryItem]) -> str:
    lines = "\n".join(f"- {describe(i)}" for i in items)
    # Leading blank line: some adapters join a message's text blocks without a separator.
    return (
        f"\n\n<{MEMORY_TAG}>\n"
        "Memories from earlier sessions that may be relevant. They can be outdated; "
        "the user's current message takes precedence. Use them only where they help.\n"
        f"{lines}\n</{MEMORY_TAG}>"
    )


class MemoryContextProvider:
    """ContextProviderPort: the standing profile (first turn of a session) plus what
    the user's message recalls, minus anything already injected in this session."""

    source = "memory"

    def __init__(self, service: MemoryService) -> None:
        self.service = service

    async def provide(self, session: Session, user_text: str) -> InjectedContext | None:
        if not self.service.config.inject or not user_text.strip():
            return None
        seen = injected_ids(session)
        items = [r.item for r in await self.service.recall(user_text, exclude=seen)]
        items += await self.service.profile(exclude=seen | {i.id for i in items})
        if not items:
            return None
        ids = tuple(i.id for i in items)
        await self.service.mark_used(ids)
        return InjectedContext(self.source, format_memory_block(items), ids)
