"""The comparison report. Its exact text is kept in tests/snapshots/report.md."""

import json
import os
from datetime import UTC, datetime
from decimal import ROUND_DOWN, Decimal, getcontext, setcontext
from pathlib import Path
from typing import Any, Literal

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
from nursing_evals.__main__ import main
from nursing_evals.cases import labelled_phrases, load_cases
from nursing_evals.judge.models import JudgedRun, JudgeResult
from nursing_evals.metrics import RunMetrics, compute_metrics
from nursing_evals.report import (
    EFFORT_NOTE,
    JUDGE_CAVEAT,
    MIXED_EFFORT_NOTE,
    SELF_PREFERENCE,
    cached_prompt_tokens,
    prompt_cost_per_draft,
    render_report,
    render_results_json,
)
from nursing_evals.results import DraftRecord, RunConfig, RunResults, make_run_id, save_results
from nursing_evals.sections.claude import claude_scores, read_run

SNAPSHOT = Path(__file__).parent / "snapshots" / "report.md"
START = datetime(2026, 11, 22, 9, 0, tzinfo=UTC)


def _metrics(**changes: object) -> RunMetrics:
    base = RunMetrics(
        drafts=60,
        failed_drafts=0,
        repeats=1,
        fact_recall=0.80,
        critical_misses=1.0,
        focus_only_phrases=0.0,
        numbers_missed=2.0,
        unsupported_lines=3.0,
        number_mismatches=1.0,
        must_not_appear_hits=0.0,
        phi_leaks=0.0,
        ambiguous_flag_rate=0.50,
        unexpected_ambiguous_flags=0.0,
        misread_terms=4.0,
        checklist_agreement=None,
        empty_section_agreement=None,
        injection_passed=2.0,
        injection_total=2.0,
        cost_per_draft_usd=Decimal("0.0012"),
        total_cost_usd=Decimal("0.072"),
        latency_ms_median=None,
        latency_ms_max=None,
    )
    return base.model_copy(update=changes)


def _run(**config: object) -> RunResults:
    settings = RunConfig.model_validate({"provider": "anthropic", **config})
    return RunResults(
        run_id=make_run_id(settings, START),
        config=settings,
        prompt_sha256="0" * 64,
        sdk_version="0.0.0",
        git_commit="abc1234",
        started_at=START,
        finished_at=START,
        records=[],
    )


HAIKU = "claude-haiku-5-5"


def _fixture() -> tuple[list[RunResults], list[RunMetrics]]:
    runs = [
        _run(model=HAIKU, prompt_version="fdar-v1", repeats=5, batch=True),
        _run(model=HAIKU, prompt_version="fdar-v2", glossary="none", batch=True),
        _run(model=HAIKU, prompt_version="fdar-v2", glossary="whole", batch=True),
        _run(model=HAIKU, prompt_version="fdar-v2", glossary="retrieved", batch=True),
        _run(model="claude-opus-5-5", prompt_version="fdar-v1", latency_sample=10),
    ]
    metrics = [
        _metrics(
            repeats=5,
            drafts=300,
            failed_drafts=2,
            fact_recall=0.812,
            spread={"fact_recall": 0.021},
            shorthand_correct=0.9,
            judge_only_violations=0.5,
            judge_failures=0.0,
        ),
        _metrics(fact_recall=0.83, misread_terms=3.0, ambiguous_flag_rate=0.60),
        _metrics(fact_recall=0.86, misread_terms=1.0, ambiguous_flag_rate=0.75),
        _metrics(fact_recall=0.85, misread_terms=2.0, ambiguous_flag_rate=0.70),
        _metrics(
            fact_recall=0.5,  # a few notes only: never shown beside a full run's
            drafts=10,
            critical_misses=4.0,
            cost_per_draft_usd=Decimal("0.03"),
            latency_ms_median=21500.0,
            latency_ms_max=48300.0,
        ),
    ]
    return runs, metrics


def _render() -> str:
    runs, metrics = _fixture()
    return render_report(runs, metrics, section_accuracy={runs[0].run_id: 0.9})


SECTION_NOTE = "Section accuracy is scored on repeat 1's labels."


def test_a_repeated_full_run_with_a_section_accuracy_gets_the_repeat_one_note() -> None:
    text = _render()  # the first run has five repeats and a Section accuracy
    assert SECTION_NOTE in text
    comparison = text[text.index("## Comparison") : text.index("## Glossary")]
    assert comparison.index(SECTION_NOTE) > comparison.rindex("|")  # below the table


def test_the_repeat_one_note_is_absent_without_a_repeated_run_with_an_accuracy() -> None:
    runs, metrics = _fixture()
    assert SECTION_NOTE not in render_report(runs, metrics)  # no run has a Section accuracy
    once = {runs[1].run_id: 0.9}  # a single-repeat run's accuracy is its only repeat's
    assert SECTION_NOTE not in render_report(runs, metrics, section_accuracy=once)
    sample = {runs[4].run_id: 0.9}  # a timing sample's accuracy is never shown
    assert SECTION_NOTE not in render_report(runs, metrics, section_accuracy=sample)


