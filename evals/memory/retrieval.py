"""Offline retrieval benchmark: the same corpus and queries under different retrieval setups.

    uv run python -m evals.memory.retrieval                       # keyword-only methods (no network)
    HF_ENDPOINT=https://hf-mirror.com uv run --extra local-embed \\
        python -m evals.memory.retrieval --embedding local --json evals/results/memory/retrieval.json

Every method goes through the real `MemoryService.recall` over a real `SqliteMemoryStore`,
so it measures what users get, not a re-implementation. Relevance labels come from
`retrieval.yaml`; all memories share one timestamp and importance, so reranking is neutral.

Metrics: Recall@k (share of queries with a relevant memory in the top k) and MRR.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from tracecode.adapters.memory import SqliteMemoryStore
from tracecode.application import EmbeddingPort, MemoryConfig, MemoryService
from tracecode.domain import MemoryItem, MemoryKind

from . import RETRIEVAL_FILE
from .runner import BASE_TIME

KS = (1, 3, 5, 10)


@dataclass(frozen=True)
class Method:
    name: str
    tokenizer: str = "trigram"
    weights: dict[str, float] | None = None  # None = all channels
    fusion: str = "rrf"
    needs_vectors: bool = False
    hybrid_keywords: str = "exact"  # keyword terms when a vector exists (MemoryConfig.hybrid_keywords)


KEYWORD_METHODS = (
    Method("bm25 (trigram + LIKE)", weights={"bm25": 1.0}),
    Method("bm25 (unicode61)", tokenizer="unicode61", weights={"bm25": 1.0}),
)
VECTOR_METHODS = (
    Method("vector", weights={"vector": 1.0}, needs_vectors=True),
    Method("hybrid RRF, all keyword terms", needs_vectors=True, hybrid_keywords="all"),
    Method("hybrid linear, all keyword terms", fusion="linear", needs_vectors=True, hybrid_keywords="all"),
    Method("hybrid RRF, unicode61", tokenizer="unicode61", needs_vectors=True, hybrid_keywords="all"),
    Method("hybrid RRF, exact keyword terms (default)", needs_vectors=True),
    Method("hybrid linear, exact keyword terms", fusion="linear", needs_vectors=True),
)


@dataclass(frozen=True)
class Query:
    text: str
    relevant: frozenset[str]
    category: str


def load_corpus(path: Path = RETRIEVAL_FILE) -> tuple[list[MemoryItem], list[Query]]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    items = [MemoryItem(id=m["id"], user_id="bench", kind=MemoryKind(m["kind"]), content=str(m["content"]),
                        created_at=BASE_TIME) for m in data["memories"]]
    ids = {i.id for i in items}
    queries = []
    for q in data["queries"]:
        rel = frozenset(q["relevant"])
        if not rel <= ids:
            raise ValueError(f"query {q['q']!r}: unknown relevant ids {sorted(rel - ids)}")
        queries.append(Query(str(q["q"]), rel, q["category"]))
    return items, queries


class _FixedClock:
    def monotonic(self) -> float:
        return 0.0

    def wall(self) -> float:
        return BASE_TIME


async def evaluate(method: Method, items: Sequence[MemoryItem], queries: Sequence[Query], workdir: Path,
                   embedder: EmbeddingPort | None = None,
                   vectors: dict[str, list[float]] | None = None) -> dict[str, Any]:
    db = workdir / f"{len(list(workdir.glob('*.db')))}.db"
    store = SqliteMemoryStore(db,
                              embedding_model=embedder.name if embedder else None, tokenizer=method.tokenizer)
    try:
        for item in items:
            await store.upsert(item, (vectors or {}).get(item.id))
        service = MemoryService(store, user_id="bench", workspace_id=None, clock=_FixedClock(),
                                embedder=embedder if method.needs_vectors else None,
                                config=MemoryConfig(top_k=max(KS), candidates=50, fusion=method.fusion,
                                                    channel_weights=method.weights,
                                                    hybrid_keywords=method.hybrid_keywords))
        ranks: list[tuple[Query, int | None]] = []
        for q in queries:
            got = [r.item.id for r in await service.recall(q.text, limit=max(KS))]
            rank = next((i + 1 for i, mid in enumerate(got) if mid in q.relevant), None)
            ranks.append((q, rank))
    finally:
        store.close()
    recall = {str(k): sum(1 for _, r in ranks if r is not None and r <= k) / len(ranks) for k in KS}
    mrr = sum(1 / r for _, r in ranks if r is not None) / len(ranks)
    by_cat: dict[str, list[bool]] = {}
    for q, r in ranks:
        by_cat.setdefault(q.category, []).append(r is not None and r <= 5)
    return {
        "recall": recall, "mrr": mrr,
        "by_category": {c: sum(v) / len(v) for c, v in by_cat.items()},
        "misses_at_5": [q.text for q, r in ranks if r is None or r > 5],
    }


async def benchmark(embedder: EmbeddingPort | None = None, path: Path = RETRIEVAL_FILE) -> dict[str, Any]:
    items, queries = load_corpus(path)
    methods = list(KEYWORD_METHODS)
    vectors = None
    if embedder is not None:
        embedded = await embedder.embed([i.content for i in items])
        vectors = {i.id: v for i, v in zip(items, embedded, strict=True)}
        methods += VECTOR_METHODS
    categories = sorted({q.category for q in queries})
    out: dict[str, Any] = {"memories": len(items), "queries": len(queries), "ks": list(KS),
                           "categories": categories, "embedding": embedder.name if embedder else None,
                           "methods": {}}
    with tempfile.TemporaryDirectory(prefix="tracecode-retrieval-") as tmp:
        for m in methods:
            out["methods"][m.name] = await evaluate(m, items, queries, Path(tmp), embedder, vectors)
    return out


def main(argv: list[str] | None = None) -> int:
    from .report import render_retrieval

    p = argparse.ArgumentParser(prog="python -m evals.memory.retrieval")
    p.add_argument("--embedding", choices=("none", "local"), default="none")
    p.add_argument("--model", help="fastembed model (default BAAI/bge-small-zh-v1.5)")
    p.add_argument("--json", type=Path, help="also write the results here (for evals.memory.report --retrieval)")
    p.add_argument("--misses", action="store_true", help="list queries each method misses at k=5")
    args = p.parse_args(argv)
    embedder = None
    if args.embedding == "local":
        from tracecode.adapters.embedding.local import DEFAULT_LOCAL_MODEL, FastEmbedEmbedding

        try:
            embedder = FastEmbedEmbedding(args.model or DEFAULT_LOCAL_MODEL,
                                          cache_dir=Path.home() / ".tracecode" / "models")
        except Exception as e:
            print(f"error: local embedding unavailable ({e})", file=sys.stderr)
            return 2
    result = asyncio.run(benchmark(embedder))
    print(render_retrieval(result))
    if args.misses:
        for name, r in result["methods"].items():
            print(f"\n{name} misses @5: " + "; ".join(r["misses_at_5"]))
    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
