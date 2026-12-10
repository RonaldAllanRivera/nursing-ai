"""Claude's section labels from an eval run, compared with the classifier's on the same phrases."""

import json
import shutil
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from nursing_core.domain.notes import (
    DraftLine,
    FdarDraft,
    FdarEntry,
    FdarSection,
    GenerationInfo,
    LineReview,
    LineStatus,
    SourceQuote,
    Span,
)
from nursing_evals.cases import GoldCase, LabelledPhrase, Section, labelled_phrases, load_cases
from nursing_evals.metrics import export_sections, write_sections_export
from nursing_evals.results import DraftRecord, RunConfig, RunResults, save_results
from nursing_evals.sections import claude as claude_module
from nursing_evals.sections.claude import ClaudeRun, compare, read_export, read_run
from nursing_evals.sections.dataset import Prediction, load_phrases
from nursing_evals.sections.metrics import scores

FIXTURE = Path(__file__).parent / "fixtures" / "claude-run.sections.json"
NOW = datetime(2026, 11, 22, 9, 0, tzinfo=UTC)
SECTION_OF: dict[Section, FdarSection] = {
    "D": FdarSection.DATA,
    "A": FdarSection.ACTION,
    "R": FdarSection.RESPONSE,
}
PLANNED = ("GC-01", "GC-02", "GC-03")


@pytest.fixture(scope="module")
def cases() -> list[GoldCase]:
    return load_cases()


@pytest.fixture(scope="module")
def gold() -> list[LabelledPhrase]:
    return load_phrases()


def generation(
    cost: str, latency: int, *, batch: bool = False, provider: str = "anthropic"
) -> GenerationInfo:
    return GenerationInfo(
        provider=provider,  # pyright: ignore[reportArgumentType]
        model="claude-opus-5-5",
        prompt_version="fdar-v1",
        input_tokens=10,
        output_tokens=5,
        cost_usd=Decimal(cost),
        latency_ms=latency,
        batch=batch,
    )


def _line(line_id: str, section: FdarSection, text: str, span: Span | None) -> DraftLine:
    return DraftLine(
        id=line_id,
        section=section,
        text=text,
        ai_text=text,
        status=LineStatus.SOURCE_FOUND,
        review=LineReview.PENDING,
        source_quotes=[] if span is None else [SourceQuote(text=text, span=span)],
        number_mismatches=[],
        ambiguous_terms=[],
    )


def record(
    cases: Sequence[GoldCase],
    case_id: str,
    note_index: int,
    labels: Sequence[tuple[str, Section]],
    gen: GenerationInfo | None,
    *,
    repeat: int = 1,
    failed: bool = False,
) -> DraftRecord:
    """A draft of one note whose lines quote the given gold phrases under the given sections."""
    text = next(c for c in cases if c.id == case_id).notes[note_index].text
    lines: list[DraftLine] = []
    for i, (quote, section) in enumerate(labels):
        start = text.find(quote)
        assert start >= 0
        span = Span(start=start, end=start + len(quote))
        lines.append(
            _line(f"{case_id}-{note_index}-{repeat}-{i}", SECTION_OF[section], quote, span)
        )
    entry = FdarEntry(
        focus=_line(f"{case_id}-{note_index}-{repeat}-head", FdarSection.FOCUS, "Focus", None),
        data=[ln for ln in lines if ln.section is FdarSection.DATA],
        action=[ln for ln in lines if ln.section is FdarSection.ACTION],
        response=[ln for ln in lines if ln.section is FdarSection.RESPONSE],
    )
    return DraftRecord(
        case_id=case_id,
        note_index=note_index,
        repeat=repeat,
        failure="InvalidModelOutput: x" if failed else None,
        draft=None if failed else FdarDraft(entries=[entry]),
        checklist=[],
        generation=gen,
        request_hits=[],
        output_hits=[],
    )


def results_of(
    records: Sequence[DraftRecord],
    case_ids: Sequence[str] = PLANNED,
    run_id: str = "run-1",
    latency_sample: int = 0,
) -> RunResults:
    return RunResults(
        run_id=run_id,
        config=RunConfig(
            provider="anthropic", repeats=2, case_ids=tuple(case_ids), latency_sample=latency_sample
        ),
        prompt_sha256="0" * 64,
        sdk_version="0",
        git_commit="abc",
        started_at=NOW,
        finished_at=NOW,
        records=list(records),
    )


