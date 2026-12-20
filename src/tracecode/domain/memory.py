"""Long-term memory: model, version transitions and ranking (pure).

Memories are never edited in place. An update writes a new item and marks the
old one `SUPERSEDED` (pointing at its successor); a model-initiated delete marks
it `RETRACTED`, which can be undone. Only a user-initiated purge removes rows,
and that happens in the store, not here.

Two time axes (all values are epoch seconds from `ClockPort.wall()`):
- transaction time: `created_at` / `updated_at`, when the system wrote it;
- valid time: `valid_from` / `valid_to`, when the fact held in the world.
  `valid_from` defaults to `created_at`; `valid_to=None` means "still holds".
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from enum import StrEnum


class MemoryKind(StrEnum):
    PREFERENCE = "preference"  # how the user likes things done
    FACT = "fact"  # something true about the user or their environment
    EPISODE = "episode"  # something that happened; usually gets a TTL
    PROCEDURE = "procedure"  # how to do something (e.g. run this repo's tests)


class MemoryScope(StrEnum):
    USER = "user"  # follows the user into every workspace
    WORKSPACE = "workspace"  # only recalled inside one workspace


class MemoryStatus(StrEnum):
    ACTIVE = "active"
    SUPERSEDED = "superseded"  # replaced by a newer version (`superseded_by`)
    RETRACTED = "retracted"  # soft-deleted; restorable


class Provenance(StrEnum):
    USER = "user"  # stated by the user
    MODEL = "model"  # inferred by the model
    TOOL = "tool"  # taken from a tool result (least trusted)


class MemoryInvariantError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class MemoryItem:
    id: str
    user_id: str
    kind: MemoryKind
    content: str
    created_at: float
    scope: MemoryScope = MemoryScope.USER
    workspace_id: str | None = None
    importance: float = 0.5  # 0..1
    provenance: Provenance = Provenance.USER
    source_session: str | None = None
    status: MemoryStatus = MemoryStatus.ACTIVE
    superseded_by: str | None = None
    valid_from: float | None = None  # None -> created_at
    valid_to: float | None = None
    updated_at: float | None = None  # None -> created_at
    last_used_at: float | None = None
    expires_at: float | None = None
    use_count: int = 0  # times recalled (injected or returned by the recall tool)

    def __post_init__(self) -> None:
        if self.valid_from is None:
            object.__setattr__(self, "valid_from", self.created_at)
        if self.updated_at is None:
            object.__setattr__(self, "updated_at", self.created_at)
        if not self.content.strip():
            raise MemoryInvariantError("memory content must not be empty")
        if not 0.0 <= self.importance <= 1.0:
            raise MemoryInvariantError(f"importance must be within [0, 1], got {self.importance}")
        if (self.scope is MemoryScope.WORKSPACE) != (self.workspace_id is not None):
            raise MemoryInvariantError("workspace_id is required for workspace scope and forbidden for user scope")
        if (self.status is MemoryStatus.SUPERSEDED) != (self.superseded_by is not None):
            raise MemoryInvariantError("superseded_by is set exactly when status is superseded")
        if self.valid_to is not None and self.valid_to < self.valid_from:
            raise MemoryInvariantError("valid_to must not precede valid_from")
        if self.use_count < 0:
            raise MemoryInvariantError("use_count must not be negative")

    # ------------------------------------------------------------ predicates

    def is_live(self, now: float) -> bool:
        """Eligible for normal recall: active and not past its TTL."""
        return self.status is MemoryStatus.ACTIVE and (self.expires_at is None or now < self.expires_at)

    def held_at(self, t: float) -> bool:
        """Was this fact true at valid time `t`? Retracted items never held."""
        if self.status is MemoryStatus.RETRACTED:
            return False
        return self.valid_from <= t and (self.valid_to is None or t < self.valid_to)

    def visible_to(self, user_id: str, workspace_id: str | None) -> bool:
        """Owned by `user_id` and in scope for the given workspace."""
        if self.user_id != user_id:
            return False
        return self.scope is MemoryScope.USER or self.workspace_id == workspace_id


# --------------------------------------------------------------- transitions


def supersede(old: MemoryItem, new: MemoryItem, now: float) -> tuple[MemoryItem, MemoryItem]:
    """Replace `old` with `new`. Returns (old marked superseded, new).

    The old fact stops holding where the new one starts. If the new fact claims
    an earlier start (a correction), the old one is closed at its own start.
    """
    if old.status is not MemoryStatus.ACTIVE:
        raise MemoryInvariantError(f"only an active memory can be superseded ({old.id} is {old.status})")
    if new.status is not MemoryStatus.ACTIVE:
        raise MemoryInvariantError("the replacement must be active")
    if old.id == new.id:
        raise MemoryInvariantError("a memory cannot supersede itself")
    if (old.user_id, old.scope, old.workspace_id) != (new.user_id, new.scope, new.workspace_id):
        raise MemoryInvariantError("a memory can only be superseded within the same owner and scope")
    closed = replace(
        old,
        status=MemoryStatus.SUPERSEDED,
        superseded_by=new.id,
        valid_to=max(old.valid_from, new.valid_from),
        updated_at=now,
    )
    return closed, new


def retract(item: MemoryItem, now: float) -> MemoryItem:
    """Soft delete. Superseded items are history and stay as they are."""
    if item.status is not MemoryStatus.ACTIVE:
        raise MemoryInvariantError(f"only an active memory can be retracted ({item.id} is {item.status})")
    return replace(item, status=MemoryStatus.RETRACTED, updated_at=now)


def restore(item: MemoryItem, now: float) -> MemoryItem:
    """Undo `retract`."""
    if item.status is not MemoryStatus.RETRACTED:
        raise MemoryInvariantError(f"only a retracted memory can be restored ({item.id} is {item.status})")
    return replace(item, status=MemoryStatus.ACTIVE, updated_at=now)


def touch(item: MemoryItem, now: float) -> MemoryItem:
    """Record a use (feeds time decay and frequency weighting)."""
    return replace(item, last_used_at=now, use_count=item.use_count + 1)


def merge(olds: Sequence[MemoryItem], new: MemoryItem, now: float) -> list[MemoryItem]:
    """Consolidate several memories into `new`. Returns the olds, each superseded by `new`.

    `new` should start holding no later than the earliest old (the caller sets
    `valid_from` to their minimum), so the merged item answers point-in-time
    queries for the whole span and the closed olds never answer twice.
    """
    if len(olds) < 2:
        raise MemoryInvariantError("a merge needs at least two memories")
    if len({o.id for o in olds}) != len(olds):
        raise MemoryInvariantError("duplicate memory in merge")
    return [supersede(o, new, now)[0] for o in olds]


def lineage(items: Iterable[MemoryItem], member_id: str) -> list[MemoryItem]:
    """Every version connected to `member_id` through `superseded_by` links, in
    either direction, oldest first. Consolidation can merge several memories
    into one, so this is a connected component, not just a linear chain.

    Raises KeyError if `member_id` is not among `items`.
    """
    by_id = {i.id: i for i in items}
    if member_id not in by_id:
        raise KeyError(member_id)
    neighbours: dict[str, set[str]] = {}
    for i in by_id.values():
        if i.superseded_by in by_id:
            neighbours.setdefault(i.id, set()).add(i.superseded_by)
            neighbours.setdefault(i.superseded_by, set()).add(i.id)
    found = {member_id}
    stack = [member_id]
    while stack:
        for n in neighbours.get(stack.pop(), ()):
            if n not in found:
                found.add(n)
                stack.append(n)
    return sorted((by_id[i] for i in found), key=lambda m: (m.created_at, m.id))


# ----------------------------------------------------------- keyword terms

# ASCII words keep dots and dashes inside, so `3.12`, `E1234` and `foo-bar` stay whole.
_ASCII_WORD = re.compile(r"[a-z0-9_]+(?:[.\-][a-z0-9_]+)*")
_CJK_RUN = re.compile(r"[\u4e00-\u9fff]+")
_STOPWORDS = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "by", "do", "does", "did", "for", "from", "has", "have", "how",
    "i", "in", "is", "it", "me", "my", "of", "on", "or", "our", "so", "that", "the", "this", "to", "was", "we",
    "what", "when", "where", "which", "who", "why", "will", "with", "you", "your",
})


def query_terms(text: str, cjk: bool = True) -> tuple[str, ...]:
    """Terms for the keyword channel, deduplicated in order of appearance.

    - ASCII words of 2+ chars, minus common English stopwords;
    - Chinese runs as overlapping bigrams (a lone character stays as is), since
      Chinese has no spaces and most words are two characters. `cjk=False` drops
      them: bigrams across word boundaries (户用, 的是) are noise that hurts rank
      fusion once a vector channel covers meaning (3c retrieval benchmark).

    A term matches a memory when it occurs in the lower-cased content.
    """
    lowered = text.lower()
    out: dict[str, None] = {}
    for w in _ASCII_WORD.findall(lowered):
        if len(w) >= 2 and w not in _STOPWORDS:
            out[w] = None
    for run in _CJK_RUN.findall(lowered) if cjk else ():
        if len(run) == 1:
            out[run] = None
        for i in range(len(run) - 1):
            out[run[i : i + 2]] = None
    return tuple(out)


# ------------------------------------------------------------------- ranking


@dataclass(frozen=True, slots=True)
class RankingConfig:
    rrf_k: int = 60
    half_life_days: float = 30.0
    decay_floor: float = 0.5  # a stale memory keeps at least this share of its score
    importance_floor: float = 0.5  # an unimportant memory keeps at least this share
    frequency_weight: float = 0.1  # boost per log-use: x (1 + w * ln(1 + use_count))


def rrf_fuse(
    ranked: Mapping[str, Sequence[str]],
    k: int = 60,
    weights: Mapping[str, float] | None = None,
) -> list[tuple[str, float]]:
    """Reciprocal rank fusion: score(d) = sum_c w_c / (k + rank_c(d)), rank from 1.

    Uses ranks, not raw scores, so BM25 and cosine need no normalization.
    Result is best first; ties break by id for determinism.
    """
    scores: dict[str, float] = {}
    for channel, ids in ranked.items():
        w = 1.0 if weights is None else weights.get(channel, 0.0)
        if w == 0.0:
            continue
        seen: set[str] = set()
        for rank, doc in enumerate(ids, start=1):
            if doc in seen:  # a channel counts each doc once, at its best rank
                continue
            seen.add(doc)
            scores[doc] = scores.get(doc, 0.0) + w / (k + rank)
    return sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))


def linear_fuse(
    scores: Mapping[str, Mapping[str, float]],
    weights: Mapping[str, float] | None = None,
) -> list[tuple[str, float]]:
    """Weighted sum of per-channel scores, each min-max normalized to [0, 1] within
    this query (a channel whose scores are all equal contributes 1 to each of its
    docs). The classic alternative to RRF; kept for the 3c ablation. Higher is
    better; ties break by id."""
    fused: dict[str, float] = {}
    for channel, by_doc in scores.items():
        w = 1.0 if weights is None else weights.get(channel, 0.0)
        if w == 0.0 or not by_doc:
            continue
        lo, hi = min(by_doc.values()), max(by_doc.values())
        for doc, value in by_doc.items():
            norm = (value - lo) / (hi - lo) if hi > lo else 1.0
            fused[doc] = fused.get(doc, 0.0) + w * norm
    return sorted(fused.items(), key=lambda kv: (-kv[1], kv[0]))


def decay(item: MemoryItem, now: float, half_life_days: float) -> float:
    """Exponential decay in (0, 1] since the item was last written or used."""
    ref = max(item.updated_at, item.last_used_at or 0.0)
    age_days = max(0.0, now - ref) / 86_400
    return math.pow(0.5, age_days / half_life_days) if half_life_days > 0 else 1.0


def rerank(item: MemoryItem, fused: float, now: float, config: RankingConfig = RankingConfig()) -> float:
    """Final score: fused relevance scaled by recency and importance (each floored)
    and boosted logarithmically by how often the memory was used."""
    d = config.decay_floor + (1 - config.decay_floor) * decay(item, now, config.half_life_days)
    i = config.importance_floor + (1 - config.importance_floor) * item.importance
    f = 1 + config.frequency_weight * math.log1p(item.use_count)
    return fused * d * i * f


# ------------------------------------------------------------- consolidation


def term_overlap(a: str, b: str) -> float:
    """Jaccard similarity of the two texts' `query_terms` (0..1)."""
    ta, tb = set(query_terms(a)), set(query_terms(b))
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


def similar_groups(items: Iterable[MemoryItem], threshold: float = 0.5) -> list[list[MemoryItem]]:
    """Groups of 2+ live-looking memories that may say the same thing: same owner,
    kind and scope, linked by term overlap >= threshold (transitively). A cheap
    pre-filter only; an LLM decides whether a group really merges."""
    pool = sorted((i for i in items if i.status is MemoryStatus.ACTIVE), key=lambda m: (m.created_at, m.id))
    parent = {m.id: m.id for m in pool}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for i, a in enumerate(pool):
        for b in pool[i + 1 :]:
            same_bucket = (a.user_id, a.kind, a.scope, a.workspace_id) == (b.user_id, b.kind, b.scope, b.workspace_id)
            if same_bucket and term_overlap(a.content, b.content) >= threshold:
                parent[find(b.id)] = find(a.id)
    groups: dict[str, list[MemoryItem]] = {}
    for m in pool:
        groups.setdefault(find(m.id), []).append(m)
    return sorted((g for g in groups.values() if len(g) > 1), key=lambda g: (g[0].created_at, g[0].id))
