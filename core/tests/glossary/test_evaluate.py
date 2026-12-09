"""The retrieval evaluation: recall per search leg and fused, on a fixture glossary. SYNTHETIC."""

import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from nursing_core.domain.facility import Locale
from nursing_core.domain.glossary import GlossaryEntry, GlossaryFile
from nursing_core.glossary.evaluate import (
    ROWS,
    GoldQueries,
    Miss,
    NoiseRow,
    Query,
    RecallReport,
    double_letter,
    gold_queries,
    main,
    misspell,
    noise_table,
    recall_at_k,
    render_report,
)
from nursing_core.glossary.fake_embedder import FakeEmbedder
from nursing_core.glossary.fusion import fuse
from nursing_core.glossary.retrieval import MIN_FUSED, HybridRetriever
from nursing_core.storage.glossary import GlossaryUpsert, PgGlossaryRepository, passage_text
from sqlalchemy.ext.asyncio import AsyncEngine

NOW = datetime(2026, 11, 24, 9, 0, tzinfo=UTC)


def entry(entry_id: str, term: str, meaning: str, variants: tuple[str, ...] = ()) -> GlossaryEntry:
    return GlossaryEntry.model_validate(
        {
            "id": entry_id,
            "term": term,
            "type": "shorthand",
            "variants": variants,
            "meanings": (meaning,),
            "example": f"{term} as ordered",
            "ambiguous": False,
        }
    )


CC = entry("G006", "cc", "cubic centimetre")
NAHIHILO = entry("G001", "nahihilo", "feels dizzy", ("hilo",))
BP = entry("G003", "BP", "blood pressure")
RR = entry("G004", "RR", "respiratory rate")
HR = entry("G005", "HR", "heart rate")
FIXTURE = [NAHIHILO, BP, RR, HR]


async def fixture_retriever(
    engine: AsyncEngine, entries: list[GlossaryEntry] = FIXTURE, *, min_fused: float = 0.0
) -> HybridRetriever:
    embedder = FakeEmbedder()
    vectors = await embedder.embed([passage_text(e) for e in entries], kind="passage")
    repo = PgGlossaryRepository(engine)
    await repo.upsert(
        [GlossaryUpsert(e, v, embedder.model_name) for e, v in zip(entries, vectors, strict=True)],
        NOW,
    )
    seed = GlossaryFile(version="t", review_status="ai_reviewed", terms=tuple(entries))
    return HybridRetriever(repo, embedder, seed=seed, min_fused=min_fused)


def q(kind: str, text: str, expected: str) -> Query:
    return Query(kind=kind, text=text, expected=expected, locale=Locale.EN_PH)


@pytest.mark.asyncio
async def test_recall_report_on_a_fixture_glossary(engine: AsyncEngine) -> None:
    retriever = await fixture_retriever(engine)
    report = await recall_at_k(
        retriever,
        [
            q("variant", "hilo", "G001"),
            q("variant", "BP", "G003"),
            q("misspelling", "nahihillo", "G001"),
            q("gold term", "pt hr 88", "G005"),
        ],
    )
    assert report.counts == {"variant": 2, "misspelling": 1, "gold term": 1, "all": 4}
    assert report.ks == (1, 3, 5, 8)
    # Every written form is found by the exact leg and so by the fused order.
    assert report.recall["variant"]["exact"][1] == 1.0
    assert report.recall["variant"]["fused"][1] == 1.0
    assert report.recall["gold term"]["fused"][1] == 1.0
    # A misspelling has no exact hit; the trigram leg finds it, and so does the fused order.
    assert report.recall["misspelling"]["exact"][8] == 0.0
    assert report.recall["misspelling"]["trigram"][1] == 1.0
    assert report.recall["misspelling"]["fused"][1] == 1.0
    assert report.recall["misspelling"]["prompt"][8] == 1.0
    assert report.recall["all"]["fused"][8] == 1.0
    # Recall never falls as k grows.
    for kind in report.recall.values():
        for row in kind.values():
            values = [row[k] for k in report.ks]
            assert values == sorted(values)
    assert report.misses == ()


