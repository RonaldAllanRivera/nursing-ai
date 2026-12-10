"""The Markdown report, from hand-built results with fixed numbers (no experiment is run)."""

import os
from datetime import date
from decimal import Decimal
from pathlib import Path

from nursing_evals.cases import Section
from nursing_evals.sections.claude import ClaudeComparison
from nursing_evals.sections.dataset import Prediction
from nursing_evals.sections.evaluate import CurvePoint, ModelResult, SectionsResult, Timing
from nursing_evals.sections.metrics import Interval, Scores, scores
from nursing_evals.sections.models import MODEL_NAMES
from nursing_evals.sections.report import render
from nursing_evals.sections.split import Split

SNAPSHOT = Path(__file__).parent / "snapshots" / "report.md"
TODAY = date(2026, 12, 3)


def _scores(wrong: int) -> Scores:
    """Ten D, five A, four R phrases; the first `wrong` D phrases are called A."""
    data: Section = "D"
    action: Section = "A"
    response: Section = "R"
    truth: list[Section] = []
    counts: tuple[tuple[Section, int], ...] = ((data, 10), (action, 5), (response, 4))
    for section, count in counts:
        truth.extend(section for _ in range(count))
    predicted: list[Section] = list(truth)
    for i in range(wrong):
        predicted[i] = action
    return scores(truth, predicted)


def _models() -> list[ModelResult]:
    return [
        ModelResult(
            name=name,
            cross_validated=_scores(i),
            cross_validated_interval=Interval(low=0.71 - i / 100, high=0.88, resamples=1000),
            held_out=_scores(i + 1),
            held_out_interval=Interval(low=0.5, high=0.9, resamples=1000),
        )
        for i, name in enumerate(MODEL_NAMES)
    ]


def _comparison(**changes: object) -> ClaudeComparison:
    values: dict[str, object] = {
        "run_id": "run-1",
        "model": "claude-opus-5-5",
        "results_read": True,
        "gold_phrases": 40,
        "labelled": 30,
        "claude": _scores(1),
        "classifier": _scores(3),
        "claude_cost_per_1000_usd": Decimal("12.0689"),
        "claude_ms_per_1000": 206896.5,
    }
    values.update(changes)
    return ClaudeComparison.model_validate(values)


def _result(claude: list[ClaudeComparison], *, climbing: bool = False) -> SectionsResult:
    worst = [
        Prediction(
            case_id="GC-01",
            quote="Oral meds | given as ordered",
            truth="A",
            predicted="R",
            true_probability=0.12345,
        ),
        Prediction(
            case_id="US-01", quote="Resting", truth="D", predicted="A", true_probability=None
        ),
    ]
    return SectionsResult(
        seed=2026,
        cases=21,
        phrases=192,
        per_section={"D": 112, "A": 47, "R": 33},
        split=Split(
            development=tuple(f"GC-{n:02d}" for n in range(1, 18)),
            held_out=("GC-18", "GC-19", "GC-20", "US-01"),
        ),
        folds=5,
        models=_models(),
        learning_curve=[
            CurvePoint(fraction=0.25, train_cases=3.5, train_phrases=30.2, macro_f1=0.5),
            CurvePoint(fraction=0.75, train_cases=10.5, train_phrases=90.9, macro_f1=0.69),
            CurvePoint(fraction=1.0, train_cases=14.0, train_phrases=121.4, macro_f1=0.7),
        ],
        climbing=climbing,
        worst=worst,
        timing=Timing(train_seconds=0.05, predict_ms_per_1000=1.5, phrases_trained=150),
        claude=claude,
    )


def test_report_snapshot() -> None:
    report = render(_result([_comparison()]), TODAY)
    if os.environ.get("UPDATE_SNAPSHOT"):
        SNAPSHOT.write_text(report, encoding="utf-8")
    assert report == SNAPSHOT.read_text(encoding="utf-8"), (
        "The report changed. Regenerate the snapshot with "
        "`UPDATE_SNAPSHOT=1 uv run pytest evals/tests/sections/test_report.py`, "
        "then read the diff before committing it."
    )


def test_report_without_claude_says_not_measured_yet() -> None:
    report = render(_result([]), TODAY)
    assert "Not measured yet" in report
    assert "`evals/results/<run>.json`" in report
    assert "| phrases scored |" not in report


