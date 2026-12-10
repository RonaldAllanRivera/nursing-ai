"""Hybrid glossary search against a real migrated Postgres, with the fake embedder. SYNTHETIC."""

from datetime import UTC, datetime
from typing import Any

import pytest
from nursing_core.domain.facility import Locale
from nursing_core.domain.glossary import GlossaryEntry, GlossaryFile, GlossaryMatch
from nursing_core.glossary.fake_embedder import FakeEmbedder
from nursing_core.glossary.retrieval import MIN_FUSED, HybridRetriever
from nursing_core.glossary.seed import SEED_PATH, load_glossary
from nursing_core.storage.glossary import (
    GlossaryUpsert,
    PgGlossaryRepository,
    import_glossary,
    passage_text,
)
from sqlalchemy.ext.asyncio import AsyncEngine

NOW = datetime(2026, 11, 24, 9, 0, tzinfo=UTC)


def entry(
    entry_id: str,
    term: str,
    *meanings: Any,
    variants: tuple[str, ...] = (),
    flag: str = "always",
) -> GlossaryEntry:
    return GlossaryEntry.model_validate(
        {
            "id": entry_id,
            "term": term,
            "type": "shorthand",
            "variants": variants,
            "meanings": meanings or ("a meaning",),
            "example": f"{term} as ordered",
            "ambiguous": len([m for m in meanings if not isinstance(m, dict)]) >= 2,
            "flag": flag,
        }
    )


NAHIHILO = entry("G001", "nahihilo", "feels dizzy", variants=("hilo",))
MS = entry("G002", "MS", "morphine sulfate", "magnesium sulfate", variants=("ms", "M.S."))
BP = entry("G003", "BP", "blood pressure")
RR = entry("G004", "RR", "respiratory rate")
HR = entry("G005", "HR", "heart rate")
IVF = entry("G006", "IVF #2", "second bottle of intravenous fluid", variants=("IVF2",))
US_ONLY = entry("G007", "stabbo", {"text": "a US-only word", "regions": ["en-US"]})


async def load(engine: AsyncEngine, entries: list[GlossaryEntry]) -> PgGlossaryRepository:
    embedder = FakeEmbedder()
    vectors = await embedder.embed([passage_text(e) for e in entries], kind="passage")
    repo = PgGlossaryRepository(engine)
    await repo.upsert(
        [GlossaryUpsert(e, v, embedder.model_name) for e, v in zip(entries, vectors, strict=True)],
        NOW,
    )
    return repo


def retriever(
    repo: PgGlossaryRepository, entries: list[GlossaryEntry], **options: Any
) -> HybridRetriever:
    options = {"min_fused": 0.0, **options}
    seed = GlossaryFile(version="t", review_status="ai_reviewed", terms=tuple(entries))
    return HybridRetriever(repo, FakeEmbedder(), seed=seed, **options)


def by_id(matches: list[GlossaryMatch]) -> dict[str, GlossaryMatch]:
    return {m.entry.id: m for m in matches}


@pytest.mark.asyncio
async def test_exact_and_variant_hits_come_first_with_their_spans(engine: AsyncEngine) -> None:
    entries = [NAHIHILO, MS, BP, RR, HR]
    found = await retriever(await load(engine, entries), entries).retrieve(
        "pt hilo, BP 110/70, ms given", Locale.EN_PH
    )
    hits = by_id(found)
    assert {"G001", "G002", "G003"} == {m.entry.id for m in found[:3]}
    assert hits["G001"].spans == ((3, 7),)
    assert "exact" in hits["G001"].legs
    assert hits["G003"].spans == ((9, 11),)
    assert hits["G002"].spans == ((20, 22),)
    for match in found[3:]:
        assert match.spans == ()
        assert "exact" not in match.legs
    assert all(m.score > 0 for m in found)


@pytest.mark.asyncio
async def test_misspelt_variant_found_by_trigram(engine: AsyncEngine) -> None:
    entries = [NAHIHILO, BP, RR]
    found = by_id(
        await retriever(await load(engine, entries), entries).retrieve(
            "pt nahihillo since morning", Locale.EN_PH
        )
    )
    assert "trigram" in found["G001"].legs
    assert "exact" not in found["G001"].legs
    assert found["G001"].spans == ()