@pytest.mark.asyncio
async def test_each_leg_measured_alone(engine: AsyncEngine) -> None:
    retriever = await fixture_retriever(engine)
    # "feels dizzy" is the meaning of G001 and written nowhere as a form: only the vector leg can
    # reach it (a small glossary puts every entry among the nearest five), and what only the
    # vector leg finds never reaches the prompt.
    report = await recall_at_k(retriever, [q("meaning", "feels dizzy", "G001")])
    row = report.recall["meaning"]
    assert row["exact"][8] == 0.0
    assert row["trigram"][8] == 0.0
    assert row["vector"][8] == 1.0
    assert row["fused"][8] == 1.0
    assert row["prompt"][8] == 0.0
    assert [m.expected for m in report.misses] == ["G001"]  # missed by what reaches the prompt


@pytest.mark.asyncio
async def test_a_query_nothing_finds_is_listed_as_a_miss(engine: AsyncEngine) -> None:
    retriever = await fixture_retriever(engine)
    report = await recall_at_k(retriever, [q("variant", "zzzzzz", "G999")], ks=(1, 8))
    assert report.ks == (1, 8)
    assert report.recall["variant"]["fused"][8] == 0.0
    assert [(m.text, m.expected) for m in report.misses] == [("zzzzzz", "G999")]


def test_misspell_swaps_the_two_middle_letters() -> None:
    assert misspell("nahihilo") == "nahhiilo"
    assert misspell("cough") == "cuogh"
    assert misspell("abcde") == "acbde"
    assert misspell("abba") is None  # fewer than five letters
    assert misspell("aaaaa") is None  # swapping equal letters changes nothing
    assert misspell("ivf #2") is None  # not a plain word


@pytest.mark.asyncio
async def test_a_phrase_with_two_entries_is_found_when_any_is(engine: AsyncEngine) -> None:
    retriever = await fixture_retriever(engine)
    both = Query("gold term", "BP and zzzzzz", ("G003", "G005"), Locale.EN_PH)
    report = await recall_at_k(retriever, [both])
    assert report.recall["gold term"]["exact"][1] == 1.0  # BP is there
    assert report.all_in_prompt["gold term"] == 0.0  # HR is not
    assert report.misses == ()


@pytest.mark.asyncio
async def test_found_at_k_counts_the_first_k_places_only(engine: AsyncEngine) -> None:
    retriever = await fixture_retriever(engine)
    report = await recall_at_k(retriever, [q("gold term", "BP and HR", "G005")])
    row = report.recall["gold term"]["exact"]
    assert (row[1], row[3]) == (0.0, 1.0)  # HR is the second exact hit: found at 3, not at 1


PH_ONLY = GlossaryEntry.model_validate(
    {
        "id": "G011",
        "term": "nahihilo",
        "type": "taglish",
        "meanings": [{"text": "feels dizzy", "regions": ["en-PH"]}],
        "example": "nahihilo si lola",
        "ambiguous": False,
    }
)
ALPACA = entry("G010", "alpaca", "a wool animal")


def write_two_wards(directory: Path) -> None:
    for name, key, text, term in (
        ("gc-01", "ph-demo", "nahihilo noted, alpacca", "nahihilo"),
        ("gc-02", "us-demo", "BP 110/70 only", "BP"),  # sorts last: must not set the locale
    ):
        (directory / f"{name}.yaml").write_text(
            f"""
id: {name}
facility_key: {key}
patient:
  names_in_notes: []
notes:
  - {{time: "0830", text: "{text}"}}
terms:
  - {{term: {term}, meaning: x, flag: false}}
"""
        )