def main_run(cases: Sequence[GoldCase]) -> RunResults:
    """GC-01 (two notes) and GC-02 are drafted; GC-03 has no record; GC-02's second note failed.

    Claude gets two labels wrong: "Oral meds given as ordered" (gold A) and "Resting" (gold D).
    Repeat 2 holds another cost, time and label, which must not be counted.
    """
    first: list[tuple[str, Section]] = [
        ("says she feels better", "D"),
        ("BP 110/70, PR 78, RR 18, BT 36.8", "D"),
    ]
    return results_of(
        [
            record(
                cases,
                "GC-01",
                0,
                [*first, ("Oral meds given as ordered", "R")],
                generation("0.10", 1000),
            ),
            record(
                cases,
                "GC-01",
                1,
                [("Ate half of her breakfast", "D"), ("Resting", "A")],
                generation("0.05", 50000, batch=True),  # queue time, not drafting time
            ),
            record(
                cases,
                "GC-02",
                0,
                [("nanghihina daw", "D"), ("TSB done", "A")],
                generation("0.20", 3000),
            ),
            record(cases, "GC-02", 1, [], None, failed=True),
            record(
                cases,
                "GC-01",
                0,
                [("Oral meds given as ordered", "A")],
                generation("9.99", 99999),
                repeat=2,
            ),
        ]
    )


Wrong = dict[tuple[str, str], Section]


def never_saw(gold: Sequence[LabelledPhrase], wrong: Wrong | None = None) -> list[Prediction]:
    """Stand-in for the classifier's out-of-case predictions: the gold, except `wrong`."""
    wrong = wrong or {}
    return [
        Prediction(
            case_id=p.case_id,
            quote=p.quote,
            truth=p.section,
            predicted=wrong.get((p.case_id, p.quote), p.section),
            true_probability=None,
        )
        for p in gold
    ]


def run_of(
    phrases: Sequence[LabelledPhrase], planned: frozenset[str] | None = frozenset(PLANNED)
) -> ClaudeRun:
    return ClaudeRun(
        run_id="run-1",
        model="claude-opus-5-5",
        phrases=list(phrases),
        planned_cases=planned,
        results_read=True,
        cost_usd=None,
        costed_phrases=0,
        median_latency_ms=None,
        timed_notes=0,
        timed_phrases=0,
    )


def test_claude_side_read_from_an_export(
    cases: list[GoldCase], gold: list[LabelledPhrase], tmp_path: Path
) -> None:
    save_results(main_run(cases), tmp_path)
    export = tmp_path / "run-1.sections.json"
    shutil.copy(FIXTURE, export)

    run = read_run(cases, export=export)  # finds run-1.json beside the export

    assert run.run_id == "run-1"
    assert run.model == "claude-opus-5-5"
    assert run.results_read is True
    assert run.planned_cases == frozenset(PLANNED)
    assert run.phrases == read_export(FIXTURE)
    assert len(run.phrases) == 7
    # Repeat 1 only (the failed note and repeat 2 do not count). 0.10 + 0.05 + 0.20 = 0.35; the
    # 9.99 of repeat 2 is left out. The notes' gold phrases: GC-01 note 0 has 5, note 1 has 4,
    # GC-02 note 0 has 6.
    assert run.cost_usd == Decimal("0.35")
    assert run.costed_phrases == 15
    # The batch answer's 50000 ms is queue time; the median of 1000 and 3000 is 2000, over the
    # two timed notes (GC-01 note 0 and GC-02 note 0: 5 + 6 = 11 phrases).
    assert run.median_latency_ms == 2000.0
    assert (run.timed_notes, run.timed_phrases) == (2, 11)

    # Gold phrases of the three planned cases: 9 + 10 + 10 = 29 (derived, as the cases may grow).
    planned_gold = sum(len(c.facts) for c in cases if c.id in PLANNED)
    comparison = compare(gold, run, never_saw(gold))
    assert comparison.gold_phrases == planned_gold
    assert comparison.labelled == 7
    assert comparison.claude is not None
    assert comparison.claude.phrases == 7
    # Five of the seven labelled phrases are right: 5 / 7.
    assert comparison.claude.accuracy == pytest.approx(5 / 7)
    # Cost 0.35 over the 15 phrases of the three notes drafted: 0.35 / 15 * 1000 = 23.33...
    assert comparison.claude_cost_per_1000_usd is not None
    assert float(comparison.claude_cost_per_1000_usd) == pytest.approx(23.3333333)
    # Time 2000 ms * 2 timed notes / 11 phrases * 1000 = 363636.36...
    assert comparison.claude_ms_per_1000 == pytest.approx(363636.3636)
    assert (comparison.run_id, comparison.model, comparison.results_read) == (
        "run-1",
        "claude-opus-5-5",
        True,
    )