@pytest.mark.asyncio
async def test_short_tokens_are_never_trigram_matched(engine: AsyncEngine) -> None:
    # similarity('ivf', 'ivf #2') is 0.667: without the length floor a bare "IVF" would
    # trigram-match the "IVF #2" entry.
    entries = [IVF, BP]
    found = await retriever(await load(engine, entries), entries).retrieve(
        "IVF running", Locale.EN_PH
    )
    assert all("trigram" not in m.legs for m in found)


@pytest.mark.asyncio
async def test_ambiguous_term_flagged_past_top_k(engine: AsyncEngine) -> None:
    others = [entry(f"G{n:03d}", f"AA{n}", "m") for n in range(10, 15)]
    entries = [NAHIHILO, MS, *others]
    note = " ".join(e.term for e in others) + " nahihillo MS"  # MS last, after top_k exact hits
    found = await retriever(await load(engine, entries), entries, top_k=3).retrieve(
        note, Locale.EN_PH
    )
    assert len(found) == 6  # every exact hit (5 + MS), whatever top_k says; the rest don't fit
    ms = by_id(found)["G002"]
    assert ms.entry.is_ambiguous_for(Locale.EN_PH)
    assert ms.spans == ((note.index("MS"), len(note)),)
    assert "G001" not in by_id(found)


@pytest.mark.asyncio
async def test_top_k_caps_the_entries_that_may_reach_the_prompt(engine: AsyncEngine) -> None:
    misspelt = [entry(f"G{n:03d}", term, "m") for n, term in ((10, "alpaca"), (11, "bravado"))]
    entries = [*misspelt, entry("G012", "charlotte", "m")]
    found = await retriever(await load(engine, entries), entries, top_k=2).retrieve(
        "alpacca bravvado charlottte", Locale.EN_PH
    )
    prompt_ready = [m for m in found if m.legs - {"vector"}]
    assert all("trigram" in m.legs for m in prompt_ready)
    assert sorted(m.entry.id for m in prompt_ready) == ["G010", "G012"]  # bravado is cut
    assert all("exact" not in m.legs for m in found)


@pytest.mark.asyncio
async def test_vector_only_hits_never_push_out_a_trigram_hit(engine: AsyncEngine) -> None:
    exact = [entry("G010", "AAAA", "m"), entry("G011", "BBBB", "m")]
    fillers = [
        entry(f"G{n:03d}", f"zzq{n}", "pt nahihillo cold sweats AAAA BBBB") for n in range(20, 26)
    ]
    entries = [NAHIHILO, *exact, *fillers]
    found = await retriever(await load(engine, entries), entries, top_k=3).retrieve(
        "pt nahihillo cold sweats AAAA BBBB", Locale.EN_PH
    )
    by = by_id(found)
    assert {"G010", "G011"} <= by.keys()
    assert "trigram" in by["G001"].legs  # kept: top_k = 2 exact + this one
    vector_only = [m for m in found if not m.legs - {"vector"}]
    assert vector_only  # measured, at their fused place...
    ids = [m.entry.id for m in found]
    assert all(ids.index(m.entry.id) < ids.index("G001") for m in vector_only)  # ...above it


@pytest.mark.asyncio
async def test_an_exact_hit_comes_first_even_when_outscored(engine: AsyncEngine) -> None:
    entries = [NAHIHILO, HR, BP]
    found = await retriever(await load(engine, entries), entries).retrieve(
        "pt nahihillo HR", Locale.EN_PH
    )
    assert found[0].entry.id == "G005"
    assert found[0].score < max(m.score for m in found[1:])


@pytest.mark.asyncio
async def test_a_note_with_no_prompt_ready_hit_returns_nothing_to_reorder(
    engine: AsyncEngine,
) -> None:
    entries = [NAHIHILO, BP, RR, HR]
    found = await retriever(await load(engine, entries), entries).retrieve(
        "completely unrelated words here", Locale.EN_PH
    )
    assert found == []


@pytest.mark.asyncio
async def test_placeholders_never_match(engine: AsyncEngine) -> None:
    placeholder_like = entry("G008", "PATIENT_1", "a word", variants=("[PATIENT_1]",))
    entries = [placeholder_like, BP]
    found = await retriever(await load(engine, entries), entries).retrieve(
        "[PATIENT_1] [RECORD_NO_2]", Locale.EN_PH
    )
    assert found == []
    mixed = await retriever(await load(engine, entries), entries).retrieve(
        "[PATIENT_1] BP", Locale.EN_PH
    )
    assert {m.entry.id for m in mixed if "exact" in m.legs} == {"G003"}