@pytest.mark.asyncio
async def test_noise_table_counts_each_note_in_its_own_wards_locale(
    engine: AsyncEngine, tmp_path: Path
) -> None:
    entries = [PH_ONLY, ALPACA, BP]
    retriever = await fixture_retriever(engine, entries)
    write_two_wards(tmp_path)
    gold = gold_queries(tmp_path, entries)
    assert [n.locale for n in gold.notes] == [Locale.EN_PH, Locale.EN_US]
    low, high = await noise_table(retriever, gold, [], thresholds=(0.0, 0.05))
    # "alpacca" is a trigram-only entry nobody expected: one extra in the Philippine note (of 2
    # notes), dropped by a threshold above any fused score (three legs at rank 1 score 0.049).
    assert (low.extra_per_gold_note, high.extra_per_gold_note) == (0.5, 0.0)
    # "nahihhilo" is found by the trigram leg only while the Philippine-only entry is searched
    # in the Philippine locale, and lost once the threshold is above its score.
    assert (low.typos_found, low.typos_total) == (1, 1)
    assert (high.typos_found, high.typos_total) == (0, 1)


def test_main_refuses_a_missing_cases_folder(tmp_path: Path, capsys: Any) -> None:
    code = main(
        [
            *("--database-url", "postgresql+asyncpg://u:secret@h/d"),
            *("--cache-dir", str(tmp_path)),
            *("--cases", str(tmp_path / "missing")),
        ],
        embedder_factory=lambda cache_dir: FakeEmbedder(),
    )
    assert code == 1
    assert "no case files" in capsys.readouterr().err


def test_main_refuses_an_unknown_facility(tmp_path: Path, capsys: Any) -> None:
    (tmp_path / "gc-01.yaml").write_text(
        "facility_key: moon-base\npatient: {names_in_notes: []}\nnotes: []\nterms: []\n"
    )
    code = main(
        [
            *("--database-url", "postgresql+asyncpg://u:secret@h/d"),
            *("--cache-dir", str(tmp_path)),
            *("--cases", str(tmp_path)),
            *("--out", str(tmp_path / "r.md")),
        ],
        embedder_factory=lambda cache_dir: FakeEmbedder(),
    )
    assert code == 1
    assert "moon-base" in capsys.readouterr().err


def test_main_reports_an_unreachable_database_without_the_address(
    tmp_path: Path, free_port: int, capsys: Any
) -> None:
    write_case(tmp_path)
    url = f"postgresql+asyncpg://user:secret@127.0.0.1:{free_port}/db"
    code = main(
        [
            *("--database-url", url),
            *("--cache-dir", str(tmp_path)),
            *("--cases", str(tmp_path)),
            *("--out", str(tmp_path / "r.md")),
        ],
        embedder_factory=lambda cache_dir: FakeEmbedder(),
    )
    err = capsys.readouterr().err
    assert code == 1
    assert "database" in err
    assert "secret" not in err
    assert str(free_port) not in err
    assert "Traceback" not in err


def test_double_letter_types_the_middle_letter_twice() -> None:
    assert double_letter("nahihilo") == "nahihhilo"
    assert double_letter("cough") == "couugh"
    assert double_letter("abba") is None


def write_case(directory: Path) -> None:
    (directory / "gc-99.yaml").write_text(
        """
id: GC-99
facility_key: ph-demo
patient:
  names_in_notes: [Liza]
notes:
  - time: "0830"
    text: Liza nahihilo. BP 110/70 and HR 88
  - time: "1000"
    text: nothing to see, informed the family
  - time: "1200"
    text: drank 50cc water
terms:
  - {term: nahihilo, meaning: dizzy, flag: false}
  - {term: HR, meaning: heart rate, flag: false}
  - {term: kagabi, meaning: last night, flag: false}
  - {term: BP 110/70 and HR, meaning: vitals, flag: false}
  - {term: cc, meaning: cubic centimetre, flag: false}
"""
    )