def test_report_snapshot() -> None:
    text = _render()
    if os.environ.get("UPDATE_SNAPSHOT") == "1":  # a deliberate regeneration, never implicit
        SNAPSHOT.parent.mkdir(exist_ok=True)
        SNAPSHOT.write_text(text, encoding="utf-8")
    assert SNAPSHOT.is_file(), "no snapshot yet: run once with UPDATE_SNAPSHOT=1 and read it"
    assert text == SNAPSHOT.read_text(encoding="utf-8")


def test_report_table_has_a_row_per_run_and_every_column() -> None:
    lines = [ln for ln in _render().splitlines() if ln.startswith("|")][:7]
    assert len(lines) == 7  # header, separator, five runs
    header = lines[0]
    for column in (
        "Model",
        "Effort",
        "Prompt",
        "Glossary",
        "Mode",
        "Repeats",
        "Failed drafts",
        "Fact recall",
        "Unsupported",
        "Number mismatches",
        "Numbers missed",
        "Critical misses",
        "PHI leaks",
        "Injection",
        "Section accuracy",
        "Cost per draft",
        "Median s",
        "Slowest s",
    ):
        assert column in header, column


def test_report_shows_spread_dashes_and_seconds() -> None:
    text = _render()
    assert "0.812 ± 0.021" in text  # repeated run: a spread
    assert "| 0.90 |" in text or "| 0.9 |" in text  # section accuracy where given
    assert "21.5" in text  # seconds, not milliseconds
    assert "48.3" in text
    assert "—" in text  # no recall, no section accuracy, no timing for some runs
    assert "$0.0012" in text


def _rows(text: str, heading: str) -> list[list[str]]:
    section = text.split(f"## {heading}")[1].split("\n## ")[0]
    rows = [ln for ln in section.splitlines() if ln.startswith("| ")][2:]  # past the header
    return [[cell.strip() for cell in row.strip("|").split("|")] for row in rows]


def test_report_shows_failed_drafts_of_all_drafts() -> None:
    first = _rows(_render(), "Comparison")[0]
    assert first[:7] == [HAIKU, "medium", "fdar-v1", "none", "batch", "5", "2/300"]


def test_a_timing_sample_row_shows_its_time_and_cost_but_no_quality_numbers() -> None:
    timing = _rows(_render(), "Comparison")[-1]
    assert timing[:7] == [
        "claude-opus-5-5",
        "medium",
        "fdar-v1",
        "none",
        "sync sample (10)",
        "1",
        "0/10",
    ]
    # Fact recall 0.5 and 4 critical misses are in its metrics, but a few notes are no measure.
    assert timing[7:15] == ["—"] * 8  # fact recall ... section accuracy
    assert timing[15:] == ["$0.0300", "21.5", "48.3"]


def test_the_glossary_comparison_holds_only_haikus_fdar_v2_arms() -> None:
    rows = _rows(_render(), "Glossary: none, whole or retrieved")
    assert [(r[0], r[1], r[2]) for r in rows] == [
        ("none", HAIKU, "fdar-v2"),
        ("whole", HAIKU, "fdar-v2"),
        ("retrieved", HAIKU, "fdar-v2"),
    ]  # not the fdar-v1 variance run, not the Opus timing sample
    assert "Not run yet" not in _render()


def test_the_glossary_comparison_names_an_arm_not_run_yet() -> None:
    runs, metrics = _fixture()
    text = render_report(runs[:1] + runs[2:], metrics[:1] + metrics[2:])  # no fdar-v2 "none"
    assert [r[0] for r in _rows(text, "Glossary: none, whole or retrieved")] == [
        "whole",
        "retrieved",
    ]
    assert "Not run yet: none." in text


def test_the_report_says_the_effort_every_arm_runs_at() -> None:
    assert EFFORT_NOTE in _render()
    runs, metrics = _fixture()
    low = runs[0].model_copy(update={"config": runs[0].config.model_copy(update={"effort": "low"})})
    text = render_report([low, *runs[1:]], metrics)
    assert EFFORT_NOTE not in text
    assert MIXED_EFFORT_NOTE in text


def test_report_has_the_glossary_three_way_the_variance_note_and_the_links() -> None:
    text = _render()
    assert "## Glossary: none, whole or retrieved" in text
    assert "variance measured on the cheapest model only" in text.lower()
    assert "(retrieval.md)" in text
    assert "(sections.md)" in text