def test_classifier_scored_on_the_same_phrases_as_claude(gold: list[LabelledPhrase]) -> None:
    run = run_of(read_export(FIXTURE))
    wrong: Wrong = {
        ("GC-01", "Oral meds given as ordered"): "D",  # a phrase Claude labelled
        ("GC-03", "NPO pa"): "A",  # a phrase Claude never labelled: must not count
    }
    comparison = compare(gold, run, never_saw(gold, wrong))
    assert comparison.classifier is not None
    labelled = {(p.case_id, p.quote) for p in run.phrases}
    same = [p for p in gold if (p.case_id, p.quote) in labelled]
    assert comparison.classifier == scores(
        [p.section for p in same], [wrong.get((p.case_id, p.quote), p.section) for p in same]
    )
    # One of the seven is wrong: 6 / 7 (over every planned phrase it would be 27 / 29).
    assert comparison.classifier.phrases == 7
    assert comparison.classifier.accuracy == pytest.approx(6 / 7)


def test_a_case_missing_from_the_export_still_counts(
    cases: list[GoldCase], gold: list[LabelledPhrase], tmp_path: Path
) -> None:
    planned = ("GC-01", "GC-02", "GC-03", "GC-05")
    results = results_of(
        [
            record(cases, "GC-01", 0, [("says she feels better", "D")], generation("0.10", 1000)),
            record(cases, "GC-02", 0, [], generation("0.10", 1000)),  # a draft that quoted nothing
            record(cases, "GC-05", 0, [], None, failed=True),  # a draft that failed
            # GC-03: no record at all
        ],
        planned,
    )
    save_results(results, tmp_path / "evals" / "results")  # the sibling of the export
    run = read_run(cases, export=write_sections_export(results, cases, tmp_path))
    assert {p.case_id for p in run.phrases} == {"GC-01"}
    assert run.planned_cases == frozenset(planned)  # never the cases found in the export
    comparison = compare(gold, run, never_saw(gold))
    assert comparison.gold_phrases == sum(len(c.facts) for c in cases if c.id in planned)
    assert comparison.labelled == 1


def test_export_alone_counts_every_gold_case(
    cases: list[GoldCase], gold: list[LabelledPhrase], tmp_path: Path
) -> None:
    export = tmp_path / "lonely.sections.json"
    shutil.copy(FIXTURE, export)
    run = read_run(cases, export=export)
    assert run.run_id == "lonely"
    assert run.model == "unknown"
    assert run.results_read is False
    assert run.planned_cases is None
    assert (run.cost_usd, run.median_latency_ms) == (None, None)
    assert (run.costed_phrases, run.timed_notes, run.timed_phrases) == (0, 0, 0)
    comparison = compare(gold, run, never_saw(gold))
    assert comparison.results_read is False
    assert comparison.gold_phrases == len(gold)
    assert comparison.labelled == 7
    assert comparison.claude_cost_per_1000_usd is None
    assert comparison.claude_ms_per_1000 is None


def test_labels_from_the_results_file_match_its_export(
    cases: list[GoldCase], tmp_path: Path
) -> None:
    results = main_run(cases)
    results_path = save_results(results, tmp_path / "evals" / "results")
    export_path = write_sections_export(results, cases, tmp_path)
    from_results = read_run(cases, results=results_path)
    from_export = read_run(cases, export=export_path)
    assert from_results.phrases == from_export.phrases == export_sections(results, cases)
    assert from_results == from_export
    # The checked-in fixture is exactly what this run exports.
    assert from_results.phrases == read_export(FIXTURE)


