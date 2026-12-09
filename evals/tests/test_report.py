"""The comparison report. Its exact text is kept in tests/snapshots/report.md."""

import os
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from nursing_evals.__main__ import main
from nursing_evals.metrics import RunMetrics
from nursing_evals.report import (
    EFFORT_NOTE,
    MIXED_EFFORT_NOTE,
    SELF_PREFERENCE,
    render_report,
)
from nursing_evals.results import RunConfig, RunResults, make_run_id, save_results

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