def test_gold_queries_read_the_case_files_directly(tmp_path: Path) -> None:
    write_case(tmp_path)
    found = gold_queries(tmp_path, [*FIXTURE, CC])
    assert [(g.text, g.expected) for g in found.queries] == [
        ("[PATIENT_1] nahihilo.", ("G001",)),
        ("BP 110/70 and HR 88", ("G005",)),
        ("BP 110/70 and HR 88", ("G003", "G005")),  # a phrase expects every entry it holds
        ("drank 50cc water", ("G006",)),  # "50cc" is "50", "cc" to the tokenizer
    ]
    assert all(g.kind == "gold term" and g.locale == Locale.EN_PH for g in found.queries)
    assert found.skipped == ["kagabi"]  # no word of it is in the glossary
    assert found.unplaced == []
    assert (found.listed, len(found.skipped)) == (5, 1)
    assert [(n.text, n.expected) for n in found.notes] == [
        ("[PATIENT_1] nahihilo. BP 110/70 and HR 88", {"G001", "G003", "G005"}),
        ("nothing to see, informed the family", set()),
        ("drank 50cc water", {"G006"}),
    ]


def test_min_fused_is_the_number_the_decision_record_states(repo_root: Path) -> None:
    record = (repo_root / "docs/adr/0014-hybrid-glossary-retrieval.md").read_text()
    stated = re.search(r"`MIN_FUSED = ([0-9.]+)`", record)
    assert stated is not None
    assert float(stated.group(1)) == MIN_FUSED
    assert MIN_FUSED > 0.0


def test_main_writes_the_report(database_url: str, tmp_path: Path) -> None:
    write_case(tmp_path)
    out = tmp_path / "retrieval.md"
    code = main(
        [
            *("--database-url", database_url),
            *("--cache-dir", str(tmp_path / "no-model-needed")),
            *("--cases", str(tmp_path)),
            *("--out", str(out)),
        ],
        embedder_factory=lambda cache_dir: FakeEmbedder(),
        now=NOW,
    )
    assert code == 0
    report = out.read_text()
    assert report.startswith("# Glossary retrieval")
    assert "python -m nursing_core.glossary.evaluate" in report
    assert "2026-11-24" in report
    assert "fake-trigram-hash" in report
    for heading in ("gold term", "variant", "misspelling"):
        assert heading in report
    assert "MIN_FUSED" in report
    assert "kagabi" in report  # the skipped terms are listed


def test_main_refuses_a_cache_without_the_model(tmp_path: Path, capsys: Any) -> None:
    code = main(["--database-url", "postgresql+asyncpg://x/y", "--cache-dir", str(tmp_path)])
    assert code == 1
    assert "embedding model" in capsys.readouterr().err


# One leg alone scores at most 1/61 = 0.0164: just above it, a trigram-only hit needs another
# leg's rank added to reach the prompt.
JUST_ABOVE_ONE_LEG = 0.0165


@pytest.mark.asyncio
async def test_without_the_vector_leg_the_fusion_reads_the_other_legs_only(
    engine: AsyncEngine,
) -> None:
    retriever = await fixture_retriever(engine)
    search = await retriever.search("pt nahihillo, BP 120/80", Locale.EN_PH)
    off = retriever.without_vector(search)
    assert search.legs["vector"]  # the leg found entries
    assert off.legs["vector"] == []
    assert (off.legs["exact"], off.legs["trigram"]) == (
        search.legs["exact"],
        search.legs["trigram"],
    )
    assert off.fused == fuse({"exact": search.legs["exact"], "trigram": search.legs["trigram"]})
    assert off.spans == search.spans


@pytest.mark.asyncio
async def test_the_prompt_with_the_vector_leg_off_is_measured_beside_it(
    engine: AsyncEngine,
) -> None:
    retriever = await fixture_retriever(engine, min_fused=JUST_ABOVE_ONE_LEG)
    report = await recall_at_k(
        retriever, [q("misspelling", "nahihillo", "G001"), q("variant", "BP", "G003")]
    )
    # The trigram leg finds the misspelling alone; with the vector leg's rank added it clears
    # the threshold, without it it does not.
    assert report.recall["misspelling"]["prompt"][8] == 1.0
    assert report.recall["misspelling"]["prompt, vector leg off"][8] == 0.0
    assert report.recall["variant"]["prompt, vector leg off"][1] == 1.0  # exact hits stay
    assert report.misses == ()
    assert [m.text for m in report.misses_vector_off] == ["nahihillo"]
    assert report.all_in_prompt_vector_off == {"misspelling": 0.0, "variant": 1.0, "all": 0.5}