def test_a_run_naming_no_cases_plans_every_case(
    cases: list[GoldCase], gold: list[LabelledPhrase], tmp_path: Path
) -> None:
    results = results_of(
        [record(cases, "GC-01", 0, [("says she feels better", "D")], generation("0.10", 1000))],
        case_ids=(),
    )
    run = read_run(cases, results=save_results(results, tmp_path))
    assert run.planned_cases is None
    comparison = compare(gold, run, never_saw(gold))
    assert comparison.gold_phrases == len(gold)
    assert comparison.labelled == 1


def test_nothing_labelled_scores_none(
    cases: list[GoldCase], gold: list[LabelledPhrase], tmp_path: Path
) -> None:
    export = tmp_path / "empty.sections.json"
    export.write_text("[]", encoding="utf-8")
    comparison = compare(gold, read_run(cases, export=export), never_saw(gold))
    assert comparison.labelled == 0
    assert comparison.claude is None
    assert comparison.classifier is None
    assert comparison.gold_phrases == len(gold)


def test_export_with_an_unknown_phrase_is_refused(gold: list[LabelledPhrase]) -> None:
    unknown = LabelledPhrase(case_id="GC-01", quote="not in the gold", section="D")
    unplanned = next(p for p in gold if p.case_id == "GC-04")
    for bad in (unknown, unplanned):
        with pytest.raises(ValueError, match="doesn't match the gold cases"):
            compare(gold, run_of([bad]), never_saw(gold))
    with pytest.raises(ValueError, match="doesn't match the gold cases"):
        compare(gold, run_of([], frozenset({"ZZ-99"})), never_saw(gold))


def test_read_run_refuses_an_export_quoting_a_phrase_not_in_the_gold(
    cases: list[GoldCase], tmp_path: Path
) -> None:
    export = tmp_path / "old.sections.json"
    export.write_text(
        json.dumps([{"case_id": "GC-01", "quote": "not in the gold", "section": "D"}]),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="doesn't match the gold cases"):
        read_run(cases, export=export)


def test_read_run_refuses_results_planning_a_case_the_gold_lacks(
    cases: list[GoldCase], tmp_path: Path
) -> None:
    results = save_results(results_of([], ("GC-01", "ZZ-99")), tmp_path)
    with pytest.raises(ValueError, match="doesn't match the gold cases"):
        read_run(cases, results=results)


@pytest.mark.parametrize(("case_id", "note_index"), [("GC-01", 9), ("ZZ-99", 0), ("GC-01", -1)])
def test_a_record_for_no_gold_note_is_refused_with_its_path(
    cases: list[GoldCase], tmp_path: Path, case_id: str, note_index: int
) -> None:
    # A stray record would add its cost and time to Claude's side (a $20 run read as $40).
    good = record(cases, "GC-01", 0, [("says she feels better", "D")], generation("20.00", 1000))
    stray = good.model_copy(update={"case_id": case_id, "note_index": note_index})
    path = save_results(results_of([good, stray], case_ids=()), tmp_path)
    with pytest.raises(ValueError, match="no gold note") as error:
        read_run(cases, results=path)
    assert str(path) in str(error.value)
    assert f"{case_id} note {note_index}" in str(error.value)
    assert len(str(error.value).splitlines()) == 1


def test_a_note_drafted_twice_at_one_repeat_is_refused(
    cases: list[GoldCase], tmp_path: Path
) -> None:
    once = record(cases, "GC-01", 0, [("says she feels better", "D")], generation("0.10", 1000))
    path = save_results(results_of([once, once], case_ids=()), tmp_path)
    with pytest.raises(ValueError, match="GC-01 note 0 repeat 1 is drafted twice") as error:
        read_run(cases, results=path)
    assert str(path) in str(error.value)


def test_a_bad_results_file_is_refused_with_its_path(cases: list[GoldCase], tmp_path: Path) -> None:
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"run_id": "x", "surprise": 1}), encoding="utf-8")
    with pytest.raises(ValueError, match=r"bad\.json"):
        read_run(cases, results=bad)
    with pytest.raises(ValueError, match=r"missing\.json"):
        read_run(cases, results=tmp_path / "missing.json")
    # A sibling results file that is bad is refused by its own path.
    export = tmp_path / "bad.sections.json"
    export.write_text("[]", encoding="utf-8")
    with pytest.raises(ValueError, match=r"bad\.json"):
        read_run(cases, export=export)