def test_report_puts_coverage_beside_claudes_accuracy() -> None:
    report = render(_result([_comparison()]), TODAY)
    row = next(line for line in report.splitlines() if line.startswith("| Claude"))
    assert "30 of 40 (75 %)" in row
    assert "0.95" in row  # Claude's accuracy: 18 of 19 right on this stand-in
    assert "claude-opus-5-5" in row
    assert "run-1" in row


def test_report_without_results_says_coverage_against_every_gold_case() -> None:
    with_file = render(_result([_comparison()]), TODAY)
    without = render(
        _result(
            [
                _comparison(
                    results_read=False, claude_cost_per_1000_usd=None, claude_ms_per_1000=None
                )
            ]
        ),
        TODAY,
    )
    assert "Coverage counted against every gold case (no results file)." in without
    assert "Coverage counted against every gold case" not in with_file
    assert "not measured" in without


def test_report_with_nothing_labelled_shows_dashes() -> None:
    report = render(_result([_comparison(labelled=0, claude=None, classifier=None)]), TODAY)
    row = next(line for line in report.splitlines() if line.startswith("| Claude"))
    assert "0 of 40 (0 %)" in row
    assert "—" in row
    assert "None" not in report


def test_report_says_still_climbing_from_the_result() -> None:
    assert "more labelled phrases would likely help" in render(_result([], climbing=True), TODAY)
    assert "more labelled phrases would likely help" not in render(_result([]), TODAY)


def test_report_says_the_last_steps_gain_and_that_the_interval_is_wider() -> None:
    held = render(_result([]), TODAY)
    # The fixture's curve ends 0.69 to 0.70; the main model's interval is 0.71-0.88 wide: 0.17.
    assert "The last step added 0.01 macro F1, under the 0.02" in held
    assert "interval is 0.17 wide, wider than that" in held
    assert "a hint, not a finding" in held
    assert "levelling off" not in held
    assert "would add little" not in held
    result = _result([], climbing=True)
    curve = [
        *result.learning_curve[:-1],
        result.learning_curve[-1].model_copy(update={"macro_f1": 0.75}),
    ]
    climbing = render(result.model_copy(update={"learning_curve": curve}), TODAY)
    assert "The last step added 0.06 macro F1, at least the 0.02" in climbing
    assert "more labelled phrases would likely help" in climbing
    assert "a hint, not a finding" not in climbing


def test_report_names_the_command_that_made_it() -> None:
    plain = render(_result([]), TODAY)
    assert "`python -m nursing_evals.sections --write docs/evals/sections.md`" in plain
    with_claude = render(_result([_comparison()]), TODAY)
    assert (
        "`python -m nursing_evals.sections --results evals/results/run-1.json "
        "--write docs/evals/sections.md`"
    ) in with_claude


def test_an_export_only_report_names_the_export_it_was_made_from() -> None:
    export_only = render(
        _result(
            [
                _comparison(
                    results_read=False, claude_cost_per_1000_usd=None, claude_ms_per_1000=None
                )
            ]
        ),
        TODAY,
    )
    assert (
        "`python -m nursing_evals.sections --export evals/results/run-1.sections.json "
        "--write docs/evals/sections.md`"
    ) in export_only
    assert "--results" not in export_only.splitlines()[2]


def test_a_gain_just_under_the_line_never_prints_as_the_line() -> None:
    # 0.69 to 0.7096: a gain of 0.0196 rounds to 0.02, the line itself, yet is under it.
    result = _result([])
    curve = [
        *result.learning_curve[:-1],
        result.learning_curve[-1].model_copy(update={"macro_f1": 0.7096}),
    ]
    held = render(result.model_copy(update={"learning_curve": curve}), TODAY)
    assert "The last step added 0.020 macro F1, under the 0.02" not in held
    assert "added 0.02 macro F1, under the 0.02" not in held
    assert "The last step added 0.0196 macro F1, under the 0.02" in held


def test_report_says_the_classifier_row_never_saw_the_case() -> None:
    report = render(_result([_comparison()]), TODAY)
    row = next(line for line in report.splitlines() if line.startswith("| Logistic regression"))
    assert row.startswith("| Logistic regression (never saw the case) |")
    assert "out of fold" not in report


