"""Embedding adapters (implement EmbeddingPort).

`local.FastEmbedEmbedding` is not imported here: it needs the optional
`local-embed` extra, so bootstrap imports it lazily.
"""

from .fake import HashingEmbedding
from .openai_compat import OpenAICompatibleEmbedding, OpenAIEmbeddingSettings

__all__ = ["HashingEmbedding", "OpenAICompatibleEmbedding", "OpenAIEmbeddingSettings"]
