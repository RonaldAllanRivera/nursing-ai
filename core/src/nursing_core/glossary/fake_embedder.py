"""A fake embedding model for tests and the evals at $0: same text, same vector, on any machine.

Each text's character trigrams (lower-cased, padded like `pg_trgm`) are hashed into a vector of
the real model's dimension and normalised, so spellings that share trigrams ("nahihilo",
"nahihillo") point the same way and unrelated words don't. It knows nothing of meaning.
"""

import hashlib
import math
from collections.abc import Sequence
from typing import Literal

from nursing_core.glossary import EMBEDDING_DIM


class FakeEmbedder:
    """An `EmbeddingProvider` that needs no model, no network and no money."""

    model_name: str = "fake-trigram-hash"

    def __init__(self, dimension: int = EMBEDDING_DIM) -> None:
        self.dimension = dimension

    async def embed(
        self, texts: Sequence[str], *, kind: Literal["query", "passage"]
    ) -> list[list[float]]:
        return [self._vector(text) for text in texts]

    def _vector(self, text: str) -> list[float]:
        vector = [0.0] * self.dimension
        for word in text.lower().split():
            padded = f"  {word} "
            for i in range(len(padded) - 2):
                digest = hashlib.blake2b(padded[i : i + 3].encode(), digest_size=8).digest()
                number = int.from_bytes(digest, "big")
                vector[number % self.dimension] += 1.0 if number & (1 << 63) else -1.0
        norm = math.sqrt(sum(v * v for v in vector))
        return [v / norm for v in vector] if norm else vector