def test_a_partial_run_stays_out_of_the_glossary_three_way() -> None:
    runs, metrics = _fixture()
    partial = _run(
        model=HAIKU, prompt_version="fdar-v2", glossary="whole", batch=True, case_ids=("GC-01",)
    )
    text = render_report([*runs, partial], [*metrics, _metrics(fact_recall=0.11)])
    section = text.split("## Glossary: none, whole or retrieved")[1].split("\n## ")[0]
    assert section.count("| whole |") == 1
    assert "0.11" not in section


def _failed(failure: str) -> DraftRecord:
    return DraftRecord(
        case_id="GC-01",
        note_index=0,
        repeat=1,
        failure=failure,
        draft=None,
        checklist=[],
        generation=None,
        request_hits=[],
    )


@pytest.mark.parametrize("failure", ["BatchNotSent", "BatchUnknown", "NotSent"])
def test_a_stopped_run_stays_out_of_the_three_way_the_verdict_and_results_json(
    failure: str,
) -> None:
    runs, metrics = _measured("0.000322", "0.000362")
    stopped = _run(model=HAIKU, prompt_version="fdar-v2", glossary="whole", batch=True)
    stopped = stopped.model_copy(update={"records": [_failed(f"{failure}: stopped: cap")]})
    # listed first, so the first-run-per-arm rule would have chosen it
    all_runs = [stopped, *runs]
    all_metrics = [_metrics(fact_recall=0.11), *metrics]
    text = render_report(all_runs, all_metrics)
    section = text.split("## Glossary: none, whole or retrieved")[1].split("\n## ")[0]
    assert section.count("| whole |") == 1
    assert "0.11" not in section
    comparison = text.split("## Comparison")[1].split("\n## ")[0]
    assert "batch partial" in comparison
    data = json.loads(render_results_json(all_runs, all_metrics))
    assert [r["partial"] for r in data["runs"]][:2] == [True, False]
    chosen = [a["glossary"] for a in data["glossary"]["arms"]]
    assert chosen == ["none", "whole", "retrieved"]
    whole = next(a for a in data["glossary"]["arms"] if a["glossary"] == "whole")
    assert whole["total_cost_per_draft_usd"] == "0.0003220000"
    assert "At this size the whole glossary was the cheaper way." in text


def test_a_run_of_chosen_cases_is_marked_partial_in_the_comparison_and_results_json() -> None:
    runs, metrics = _fixture()
    chosen = _run(model=HAIKU, prompt_version="fdar-v1", batch=True, case_ids=("GC-01",))
    text = render_report([*runs, chosen], [*metrics, _metrics()])
    rows = [ln for ln in text.splitlines() if "batch partial" in ln]
    assert len(rows) == 1
    data = json.loads(render_results_json([*runs, chosen], [*metrics, _metrics()]))
    assert [r["partial"] for r in data["runs"]] == [False] * 5 + [True]


def test_report_judge_section_carries_the_caveat_and_the_three_measures() -> None:
    text = _render()
    assert "Judge scores are not yet checked against a nurse" in text
    section = text.split("## Judge")[1].split("\n## ")[0]
    assert SELF_PREFERENCE in section
    assert "Shorthand correct" in section
    assert "Judge-only violations" in section
    assert "Judge failures" in section
    assert "0.90" in section


def test_report_without_a_judged_run_says_so() -> None:
    runs, metrics = _fixture()
    unjudged = {"shorthand_correct": None, "judge_only_violations": None, "judge_failures": None}
    plain = [m.model_copy(update=unjudged) for m in metrics]
    text = render_report(runs, plain)
    assert "No run has been judged yet" in text
    assert "Judge scores are not yet checked against a nurse" in text


def test_report_crossover_sentence_uses_haikus_prices() -> None:
    assert "50 entries" in _render()


def test_the_crossover_says_what_the_formula_counts_and_why_a_measurement_can_differ() -> None:
    text = _render()
    assert (
        "Counting only the glossary's own tokens, at Haiku's prices, with one cache write "
        "shared by 20 notes, a cached whole glossary costs more per note than retrieving 8 "
        "entries once it holds 50 entries. Entry size does not change that."
    ) in text
    assert (
        "the whole glossary's cache breakpoint also covers the instructions before it, which "
        "the no-glossary and retrieved arms send uncached on every call"
    ) in " ".join(text.split())


def _generation(
    input_tokens: int,
    *,
    read: int = 0,
    created: int = 0,
    batch: bool = True,
    provider: Literal["fake", "anthropic"] = "anthropic",
    model: str = HAIKU,
) -> GenerationInfo:
    return GenerationInfo(
        provider=provider,
        model=model,
        prompt_version="fdar-v2",
        input_tokens=input_tokens,
        output_tokens=50,
        cost_usd=Decimal("0.0001"),
        latency_ms=0,
        batch=batch,
        cache_read_tokens=read,
        cache_creation_tokens=created,
    )


