"""Local embeddings with fastembed (ONNX runtime, no torch, no network after the
first model download). Needs the optional extra: `uv sync --extra local-embed`.

The default BAAI/bge-small-zh-v1.5 (512 dims, ~100 MB) handles Chinese and
English. Inference runs in a worker thread so the event loop stays responsive.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from pathlib import Path

DEFAULT_LOCAL_MODEL = "BAAI/bge-small-zh-v1.5"


class FastEmbedEmbedding:
    def __init__(self, model: str = DEFAULT_LOCAL_MODEL, cache_dir: Path | None = None) -> None:
        try:
            from fastembed import TextEmbedding
        except ImportError as e:  # pragma: no cover - depends on the optional extra
            raise RuntimeError("local embeddings need the 'local-embed' extra: uv sync --extra local-embed") from e
        self._model = TextEmbedding(model_name=model, cache_dir=str(cache_dir) if cache_dir else None)
        self.name = model
        self.dim = len(next(iter(self._model.embed(["dim probe"]))))

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        return await asyncio.to_thread(lambda: [v.tolist() for v in self._model.embed(list(texts))])
