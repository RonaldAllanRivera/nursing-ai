"""The retrieval evaluation: recall per search leg and fused, on a fixture glossary. SYNTHETIC."""

import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from nursing_core.domain.facility import Locale
from nursing_core.domain.glossary import GlossaryEntry, GlossaryFile
from nursing_core.glossary.evaluate import (
    Query,
    double_letter,
    gold_queries,
    main,
    misspell,
    noise_table,
    recall_at_k,
)
from nursing_core.glossary.fake_embedder import FakeEmbedder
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
    engine: AsyncEngine, entries: list[GlossaryEntry] = FIXTURE
) -> HybridRetriever:
    embedder = FakeEmbedder()
    vectors = await embedder.embed([passage_text(e) for e in entries], kind="passage")
    repo = PgGlossaryRepository(engine)
    await repo.upsert(
        [GlossaryUpsert(e, v, embedder.model_name) for e, v in zip(entries, vectors, strict=True)],
        NOW,
    )
    seed = GlossaryFile(version="t", review_status="ai_reviewed", terms=tuple(entries))
    return HybridRetriever(repo, embedder, seed=seed, min_fused=0.0)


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