@pytest.mark.asyncio
async def test_noise_with_the_vector_leg_off(engine: AsyncEngine, tmp_path: Path) -> None:
    entries = [PH_ONLY, ALPACA, BP]
    retriever = await fixture_retriever(engine, entries)
    write_two_wards(tmp_path)
    gold = gold_queries(tmp_path, entries)
    (kept,) = await noise_table(retriever, gold, [], thresholds=(JUST_ABOVE_ONE_LEG,))
    (off,) = await noise_table(
        retriever, gold, [], thresholds=(JUST_ABOVE_ONE_LEG,), vector_off=True
    )
    # "nahihhilo" in its note: trigram and vector together clear the threshold, trigram alone not.
    assert (kept.typos_found, kept.typos_total) == (1, 1)
    assert (off.typos_found, off.typos_total) == (0, 1)


def rendered_with_the_leg_off(
    *,
    prompt_off: float,
    misses_off: tuple[Miss, ...],
    prompt: float = 1.0,
    queries: int = 1,
    noise_off: tuple[NoiseRow, ...] = (NoiseRow(MIN_FUSED, 0.0, 0.01, 30, 40),),
) -> str:
    """A report of `queries` misspelling queries, a `prompt` share of them found by the prompt at
    @1; with the leg off a `prompt_off` share is found and `misses_off` are missed."""
    rows = {row: {1: 1.0} for row in ROWS} | {
        "prompt": {1: prompt},
        "prompt, vector leg off": {1: prompt_off},
    }
    report = RecallReport(
        ks=(1,),
        counts={"misspelling": queries, "all": queries},
        recall={"misspelling": rows, "all": rows},
        misses=(),
        all_in_prompt={"gold term": 1.0},
        misses_vector_off=misses_off,
        all_in_prompt_vector_off={"gold term": 1.0},
    )
    return render_report(
        when=NOW.date(),
        model="fake",
        revision="none",
        seed_version="t",
        entry_count=4,
        report=report,
        gold=GoldQueries([], [], [], [], listed=0, queried=[]),
        noise=[NoiseRow(MIN_FUSED, 0.0, 0.01, 31, 40)],
        noise_vector_off=noise_off,
        example_count=99,
        cases_dir=Path("evals/cases"),
    )


def test_the_report_says_plainly_whether_the_leg_off_changes_the_prompt() -> None:
    same = rendered_with_the_leg_off(prompt_off=1.0, misses_off=())
    assert (
        "Recall of what reaches the prompt with the leg off: the same as with it, "
        "for every kind at every k."
    ) in same
    assert "| queries the prompt misses | 0 | 0 |" in same
    assert "| gold terms with every expected entry in it | 1.00 | 1.00 |" in same
    assert "| doubled-letter terms found in their notes | 31 of 40 | 30 of 40 |" in same
    assert "in only one of the two" not in same

    missed = Miss("misspelling", "nahihillo", "G001", in_fused=True)
    changed = rendered_with_the_leg_off(prompt_off=0.0, misses_off=(missed,))
    assert (
        "Recall of what reaches the prompt with the leg off: changes for "
        "misspelling @1 1.00 to 0.00 (1 to 0 of 1); all @1 1.00 to 0.00 (1 to 0 of 1)."
    ) in changed
    assert "| queries the prompt misses | 0 | 1 |" in changed
    assert "- misspelling `nahihillo`: missed with the leg off" in changed


def test_one_query_lost_with_the_leg_off_counts_even_when_the_shares_round_the_same() -> None:
    report = rendered_with_the_leg_off(prompt=0.999, prompt_off=0.998, misses_off=(), queries=1000)
    assert "the same as with it" not in report
    assert "misspelling @1 1.00 to 1.00 (999 to 998 of 1000)" in report


