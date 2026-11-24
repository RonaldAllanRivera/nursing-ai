"""Finding the glossary entries that explain a redacted note: three searches, merged by rank.

- exact: a term or variant written in the note (whole tokens, case-folded);
- trigram: a word in the note spelt like a term or variant (misspellings, "nahihillo");
- vector: a sentence of the note close in meaning to an entry (cosine distance).

`top_k` caps the entries that may reach the prompt: those with an exact, variant or trigram hit.
Every exact hit is returned whatever `top_k` says, because dropping an ambiguous abbreviation the
nurse actually wrote is the one mistake this search must not make; they come first. Then come the
best other entries with a trigram hit, by fused score, until the prompt-ready entries number
`top_k`. An entry only the vector leg found (`legs == {"vector"}`) is returned for measurement, at
its fused place, but only when it ranks above the last prompt-ready entry returned: it reorders the
list and never displaces a prompt-ready entry. Entries below `min_fused` are dropped, exact hits
excepted.
"""

import re
from collections.abc import Iterable
from typing import Final

from nursing_core.domain.facility import Locale
from nursing_core.domain.glossary import (
    GlossaryEntry,
    GlossaryFile,
    GlossaryMatch,
    SearchLeg,
    normal_form,
)
from nursing_core.glossary.fusion import fuse
from nursing_core.glossary.seed import load_glossary
from nursing_core.glossary.tokens import PLACEHOLDER, find_form, note_tokens
from nursing_core.ports import EmbeddingProvider
from nursing_core.storage.glossary import PgGlossaryRepository

# Provisional: nothing below this fused score is dropped yet. The retrieval evaluation measures
# the right value and replaces this constant.
MIN_FUSED: Final = 0.0

# A word with fewer letters and digits than this has too few trigrams for a similarity to mean
# anything ("pr" and "po" share one of three), and the short abbreviations are matched exactly.
MIN_TRIGRAM_LENGTH: Final = 4

# How many nearest entries each sentence contributes to the vector leg. A note rarely holds more
# than a few ambiguous or unfamiliar words per sentence; more would only fill the list with noise.
VECTOR_PER_SENTENCE: Final = 5

_SENTENCE_BREAK = re.compile(r"(?<=[.!?])\s+|\n+")


def sentences(redacted_text: str) -> list[str]:
    """The note's sentences with placeholders removed, empty ones dropped."""
    parts = (PLACEHOLDER.sub(" ", part) for part in _SENTENCE_BREAK.split(redacted_text))
    return [" ".join(part.split()) for part in parts if part.strip()]


class HybridRetriever:
    """`GlossaryRetriever` over the glossary table: exact, trigram and vector, fused."""

    def __init__(
        self,
        repo: PgGlossaryRepository,
        embedder: EmbeddingProvider,
        *,
        top_k: int = 8,
        rrf_k: int = 60,
        min_trigram: float = 0.6,
        min_fused: float,
        seed: GlossaryFile | None = None,
    ) -> None:
        self._repo = repo
        self._embedder = embedder
        self._top_k = top_k
        self._rrf_k = rrf_k
        self._min_trigram = min_trigram
        self._min_fused = min_fused
        # The table has no flag column, so each entry's flag rule is read from the seed.
        self._flags = {e.id: e.flag for e in (seed or load_glossary()).terms}

    async def retrieve(self, redacted_text: str, locale: Locale) -> list[GlossaryMatch]:
        entries = {
            e.id: e.model_copy(update={"flag": self._flags.get(e.id, e.flag)})
            for e in await self._repo.entries()
            if e.meanings_for(locale)  # no meaning here: dropped from every leg
        }
        ids = list(entries)
        spans = _exact_spans(redacted_text, entries.values())
        exact = sorted(spans, key=lambda entry_id: (spans[entry_id][0][0], entry_id))

        words = sorted(
            {
                normal_form(t.text)
                for t in note_tokens(redacted_text)
                if sum(c.isalnum() for c in t.text) >= MIN_TRIGRAM_LENGTH
            }
        )
        similarity = await self._repo.trigram_scores(words, self._min_trigram, ids)
        trigram = sorted(similarity, key=lambda entry_id: (-similarity[entry_id], entry_id))

        queries = sentences(redacted_text)
        vectors = await self._embedder.embed(queries, kind="query") if queries else []
        distance = await self._repo.vector_distances(vectors, VECTOR_PER_SENTENCE, ids)
        vector = sorted(distance, key=lambda entry_id: (distance[entry_id], entry_id))

        legs: dict[SearchLeg, list[str]] = {"exact": exact, "trigram": trigram, "vector": vector}
        fused = fuse({name: ranked for name, ranked in legs.items()}, k=self._rrf_k)

        def match(entry_id: str, score: float) -> GlossaryMatch:
            return GlossaryMatch(
                entry=entries[entry_id],
                legs=frozenset(name for name, ranked in legs.items() if entry_id in ranked),
                score=score,
                spans=tuple(spans.get(entry_id, ())),
            )

        # Exact hits first, whatever top_k says. Then the other prompt-ready entries (a trigram
        # hit) by fused score until prompt-ready entries number top_k. A vector-only entry is
        # returned only when it ranks above the last of those: it can reorder, never displace.
        result = [match(i, s) for i, s in fused if i in spans]
        budget = self._top_k - len(result)
        rest = [match(i, s) for i, s in fused if i not in spans and s >= self._min_fused]
        taken = end = 0
        for position, candidate in enumerate(rest):
            if candidate.legs.isdisjoint(("exact", "trigram")):  # vector only
                continue
            if taken >= budget:
                break
            taken += 1
            end = position + 1
        return result + rest[:end]


def _exact_spans(
    redacted_text: str, entries: Iterable[GlossaryEntry]
) -> dict[str, list[tuple[int, int]]]:
    tokens = note_tokens(redacted_text)
    spans: dict[str, list[tuple[int, int]]] = {}
    for entry in entries:
        found = sorted({s for form in entry.forms for s in find_form(redacted_text, tokens, form)})
        if found:
            spans[entry.id] = found
    return spans
