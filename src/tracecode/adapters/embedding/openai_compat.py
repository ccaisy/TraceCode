"""Embeddings over any OpenAI-compatible `/embeddings` endpoint.

DeepSeek and Anthropic have no embedding API, so this targets OpenAI-compatible
hosts (SiliconFlow, Alibaba Bailian, OpenAI, a local vLLM / Ollama server, ...).
The default is BAAI/bge-m3 on SiliconFlow: multilingual, strong on Chinese.

Like the LLM adapters, the SDK client never retries (`max_retries=0`). A failed
call surfaces as an exception and the memory service falls back to keyword-only
recall for that turn instead of blocking it.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

DEFAULT_BASE_URL = "https://api.siliconflow.cn/v1"
DEFAULT_MODEL = "BAAI/bge-m3"
DEFAULT_DIM = 1024
MAX_BATCH = 32


@dataclass(frozen=True)
class OpenAIEmbeddingSettings:
    api_key: str
    model: str = DEFAULT_MODEL
    base_url: str = DEFAULT_BASE_URL
    dim: int = DEFAULT_DIM
    timeout_s: float = 20.0


class OpenAICompatibleEmbedding:
    def __init__(self, settings: OpenAIEmbeddingSettings, client=None) -> None:  # noqa: ANN001
        if client is None:
            from openai import AsyncOpenAI

            client = AsyncOpenAI(
                api_key=settings.api_key, base_url=settings.base_url, max_retries=0, timeout=settings.timeout_s
            )
        self._client = client
        self._settings = settings
        self.name = settings.model
        self.dim = settings.dim

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        out: list[list[float]] = []
        for start in range(0, len(texts), MAX_BATCH):
            batch = list(texts[start : start + MAX_BATCH])
            resp = await self._client.embeddings.create(model=self._settings.model, input=batch)
            vectors = [list(d.embedding) for d in sorted(resp.data, key=lambda d: d.index)]
            if len(vectors) != len(batch):
                raise ValueError(f"embedding endpoint returned {len(vectors)} vectors for {len(batch)} texts")
            out.extend(vectors)
        return out