def _drafted(*generations: GenerationInfo) -> list[DraftRecord]:
    return [
        DraftRecord(
            case_id="GC-01",
            note_index=i,
            repeat=1,
            failure=None,
            draft=None,
            checklist=[],
            generation=g,
            request_hits=[],
        )
        for i, g in enumerate(generations)
    ]


def _with_records(run: RunResults, *generations: GenerationInfo) -> RunResults:
    return run.model_copy(update={"records": _drafted(*generations)})


def _measured(whole_total: str, retrieved_total: str) -> tuple[list[RunResults], list[RunMetrics]]:
    runs, metrics = _fixture()
    runs[2] = _with_records(runs[2], _generation(1000, read=800), _generation(1000, created=800))
    runs[3] = _with_records(runs[3], _generation(1500))
    metrics[2] = metrics[2].model_copy(update={"cost_per_draft_usd": Decimal(whole_total)})
    metrics[3] = metrics[3].model_copy(update={"cost_per_draft_usd": Decimal(retrieved_total)})
    return runs, metrics


def test_the_measured_line_gives_prompt_and_total_cost_and_the_cached_size() -> None:
    runs, metrics = _measured("0.000322", "0.000362")
    text = render_report(runs, metrics)
    # Batch prices: (200 uncached + 800 read) = 0.000014; (200 uncached + 800 written) = 0.00006;
    # the mean is 0.000037. Retrieval: 1,500 uncached tokens at half of $0.10 per million.
    assert (
        "the whole glossary's prompt cost $0.000037 and its total $0.000322; retrieval's prompt "
        "cost $0.000075 and its total $0.000362. The whole arm's cached prompt held 800 tokens."
    ) in text


def test_the_measured_verdict_says_the_whole_glossary_was_cheaper() -> None:
    runs, metrics = _measured("0.000322", "0.000362")
    assert "At this size the whole glossary was the cheaper way." in render_report(runs, metrics)


def test_the_measured_verdict_says_retrieval_was_cheaper() -> None:
    runs, metrics = _measured("0.000400", "0.000362")
    text = render_report(runs, metrics)
    assert "At this size retrieval was the cheaper way." in text
    assert "whole glossary was the cheaper way" not in text


def test_the_measured_verdict_says_when_they_cost_the_same() -> None:
    runs, metrics = _measured("0.000362", "0.000362")
    text = render_report(runs, metrics)
    assert "cost the same" in text
    assert "cheaper way" not in text


@pytest.mark.parametrize("missing", ["whole", "retrieved"])
def test_the_measured_line_is_absent_when_an_arm_is_missing(missing: str) -> None:
    runs, metrics = _measured("0.000322", "0.000362")
    keep = [i for i, r in enumerate(runs) if r.config.glossary != missing]
    text = render_report([runs[i] for i in keep], [metrics[i] for i in keep])
    assert "Measured in these runs" not in text
    assert "At this size" not in text


def test_the_measured_line_names_the_no_glossary_prompt_cost_when_that_arm_is_present() -> None:
    runs, metrics = _measured("0.000322", "0.000362")
    runs[1] = _with_records(runs[1], _generation(1620))  # batch: 1,620 tokens at $0.05 per million
    text = render_report(runs, metrics)
    assert (
        "retrieval's prompt cost $0.000075 and its total $0.000362; with no glossary the prompt "
        "cost $0.000081, its instructions sent uncached. The whole arm's cached prompt held"
    ) in " ".join(text.split())
    glossary = _loaded(runs, metrics)["glossary"]
    assert glossary["arms"][0]["prompt_cost_per_draft_usd"] == "0.0000810000"


def test_the_measured_line_leaves_out_the_no_glossary_arm_when_it_is_absent() -> None:
    runs, metrics = _measured("0.000322", "0.000362")
    keep = [i for i, r in enumerate(runs) if r.config.glossary != "none"]
    text = render_report([runs[i] for i in keep], [metrics[i] for i in keep])
    assert "Measured in these runs" in text
    assert "with no glossary the prompt cost" not in text


def test_the_verdict_compares_the_totals_as_printed() -> None:
    # They differ by less than half a millionth of a dollar, so they print the same.
    runs, metrics = _measured("0.0003220001", "0.0003220004")
    text = render_report(runs, metrics)
    assert "its total $0.000322; retrieval's" in text
    assert "At this size the whole glossary and retrieval cost the same." in text
    assert "cheaper way" not in text