def test_the_leg_off_noise_row_is_the_one_at_min_fused() -> None:
    report = rendered_with_the_leg_off(
        prompt_off=1.0,
        misses_off=(),
        noise_off=(NoiseRow(0.5, 9.0, 9.0, 1, 40), NoiseRow(MIN_FUSED, 0.0, 0.01, 30, 40)),
    )
    assert "| doubled-letter terms found in their notes | 31 of 40 | 30 of 40 |" in report
    assert "| extra per gold note | 0.00 | 0.00 |" in report


GTTS = entry("G021", "gtts", "drops", ("gtts/min",))
NPO = entry("G009", "NPO", "nothing by mouth")


def write_drip_cases(directory: Path) -> None:
    """Two notes: "gtts" written only inside its variant "gtts/min", "NPO" listed in a note that
    doesn't write it and placed in the other, and "RR" written nowhere. The packaged seed has
    all three, as the fixture entries do."""
    for name, text, terms in (
        ("gc-01", "IVF @ 30 gtts/min, infusing well", ("gtts", "NPO", "RR")),
        ("gc-02", "NPO since midnight", ("NPO",)),
    ):
        listed = "\n".join(f"  - {{term: {t}, meaning: x, flag: false}}" for t in terms)
        (directory / f"{name}.yaml").write_text(
            f"""
id: {name}
facility_key: ph-demo
patient:
  names_in_notes: []
notes:
  - {{time: "0830", text: "{text}"}}
terms:
{listed}
"""
        )


def test_a_term_written_only_as_a_variant_is_placed(tmp_path: Path) -> None:
    write_drip_cases(tmp_path)
    found = gold_queries(tmp_path, [GTTS, NPO, RR])
    assert [(g.text, g.expected) for g in found.queries] == [
        ("IVF @ 30 gtts/min, infusing well", ("G021",)),  # "gtts/min" is a form of gtts
        ("NPO since midnight", ("G009",)),
    ]
    assert [n.expected for n in found.notes] == [{"G021"}, {"G009"}]
    # NPO is queried from the other case's note, so only RR is written in no sentence.
    assert (found.queried, found.unplaced, found.skipped) == (["gtts", "NPO"], ["RR"], [])
    assert found.listed == 3


def test_the_coverage_line_counts_the_terms_actually_queried(
    database_url: str, tmp_path: Path
) -> None:
    write_drip_cases(tmp_path)
    out = tmp_path / "retrieval.md"
    code = main(
        [
            *("--database-url", database_url),
            *("--cache-dir", str(tmp_path / "no-model-needed")),
            *("--cases", str(tmp_path)),
            *("--out", str(out)),
        ],
        embedder_factory=lambda cache_dir: FakeEmbedder(),
        now=NOW,
    )
    assert code == 0
    report = out.read_text()
    assert (
        "2 of 3 listed gold terms are queried. Not queried: 0 holding no glossary word, "
        "and 1 found in no note's sentence."
    ) in report
    assert "Gold terms found in no sentence (1): `RR`." in report


def test_a_phrase_is_placed_where_every_entry_it_expects_is_written(tmp_path: Path) -> None:
    (tmp_path / "gc-01.yaml").write_text(
        """
id: gc-01
facility_key: ph-demo
patient:
  names_in_notes: []
notes:
  - {time: "0800", text: "NPO since midnight."}
  - {time: "1000", text: "RR 20 and NPO still."}
terms:
  - {term: RR and NPO, meaning: x, flag: false}
"""
    )
    found = gold_queries(tmp_path, [NPO, RR])
    # The first note holds only one of the two entries: the query is the sentence holding both,
    # so each expected entry stays an exact hit.
    assert [(g.text, g.expected) for g in found.queries] == [
        ("RR 20 and NPO still.", ("G009", "G004"))
    ]
    assert [n.expected for n in found.notes] == [set(), {"G004", "G009"}]