def test_report_ends_with_one_newline() -> None:
    report = render(_result([]), TODAY)
    assert report.endswith("\n")
    assert not report.endswith("\n\n")


def _two_runs() -> list[ClaudeComparison]:
    return [
        _comparison(
            run_id="run-h",
            model="claude-haiku-5-5",
            claude=_scores(4),
            claude_cost_per_1000_usd=Decimal("0.1049"),
        ),
        _comparison(
            run_id="run-o",
            model="claude-opus-5-5",
            claude=_scores(0),
            claude_cost_per_1000_usd=Decimal("2.1500"),
        ),
    ]


def test_report_gives_one_claude_row_per_run_after_the_classifier_row() -> None:
    report = render(_result(_two_runs()), TODAY)
    rows = [line for line in report.splitlines() if line.startswith(("| Logistic", "| Claude"))]
    assert [row.split(" | ")[0] for row in rows] == [
        "| Logistic regression (never saw the case)",
        "| Claude (claude-haiku-5-5, run run-h)",
        "| Claude (claude-opus-5-5, run run-o)",
    ]
    assert "0.79" in rows[1]  # 15 of 19 right
    assert "1.00" in rows[2]
    assert "Claude (claude-haiku-5-5, run run-h)" in report


def test_report_gives_the_range_of_claudes_cost_over_several_runs() -> None:
    report = render(_result(_two_runs()), TODAY)
    assert (
        "(Claude's draft cost from $0.10 (claude-haiku-5-5) to $2.15 (claude-opus-5-5) per 1,000 "
        "phrases)"
    ) in report
    single = render(_result([_comparison()]), TODAY)
    assert "(Claude's draft cost $12.07 per 1,000 phrases)" in single


def test_report_gives_one_figure_not_a_range_when_only_one_of_several_runs_is_priced() -> None:
    one_priced = _two_runs()
    one_priced[1] = one_priced[1].model_copy(update={"claude_cost_per_1000_usd": None})
    report = render(_result(one_priced), TODAY)
    assert "(Claude's draft cost $0.10 per 1,000 phrases)" in report
    assert " to $0.10" not in report


def test_report_skips_the_cost_range_when_no_run_has_a_cost() -> None:
    unpriced = [c.model_copy(update={"claude_cost_per_1000_usd": None}) for c in _two_runs()]
    report = render(_result(unpriced), TODAY)
    assert "Claude's draft cost" not in report
    assert "- a call should cost $0;" in report


def test_the_generated_by_line_lists_every_results_path() -> None:
    report = render(_result(_two_runs()), TODAY)
    assert (
        "`python -m nursing_evals.sections --results evals/results/run-h.json "
        "--results evals/results/run-o.json --write docs/evals/sections.md`"
    ) in report


def test_the_coverage_note_says_nothing_about_other_phrases_when_all_were_labelled() -> None:
    everything = _comparison(labelled=40, gold_phrases=40)
    report = render(_result([everything]), TODAY)
    assert "The other" not in report
    assert "got no label from Claude" not in report
    assert "Claude's cost and time are the whole draft's" in report


def test_the_coverage_note_is_singular_for_one_phrase() -> None:
    report = render(_result([_comparison(labelled=39, gold_phrases=40)]), TODAY)
    assert "The other 1 phrase of the planned cases got no label from Claude." in report
    assert "It is counted in coverage, never dropped." in report
    assert "1 phrases" not in report


def test_the_coverage_note_names_the_run_when_there_are_several() -> None:
    runs = _two_runs()
    runs[0] = runs[0].model_copy(update={"labelled": 38})
    runs[1] = runs[1].model_copy(update={"labelled": 40})
    report = render(_result(runs), TODAY)
    assert "claude-haiku-5-5, run run-h: the other 2 phrases" in report
    assert "run-o: the other" not in report


def test_several_runs_say_which_phrases_the_classifier_row_is_scored_on() -> None:
    assert "The classifier row is scored on the phrases the first run labelled" in render(
        _result(_two_runs()), TODAY
    )
    assert "The classifier row is scored on" not in render(_result([_comparison()]), TODAY)
