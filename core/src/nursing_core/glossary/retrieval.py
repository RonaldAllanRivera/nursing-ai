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
from dataclasses import dataclass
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

# The lowest fused score at which an entry found only by fuzzy search is kept. One leg alone scores
# at most 1/61 = 0.0164 and a leg's 7th place and below score under 0.015, so this cuts a
# trigram-only hit ranked 7th or lower and keeps every other. Chosen from the retrieval
# evaluation's noise table (docs/evals/retrieval.md) and recorded in ADR 0014.
MIN_FUSED: Final = 0.015

# A word with fewer letters and digits than this has too few trigrams for a similarity to mean
# anything ("pr" and "po" share one of three), and the short abbreviations are matched exactly.
MIN_TRIGRAM_LENGTH: Final = 4

# How many nearest entries each sentence contributes to the vector leg. A note rarely holds more
# than a few ambiguous or unfamiliar words per sentence; more would only fill the list with noise.
VECTOR_PER_SENTENCE: Final = 5

_SENTENCE_BREAK = re.compile(r"(?<=[.!?])\s+|\n+")


def split_sentences(text: str) -> list[str]:
    """The text cut after a full stop, question or exclamation mark, and at line breaks."""
    return _SENTENCE_BREAK.split(text)


def sentences(redacted_text: str) -> list[str]:
    """The note's sentences with placeholders removed, empty ones dropped."""
    parts = (PLACEHOLDER.sub(" ", part) for part in split_sentences(redacted_text))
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
        return self.select(await self.search(redacted_text, locale))

    async def search(self, redacted_text: str, locale: Locale) -> "Search":
        """Run the three searches and fuse them; `select` then picks what to return."""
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
        return Search(entries=entries, spans=spans, legs=legs, fused=fused)

    def select(self, search: "Search", min_fused: float | None = None) -> list[GlossaryMatch]:
        """What `retrieve` returns from a search, under `min_fused` (default: the retriever's)."""
        threshold = self._min_fused if min_fused is None else min_fused

        def match(entry_id: str, score: float) -> GlossaryMatch:
            return GlossaryMatch(
                entry=search.entries[entry_id],
                legs=frozenset(name for name, ranked in search.legs.items() if entry_id in ranked),
                score=score,
                spans=tuple(search.spans.get(entry_id, ())),
            )

        # Exact hits first, whatever top_k says. Then the other prompt-ready entries (a trigram
        # hit) by fused score until prompt-ready entries number top_k. A vector-only entry is
        # returned only when it ranks above the last of those: it can reorder, never displace.
        result = [match(i, s) for i, s in search.fused if i in search.spans]
        budget = self._top_k - len(result)
        rest = [match(i, s) for i, s in search.fused if i not in search.spans and s >= threshold]
        taken = end = 0
        for position, candidate in enumerate(rest):
            if candidate.legs.isdisjoint(("exact", "trigram")):  # vector only
                continue
            if taken >= budget:
                break
            taken += 1
            end = position + 1
        return result + rest[:end]

    def without_vector(self, search: "Search") -> "Search":
        """The search with the vector leg's ranking left out of the fusion (its weight 0), the
        other legs as found: what the evaluation measures the leg against. `retrieve` never uses
        it."""
        legs: dict[SearchLeg, list[str]] = {**search.legs, "vector": []}
        return Search(
            entries=search.entries,
            spans=search.spans,
            legs=legs,
            fused=fuse({name: ranked for name, ranked in legs.items()}, k=self._rrf_k),
        )


@dataclass(frozen=True)
class Search:
    """One note's three rankings and their fusion, before the prompt's cut."""

    entries: dict[str, GlossaryEntry]
    spans: dict[str, list[tuple[int, int]]]
    legs: dict[SearchLeg, list[str]]
    fused: list[tuple[str, float]]  # every entry any leg found, best first

    @property
    def fused_order(self) -> list[str]:
        """The fused ranking with every exact hit first, as `retrieve` orders them."""
        return [i for i, _ in self.fused if i in self.spans] + [
            i for i, _ in self.fused if i not in self.spans
        ]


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