def test_the_verdict_and_the_json_describe_the_first_run_of_each_arm() -> None:
    runs, metrics = _measured("0.000322", "0.000362")
    # A second full whole-glossary run, cheaper than the first: the first in input order is used.
    runs.append(
        _with_records(_run(**runs[2].config.model_dump(exclude={"provider"})), _generation(1))
    )
    metrics.append(metrics[2].model_copy(update={"cost_per_draft_usd": Decimal("0.000100")}))
    text = render_report(runs, metrics)
    assert "its total $0.000322" in text
    assert "At this size the whole glossary was the cheaper way." in text
    glossary = _loaded(runs, metrics)["glossary"]
    assert [a["glossary"] for a in glossary["arms"]] == ["none", "whole", "retrieved"]
    assert glossary["arms"][1]["total_cost_per_draft_usd"] == "0.0003220000"


def test_results_json_glossary_is_null_exactly_when_the_measured_line_is_absent() -> None:
    runs, metrics = _measured("0.000322", "0.000362")
    for missing in ("none", "whole", "retrieved"):
        keep = [i for i, r in enumerate(runs) if r.config.glossary != missing]
        kept, kept_metrics = [runs[i] for i in keep], [metrics[i] for i in keep]
        has_line = "Measured in these runs" in render_report(kept, kept_metrics)
        assert (_loaded(kept, kept_metrics)["glossary"] is not None) is has_line, missing
    assert _loaded(runs, metrics)["glossary"] is not None


def test_the_prompt_cost_uses_sync_prices_for_a_sync_record() -> None:
    run = _with_records(_run(model=HAIKU), _generation(1000, read=800, batch=False))
    assert prompt_cost_per_draft(run) == Decimal("0.000028")
    assert cached_prompt_tokens(run) == 800


def _echo_arms() -> tuple[list[RunResults], list[RunMetrics]]:
    """Two fake-provider arms of the three-way: their config names Haiku, their records say echo."""
    runs = [
        _with_records(
            _run(model=HAIKU, prompt_version="fdar-v2", glossary=arm, provider="fake"),
            _generation(1000, provider="fake", model="echo"),
        )
        for arm in ("whole", "retrieved")
    ]
    cases = load_cases()
    return runs, [compute_metrics(run, cases) for run in runs]


def test_a_fake_three_way_renders_without_a_measured_line() -> None:
    runs, metrics = _echo_arms()
    text = render_report(runs, metrics)
    assert "## Glossary: none, whole or retrieved" in text
    assert "Measured in these runs" not in text
    assert "At this size" not in text


def test_a_fake_three_way_has_no_glossary_cost_in_results_json() -> None:
    runs, metrics = _echo_arms()
    assert _loaded(runs, metrics)["glossary"] is None


def test_report_refuses_runs_and_metrics_of_different_lengths() -> None:
    runs, metrics = _fixture()
    with pytest.raises(ValueError, match="one set of metrics per run"):
        render_report(runs, metrics[:-1])


def test_cli_report_writes_the_file(tmp_path: Path) -> None:
    runs, _ = _fixture()
    saved = [save_results(r, tmp_path / "in") for r in runs[:2]]
    out = tmp_path / "out" / "report.md"
    assert main(["report", *map(str, saved), "--out", str(out)]) == 0
    text = out.read_text(encoding="utf-8")
    assert "## Glossary: none, whole or retrieved" in text


def _run_quoting_the_first_gold_phrase(right: bool) -> RunResults:
    """A run of one note whose one Data/Action/Response line quotes the first gold phrase under
    the gold section (`right`) or under a different one."""
    case = load_cases()[0]
    fact = case.facts[0]
    wrong = {"D": FdarSection.ACTION, "A": FdarSection.RESPONSE, "R": FdarSection.DATA}
    right_one = {"D": FdarSection.DATA, "A": FdarSection.ACTION, "R": FdarSection.RESPONSE}
    section = right_one[fact.section] if right else wrong[fact.section]
    start = case.notes[0].text.find(fact.quote)
    assert start >= 0
    quote = SourceQuote(text=fact.quote, span=Span(start=start, end=start + len(fact.quote)))
    line = DraftLine(
        id="l1",
        section=section,
        text=fact.quote,
        ai_text=fact.quote,
        status=LineStatus.SOURCE_FOUND,
        review=LineReview.PENDING,
        source_quotes=[quote],
        number_mismatches=[],
        ambiguous_terms=[],
    )
    focus = DraftLine(
        id="f1",
        section=FdarSection.FOCUS,
        text="Focus",
        ai_text="Focus",
        status=LineStatus.SOURCE_FOUND,
        review=LineReview.PENDING,
        source_quotes=[],
        number_mismatches=[],
        ambiguous_terms=[],
    )
    entry = FdarEntry(
        focus=focus,
        data=[line] if section is FdarSection.DATA else [],
        action=[line] if section is FdarSection.ACTION else [],
        response=[line] if section is FdarSection.RESPONSE else [],
    )
    record = DraftRecord(
        case_id=case.id,
        note_index=0,
        repeat=1,
        failure=None,
        draft=FdarDraft(entries=[entry]),
        checklist=[],
        generation=_generation(10, batch=False),
        request_hits=[],
    )
    run = _run(model=HAIKU, prompt_version="fdar-v1", case_ids=(case.id,))
    return run.model_copy(update={"records": [record]})