def test_a_bad_export_is_refused_with_its_path(tmp_path: Path) -> None:
    for name, body in (("junk.sections.json", "not json"), ("odd.sections.json", '[{"x": 1}]')):
        path = tmp_path / name
        path.write_text(body, encoding="utf-8")
        with pytest.raises(ValueError, match=name.replace(".", r"\.")):
            read_export(path)
    with pytest.raises(ValueError, match=r"gone\.sections\.json"):
        read_export(tmp_path / "gone.sections.json")


def test_read_run_needs_a_path(cases: list[GoldCase]) -> None:
    with pytest.raises(ValueError, match="results or an export"):
        read_run(cases)


def test_a_timing_sample_is_priced_over_the_notes_it_drafted(
    cases: list[GoldCase], gold: list[LabelledPhrase], tmp_path: Path
) -> None:
    # Two notes of one case were drafted; every case is planned (case_ids is empty).
    results = results_of(
        [
            record(cases, "GC-01", 0, [("says she feels better", "D")], generation("0.10", 1000)),
            record(cases, "GC-01", 1, [("Resting", "D")], generation("0.20", 3000)),
        ],
        case_ids=(),
        latency_sample=2,
    )
    run = read_run(cases, results=save_results(results, tmp_path))
    assert run.planned_cases == frozenset({"GC-01"})  # the cases the sample recorded
    comparison = compare(gold, run, never_saw(gold))
    # GC-01 has 5 + 4 = 9 gold phrases; the sample drafted both notes.
    assert comparison.gold_phrases == 9
    # 0.30 over 9 phrases: 0.30 / 9 * 1000 = 33.33...
    assert comparison.claude_cost_per_1000_usd is not None
    assert float(comparison.claude_cost_per_1000_usd) == pytest.approx(33.3333333)
    # Median 2000 ms over 2 notes of 9 phrases: 2000 * 2 / 9 * 1000 = 444444.44...
    assert comparison.claude_ms_per_1000 == pytest.approx(444444.4444)


def test_a_replay_run_has_labels_but_no_cost_or_time(
    cases: list[GoldCase], gold: list[LabelledPhrase], tmp_path: Path
) -> None:
    results = results_of(
        [
            record(
                cases,
                "GC-01",
                0,
                [("says she feels better", "D")],
                generation("0", 0, provider="replay"),
            )
        ]
    )
    run = read_run(cases, results=save_results(results, tmp_path))
    comparison = compare(gold, run, never_saw(gold))
    assert comparison.labelled == 1
    assert comparison.claude is not None
    assert comparison.claude_cost_per_1000_usd is None
    assert comparison.claude_ms_per_1000 is None


def test_a_run_drafted_by_the_fake_provider_is_refused(
    cases: list[GoldCase], tmp_path: Path
) -> None:
    results = results_of(
        [
            record(
                cases,
                "GC-01",
                0,
                [("says she feels better", "D")],
                generation("0", 0, provider="fake"),
            )
        ]
    )
    path = save_results(results, tmp_path)
    with pytest.raises(ValueError, match="fake") as error:
        read_run(cases, results=path)
    assert str(path) in str(error.value)
    assert len(str(error.value).splitlines()) == 1


def test_a_mismatch_names_the_file_it_found_it_in(cases: list[GoldCase], tmp_path: Path) -> None:
    export = tmp_path / "old.sections.json"
    export.write_text(
        json.dumps([{"case_id": "GC-01", "quote": "not in the gold", "section": "D"}]),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="doesn't match the gold cases") as error:
        read_run(cases, export=export)
    assert str(error.value).startswith(str(export))
    results = save_results(results_of([], ("GC-01", "ZZ-99")), tmp_path)
    with pytest.raises(ValueError, match="doesn't match the gold cases") as error:
        read_run(cases, results=results)
    assert str(error.value).startswith(str(results))


def test_compare_checks_the_run_against_the_gold_once(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []
    original = claude_module._check_matches  # pyright: ignore[reportPrivateUsage]

    def counting(*args: object, **kwargs: object) -> None:
        calls.append(1)
        original(*args, **kwargs)  # pyright: ignore[reportArgumentType]

    monkeypatch.setattr(claude_module, "_check_matches", counting)
    gold = labelled_phrases(load_cases())
    compare(gold, run_of([]), never_saw(gold))
    assert len(calls) == 1
