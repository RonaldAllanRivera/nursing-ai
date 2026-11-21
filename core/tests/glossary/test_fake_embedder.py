"""The fake embedder: deterministic, unit-length vectors of the real model's size."""

import math

import pytest
from nursing_core.glossary import EMBEDDING_DIM
from nursing_core.glossary.fake_embedder import FakeEmbedder
from nursing_core.ports import EmbeddingProvider


def cosine(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True))


@pytest.mark.asyncio
async def test_fake_embedder_is_deterministic_and_normalised() -> None:
    embedder: EmbeddingProvider = FakeEmbedder()
    first = await embedder.embed(["pt c/o hilo since 2am", "MS given IVTT"], kind="query")
    again = await FakeEmbedder().embed(["pt c/o hilo since 2am", "MS given IVTT"], kind="passage")
    assert first == again
    assert embedder.dimension == EMBEDDING_DIM
    assert all(len(v) == EMBEDDING_DIM for v in first)
    assert all(math.isclose(math.sqrt(sum(x * x for x in v)), 1.0) for v in first)


@pytest.mark.asyncio
async def test_fake_embedder_puts_misspellings_near_their_term() -> None:
    words = ["nahihilo", "nahihillo", "bantay"]
    term, typo, other = await FakeEmbedder().embed(words, kind="query")
    assert cosine(term, typo) > 0.6
    assert cosine(term, typo) > cosine(term, other) + 0.4


@pytest.mark.asyncio
async def test_empty_text_is_a_zero_vector_not_an_error() -> None:
    (vector,) = await FakeEmbedder().embed([""], kind="query")
    assert vector == [0.0] * EMBEDDING_DIM