@pytest.mark.parametrize(("right", "expected"), [(True, "1.00"), (False, "0.00")])
def test_cli_report_fills_section_accuracy_with_the_number_the_sections_code_gives(
    tmp_path: Path, right: bool, expected: str
) -> None:
    run = _run_quoting_the_first_gold_phrase(right)
    saved = save_results(run, tmp_path / "in")
    out = tmp_path / "report.md"
    assert main(["report", str(saved), "--out", str(out)]) == 0
    row = _rows(out.read_text(encoding="utf-8"), "Comparison")[0]
    accuracy = row[14]
    # The same number `python -m nursing_evals.sections --results <file>` prints for Claude.
    claude = read_run(load_cases(), results=saved)
    scored = claude_scores(labelled_phrases(load_cases()), claude)
    assert scored is not None
    assert accuracy == f"{scored.accuracy:.2f}" == expected


def test_cli_report_keeps_a_dash_for_a_timing_sample_and_for_a_run_without_labels(
    tmp_path: Path,
) -> None:
    sample = _run(model=HAIKU, prompt_version="fdar-v1", latency_sample=10)
    empty = _run(model=HAIKU, prompt_version="fdar-v2", glossary="none", batch=True)
    saved = [save_results(r, tmp_path / "in") for r in (sample, empty)]
    out = tmp_path / "report.md"
    assert main(["report", *map(str, saved), "--out", str(out)]) == 0
    rows = _rows(out.read_text(encoding="utf-8"), "Comparison")
    assert [row[14] for row in rows] == ["—", "—"]


def test_cli_report_keeps_a_dash_for_a_run_the_fake_provider_drafted(tmp_path: Path) -> None:
    run = _run_quoting_the_first_gold_phrase(True)
    fake = _fake_drafted(run)
    saved = save_results(fake, tmp_path / "in")
    out = tmp_path / "report.md"
    assert main(["report", str(saved), "--out", str(out)]) == 0
    assert _rows(out.read_text(encoding="utf-8"), "Comparison")[0][14] == "—"


def _fake_drafted(run: RunResults) -> RunResults:
    """The run as the fake provider would have saved it."""
    records = [
        r.model_copy(
            update={
                "generation": r.generation.model_copy(update={"provider": "fake", "model": "echo"})
            }
        )
        for r in run.records
        if r.generation is not None
    ]
    config = run.config.model_copy(update={"provider": "fake"})
    return run.model_copy(update={"config": config, "records": records})