@pytest.mark.asyncio
async def test_us_only_meaning_not_returned_for_a_ph_note(engine: AsyncEngine) -> None:
    entries = [US_ONLY, BP]
    retrieve = retriever(await load(engine, entries), entries).retrieve
    ph = await retrieve("stabbo given, BP up", Locale.EN_PH)
    us = await retrieve("stabbo given, BP up", Locale.EN_US)
    assert "G007" not in by_id(ph)
    assert "exact" in by_id(us)["G007"].legs


@pytest.mark.asyncio
async def test_locale_drops_entries_from_the_vector_leg_too(engine: AsyncEngine) -> None:
    entries = [US_ONLY, BP]
    found = await retriever(await load(engine, entries), entries).retrieve(
        "a US-only word", Locale.EN_PH
    )
    assert "G007" not in by_id(found)


@pytest.mark.asyncio
async def test_a_title_is_not_an_exact_hit_for_ms(engine: AsyncEngine) -> None:
    entries = [MS, BP, RR]
    retrieve = retriever(await load(engine, entries), entries).retrieve

    def exact(found: list[GlossaryMatch]) -> set[str]:
        return {m.entry.id for m in found if "exact" in m.legs}

    assert "G002" in exact(await retrieve("Ms. Villareal awake", Locale.EN_PH))  # no placeholder
    assert "G002" not in exact(await retrieve("Ms. [PATIENT_1] awake", Locale.EN_PH))
    assert "G002" in exact(await retrieve("MS given IVTT", Locale.EN_PH))
    assert "G002" in exact(await retrieve("ms given", Locale.EN_PH))


@pytest.mark.asyncio
async def test_a_multi_token_variant_matches(engine: AsyncEngine) -> None:
    entries = [IVF, BP]
    found = by_id(
        await retriever(await load(engine, entries), entries).retrieve(
            "IVF #2 running well", Locale.EN_PH
        )
    )
    assert found["G006"].spans == ((0, 6),)


@pytest.mark.asyncio
async def test_flags_come_from_the_seed_not_the_table(engine: AsyncEngine) -> None:
    seed = load_glossary()
    await import_glossary(SEED_PATH, FakeEmbedder(), PgGlossaryRepository(engine), NOW)
    found = by_id(
        await HybridRetriever(
            PgGlossaryRepository(engine), FakeEmbedder(), min_fused=0.0, top_k=8
        ).retrieve("sabi nya nahihilo siya, PR 88", Locale.EN_PH)
    )
    rule = {e.term: e.flag for e in seed.terms}
    never = next(m for m in found.values() if m.entry.term == "siya")
    pr = next(m for m in found.values() if m.entry.term == "PR")
    assert never.entry.flag == rule["siya"] == "never"
    assert pr.entry.flag == rule["PR"] == "unless_number_follows"


@pytest.mark.asyncio
async def test_an_entry_the_seed_lacks_keeps_the_default_flag(engine: AsyncEngine) -> None:
    entries = [BP]
    repo = await load(engine, entries)
    found = await retriever(repo, []).retrieve("BP 110/70", Locale.EN_PH)
    assert by_id(found)["G003"].entry.flag == "always"


def test_min_fused_keeps_a_trigram_hit_ranked_sixth_and_drops_the_seventh() -> None:
    assert 1 / (60 + 6) >= MIN_FUSED > 1 / (60 + 7)


@pytest.mark.asyncio
async def test_exact_hits_ignore_min_fused_but_the_rest_obey_it(engine: AsyncEngine) -> None:
    entries = [NAHIHILO, BP, RR, HR, MS, IVF]
    repo = await load(engine, entries)
    note = "pt nahihilo today, nahihillo"
    strict = await retriever(repo, entries, min_fused=1.0).retrieve(note, Locale.EN_PH)
    assert [m.entry.id for m in strict] == ["G001"]
    relaxed = await retriever(repo, entries, min_fused=0.0).retrieve("pt nahihillo", Locale.EN_PH)
    assert [m.entry.id for m in relaxed] == ["G001"]
    # A trigram-only entry is dropped when its fused score is under the threshold.
    assert (
        await retriever(repo, entries, min_fused=1.0).retrieve("pt nahihillo", Locale.EN_PH) == []
    )