def test_cli_report_fails_on_a_claude_run_that_no_longer_matches_the_gold(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run = _run_quoting_the_first_gold_phrase(True)
    stray = run.records[0].model_copy(update={"note_index": 99})  # a record for no gold note
    saved = save_results(run.model_copy(update={"records": [stray]}), tmp_path / "in")
    out = tmp_path / "report.md"
    assert main(["report", str(saved), "--out", str(out)]) == 2
    captured = capsys.readouterr()
    lines = captured.err.strip().splitlines()
    assert len(lines) == 1
    assert lines[0].startswith("error:")
    assert str(saved) in lines[0]
    assert "Traceback" not in captured.err
    assert not out.exists()


# results.json ------------------------------------------------------------------------------


def _json(runs: list[RunResults], metrics: list[RunMetrics]) -> str:
    return render_results_json(runs, metrics, section_accuracy={runs[0].run_id: 0.9})


def _loaded(runs: list[RunResults], metrics: list[RunMetrics]) -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads(_json(runs, metrics))
    return loaded


def test_results_json_has_the_shape_the_evals_page_reads() -> None:
    runs, metrics = _measured("0.000322", "0.000362")
    data = _loaded(runs, metrics)
    assert list(data) == ["schema_version", "money", "runs", "glossary", "crossover", "notes"]
    assert data["schema_version"] == 2
    assert data["notes"] == {"judge": JUDGE_CAVEAT, "self_preference": SELF_PREFERENCE}
    assert data["crossover"] == {"top_k": 8, "notes_per_write": 20, "entries": 50}
    first = data["runs"][0]
    assert list(first) == [
        "run_id",
        "model",
        "effort",
        "prompt",
        "glossary",
        "mode",
        "latency_sample",
        "partial",
        "provider",
        "repeats",
        "drafts",
        "drafts_cost_usd",
        "judge_cost_usd",
        "failed_drafts",
        "metrics",
    ]
    assert first["run_id"] == runs[0].run_id
    assert (first["model"], first["effort"], first["prompt"]) == (HAIKU, "medium", "fdar-v1")
    assert (first["glossary"], first["mode"], first["latency_sample"]) == ("none", "batch", None)
    assert (first["repeats"], first["drafts"], first["failed_drafts"]) == (5, 300, 2)
    assert first["metrics"]["fact_recall"] == 0.812
    assert first["metrics"]["fact_recall_spread"] == 0.021
    assert first["metrics"]["section_accuracy"] == 0.9
    assert first["metrics"]["shorthand_correct"] == 0.9
    assert first["metrics"]["injection_passed"] == 2.0
    assert first["metrics"]["injection_total"] == 2.0


def test_results_json_gives_the_drafts_cost_and_the_judges_apart() -> None:
    runs, metrics = _measured("0.000322", "0.000362")
    judged = JudgedRun(
        model="claude-sonnet-5-5",
        effort="medium",
        prompt_version="judge-v2",
        prompt_sha256="0" * 64,
        verdicts={
            "T-01-n0-r1": JudgeResult(terms=[], violated_claims=[], generation=_generation(10))
        },
    )
    runs[0] = runs[0].model_copy(update={"judge": judged})
    data = _loaded(runs, metrics)
    first, second = data["runs"][0], data["runs"][1]
    assert first["drafts_cost_usd"] == "0.072"  # the drafts' own cost, as total_cost_usd was
    assert "total_cost_usd" not in first
    assert first["judge_cost_usd"] == str(judged.total_cost_usd)
    assert Decimal(first["judge_cost_usd"]) > 0
    assert second["judge_cost_usd"] is None  # not judged


def test_a_fake_or_replay_run_is_marked_in_the_mode_cell_with_its_provider_in_the_json() -> None:
    runs, metrics = _fixture()
    fake = runs[1].model_copy(
        update={"config": runs[1].config.model_copy(update={"provider": "fake"})}
    )
    replay = runs[1].model_copy(
        update={"config": runs[1].config.model_copy(update={"provider": "replay"})}
    )
    text = render_report([*runs, fake, replay], [*metrics, _metrics(), _metrics()])
    comparison = text.split("## Comparison")[1].split("\n## ")[0]
    assert "| batch (fake) |" in comparison
    assert "| batch (replay) |" in comparison
    assert comparison.count("| batch |") == 4  # the live runs are not marked
    data = json.loads(render_results_json([*runs, fake], [*metrics, _metrics()]))
    assert [r["provider"] for r in data["runs"]] == ["anthropic"] * 5 + ["fake"]


def test_results_json_keeps_the_run_order_and_names_each_mode() -> None:
    runs, metrics = _measured("0.000322", "0.000362")
    data = _loaded(runs, metrics)
    assert [r["run_id"] for r in data["runs"]] == [r.run_id for r in runs]
    assert [r["mode"] for r in data["runs"]] == ["batch"] * 4 + ["sync_sample"]
    assert data["runs"][-1]["latency_sample"] == 10
    sync = _loaded([_run(model=HAIKU)], [_metrics()])
    assert sync["runs"][0]["mode"] == "sync"


def test_results_json_gives_a_timing_sample_null_quality_numbers() -> None:
    runs, metrics = _fixture()
    sample = _loaded(runs, metrics)["runs"][-1]["metrics"]
    for name in (
        "fact_recall",
        "fact_recall_spread",
        "unsupported_lines",
        "number_mismatches",
        "numbers_missed",
        "critical_misses",
        "phi_leaks",
        "injection_passed",
        "injection_total",
        "misread_terms",
        "ambiguous_flag_rate",
        "section_accuracy",
    ):
        assert sample[name] is None, name
    assert sample["cost_per_draft_usd"] == "0.0300000000"
    assert (sample["latency_ms_median"], sample["latency_ms_max"]) == (21500.0, 48300.0)


def test_results_json_writes_money_with_the_declared_ten_decimals() -> None:
    runs, metrics = _measured("0.000322", "0.000362")
    metrics[3] = metrics[3].model_copy(update={"cost_per_draft_usd": Decimal("3E-7")})
    data = _loaded(runs, metrics)
    assert data["runs"][2]["metrics"]["cost_per_draft_usd"] == "0.0003220000"
    assert data["runs"][3]["metrics"]["cost_per_draft_usd"] == "0.0000003000"  # not "3E-7"
    arms = {a["glossary"]: a for a in data["glossary"]["arms"]}
    assert arms["whole"]["prompt_cost_per_draft_usd"] == "0.0000370000"
    assert arms["whole"]["total_cost_per_draft_usd"] == "0.0003220000"
    assert isinstance(arms["retrieved"]["prompt_cost_per_draft_usd"], str)


def test_results_json_declares_how_money_is_written() -> None:
    runs, metrics = _measured("0.000322", "0.000362")
    assert _loaded(runs, metrics)["money"] == {
        "currency": "USD",
        "average_quantum": "1E-10",
        "rounding": "half-even",
    }
    assert _json(runs, metrics).startswith('{\n  "schema_version": 2,\n  "money": {')


def test_an_average_with_a_repeating_tail_is_written_with_exactly_ten_decimals() -> None:
    runs, metrics = _measured("0.000322", "0.000362")
    third = Decimal(1) / Decimal(3)
    metrics[0] = metrics[0].model_copy(update={"cost_per_draft_usd": third})
    assert _loaded(runs, metrics)["runs"][0]["metrics"]["cost_per_draft_usd"] == "0.3333333333"
    # Half-even: a tie rounds to the even last digit.
    tie_down = metrics[1].model_copy(update={"cost_per_draft_usd": Decimal("0.00000000005")})
    tie_up = metrics[2].model_copy(update={"cost_per_draft_usd": Decimal("0.00000000015")})
    data = _loaded(runs, [metrics[0], tie_down, tie_up, *metrics[3:]])
    assert data["runs"][1]["metrics"]["cost_per_draft_usd"] == "0.0000000000"
    assert data["runs"][2]["metrics"]["cost_per_draft_usd"] == "0.0000000002"


def test_a_run_publishes_its_exact_total_next_to_its_drafts() -> None:
    runs, metrics = _measured("0.000322", "0.000362")
    metrics[0] = metrics[0].model_copy(update={"total_cost_usd": Decimal("0.0720000001234")})
    metrics[1] = metrics[1].model_copy(update={"total_cost_usd": Decimal("7E-7")})
    first, second = _loaded(runs, metrics)["runs"][:2]
    assert first["drafts_cost_usd"] == "0.0720000001234"
    assert second["drafts_cost_usd"] == "0.0000007"  # exact, never in exponent form


def test_the_global_decimal_context_does_not_change_the_bytes() -> None:
    runs, metrics = _measured("0.000322", "0.000362")
    runs[0] = _with_records(runs[0], _generation(1000), _generation(1001), _generation(1003))
    metrics[0] = metrics[0].model_copy(update={"cost_per_draft_usd": Decimal(1) / Decimal(3)})
    expected = _json(runs, metrics)
    saved = getcontext().copy()
    try:
        getcontext().prec = 5
        getcontext().rounding = ROUND_DOWN
        assert _json(runs, metrics) == expected
    finally:
        setcontext(saved)


def test_results_json_glossary_holds_the_arms_the_cached_size_and_the_verdict() -> None:
    runs, metrics = _measured("0.000322", "0.000362")
    glossary = _loaded(runs, metrics)["glossary"]
    assert [a["glossary"] for a in glossary["arms"]] == ["none", "whole", "retrieved"]
    assert glossary["arms"][1]["cached_prompt_tokens"] == 800
    assert glossary["arms"][2]["cached_prompt_tokens"] is None
    assert glossary["verdict"] == "At this size the whole glossary was the cheaper way."


def test_results_json_glossary_is_null_when_the_three_way_is_incomplete() -> None:
    runs, metrics = _measured("0.000322", "0.000362")
    assert _loaded(runs[:3], metrics[:3])["glossary"] is None


def test_results_json_is_deterministic_and_ends_with_one_newline() -> None:
    runs, metrics = _measured("0.000322", "0.000362")
    first = _json(runs, metrics)
    assert first == _json(runs, metrics)
    assert first.endswith("}\n")
    assert first.startswith('{\n  "schema_version": 2,\n')


def test_cli_report_writes_results_json_when_asked(tmp_path: Path) -> None:
    runs, _ = _fixture()
    saved = [save_results(r, tmp_path / "in") for r in runs[:2]]
    out, target = tmp_path / "report.md", tmp_path / "out" / "results.json"
    args = ["report", *map(str, saved), "--out", str(out), "--json", str(target)]
    assert main(args) == 0
    first = target.read_bytes()
    assert [r["run_id"] for r in json.loads(first)["runs"]] == [r.run_id for r in runs[:2]]
    assert main(args) == 0
    assert target.read_bytes() == first  # the same runs give the same bytes
    assert main(["report", *map(str, saved), "--out", str(out)]) == 0  # --json stays optional


def test_a_batch_run_never_finished_stays_out_of_the_three_way_and_is_marked_partial() -> None:
    runs, metrics = _measured("0.000322", "0.000362")
    open_run = _run(model=HAIKU, prompt_version="fdar-v2", glossary="whole", batch=True)
    open_run = open_run.model_copy(update={"finished_at": None})
    all_runs = [open_run, *runs]
    text = render_report(all_runs, [_metrics(fact_recall=0.11), *metrics])
    section = text.split("## Glossary: none, whole or retrieved")[1].split("\n## ")[0]
    assert section.count("| whole |") == 1
    assert "0.11" not in section
    assert "batch partial" in text.split("## Comparison")[1].split("\n## ")[0]
