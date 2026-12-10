"""The Markdown report of the section-label experiment: what it measured and what to conclude."""

from collections.abc import Sequence
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from nursing_evals.sections.claude import EXPORT_SUFFIX, ClaudeComparison
from nursing_evals.sections.dataset import SECTIONS, Prediction
from nursing_evals.sections.evaluate import (
    STILL_CLIMBING,
    CurvePoint,
    ModelResult,
    SectionsResult,
)
from nursing_evals.sections.metrics import Interval, Scores
from nursing_evals.sections.models import MAIN_MODEL

_DASH = "—"
_MODEL_HEADER = (
    "| model | accuracy | macro F1 | 95 % interval | D F1 | A F1 | R F1 |\n"
    "|---|---|---|---|---|---|---|"
)


def _table(header: str, rows: Sequence[Sequence[str]]) -> str:
    return "\n".join([header, *("| " + " | ".join(row) + " |" for row in rows)])


def _two(value: float) -> str:
    return f"{value:.2f}"


def _interval(interval: Interval) -> str:
    return f"{_two(interval.low)}–{_two(interval.high)}"  # noqa: RUF001 (an en dash)


def _cell(text: str) -> str:
    """Text safe inside a Markdown table cell."""
    return " ".join(text.split()).replace("|", "\\|")


def _model_row(name: str, scored: Scores, interval: Interval) -> list[str]:
    return [
        name,
        _two(scored.accuracy),
        _two(scored.macro_f1),
        _interval(interval),
        *(_two(scored.per_class[s].f1) for s in SECTIONS),
    ]


def _model_table(models: Sequence[ModelResult], *, held_out: bool) -> str:
    rows = [
        _model_row(m.name, m.held_out, m.held_out_interval)
        if held_out
        else _model_row(m.name, m.cross_validated, m.cross_validated_interval)
        for m in models
    ]
    return _table(_MODEL_HEADER, rows)


def _confusion(result: SectionsResult) -> str:
    main = next(m for m in result.models if m.name == MAIN_MODEL)
    matrix = main.cross_validated.matrix
    header = "| gold \\ predicted | " + " | ".join(matrix.labels) + " |\n|---|---|---|---|"
    rows = [
        [gold, *(str(n) for n in counts)]
        for gold, counts in zip(matrix.labels, matrix.counts, strict=True)
    ]
    return _table(header, rows)


def _curve(curve: Sequence[CurvePoint]) -> str:
    header = "| share of training cases | cases | phrases | macro F1 |\n|---|---|---|---|"
    rows = [
        [
            f"{round(p.fraction * 100)} %",
            f"{p.train_cases:.1f}",
            f"{p.train_phrases:.1f}",
            _two(p.macro_f1),
        ]
        for p in curve
    ]
    return _table(header, rows)


def _worst(worst: Sequence[Prediction]) -> str:
    header = "| case | phrase | gold | predicted | p(gold) |\n|---|---|---|---|---|"
    rows = [
        [
            p.case_id,
            _cell(p.quote),
            p.truth,
            p.predicted,
            _DASH if p.true_probability is None else _two(p.true_probability),
        ]
        for p in worst
    ]
    return _table(header, rows)


def _duration(milliseconds: float) -> str:
    if milliseconds < 1000:
        return f"{milliseconds:.1f} ms"
    return f"{milliseconds / 1000:,.1f} s"


def _dollars(amount: Decimal) -> str:
    return f"${amount.quantize(Decimal('0.01'), ROUND_HALF_UP):,}"


def _scores_cells(scored: Scores | None) -> list[str]:
    return [_DASH, _DASH] if scored is None else [_two(scored.accuracy), _two(scored.macro_f1)]


def _claude_row(comparison: ClaudeComparison) -> list[str]:
    share = (
        round(comparison.labelled * 100 / comparison.gold_phrases) if comparison.gold_phrases else 0
    )
    cost = comparison.claude_cost_per_1000_usd
    time = comparison.claude_ms_per_1000
    return [
        f"Claude ({comparison.model}, run {comparison.run_id})",
        str(comparison.labelled),
        f"{comparison.labelled} of {comparison.gold_phrases} ({share} %)",
        *_scores_cells(comparison.claude),
        "not measured" if cost is None else _dollars(cost),
        "not measured" if time is None else _duration(time),
    ]


def _skipped_note(comparison: ClaudeComparison, *, several: bool) -> str | None:
    """Which phrases a run left unlabelled; nothing to say when it labelled them all."""
    skipped = comparison.gold_phrases - comparison.labelled
    if skipped <= 0:
        return None
    count = f"{skipped} phrase" if skipped == 1 else f"{skipped} phrases"
    got = "It is" if skipped == 1 else "They are"
    label = f"{comparison.model}, run {comparison.run_id}: the other " if several else "The other "
    return (
        f"{label}{count} of the planned cases got no label from Claude. "
        f"{got} counted in coverage, never dropped."
    )


def _against_claude(result: SectionsResult) -> str:
    comparisons = result.claude
    if not comparisons:
        return (
            "Not measured yet: the live eval runs save each run to `evals/results/<run>.json`; "
            "run this command with `--results` pointing at one."
        )
    header = (
        "| | phrases scored | coverage | accuracy | macro F1 | cost per 1,000 phrases "
        "| time per 1,000 phrases |\n|---|---|---|---|---|---|---|"
    )
    first = comparisons[0]
    rows = [
        [
            "Logistic regression (never saw the case)",
            str(first.labelled),
            "every phrase",
            *_scores_cells(first.classifier),
            "$0.00",
            _duration(result.timing.predict_ms_per_1000),
        ],
        *(_claude_row(c) for c in comparisons),
    ]
    several = len(comparisons) > 1
    skipped = [n for c in comparisons if (n := _skipped_note(c, several=several)) is not None]
    basis = "Accuracy and macro F1 are on the phrases Claude's drafts quoted."
    notes = [basis, *skipped] if several else [" ".join([basis, *skipped])]
    if several:
        notes.append(
            "The classifier row is scored on the phrases the first run labelled; a run that "
            "labelled other phrases is not compared on exactly the same ones."
        )
    if any(not c.results_read for c in comparisons):
        notes.append("Coverage counted against every gold case (no results file).")
    notes.append(
        "A phrase that several draft lines quote is labelled by the first of them in the order "
        "Focus, Data, Action, Response."
    )
    notes.append("Claude's cost and time are the whole draft's, not only the section labels'.")
    return _table(header, rows) + "\n\n" + "\n\n".join(notes)


def _gain(gain: float) -> str:
    """The step's gain in hundredths, or in more digits where hundredths would print it as the
    still-climbing line itself: 0.0196 is under 0.02, so it never reads "0.02, under the 0.02"."""
    if _two(gain) == _two(STILL_CLIMBING) and gain != STILL_CLIMBING:
        return f"{gain:.4f}".rstrip("0")
    return _two(gain)


def _curve_note(result: SectionsResult) -> str:
    curve = result.learning_curve
    if len(curve) < 2:
        return "The curve has too few points to say whether more phrases would help."
    gain = curve[-1].macro_f1 - curve[-2].macro_f1
    step = f"The last step {'added' if gain >= 0 else 'lost'} {_gain(abs(gain))} macro F1"
    line = _two(STILL_CLIMBING)
    if result.climbing:
        return (
            f"{step}, at least the {line} we'd call still climbing, so more labelled phrases "
            "would likely help."
        )
    main = next(m for m in result.models if m.name == MAIN_MODEL)
    interval = main.cross_validated_interval
    width = interval.high - interval.low
    if width <= STILL_CLIMBING:
        return f"{step}, under the {line} we'd call still climbing."
    return (
        f"{step}, under the {line} we'd call still climbing; the cross-validated interval is "
        f"{_two(width)} wide, wider than that, so this is a hint, not a finding."
    )


def _claude_cost(result: SectionsResult) -> str:
    """Claude's cost per 1,000 phrases for the sentence on cost: one figure, or the range over
    the runs, each end named by its model. Empty when no run was priced."""
    priced = [
        (c.claude_cost_per_1000_usd, c.model)
        for c in result.claude
        if c.claude_cost_per_1000_usd is not None
    ]
    if not priced:
        return ""
    cheapest, dearest = min(priced), max(priced)
    if len(priced) == 1:
        return f" (Claude's draft cost {_dollars(cheapest[0])} per 1,000 phrases)"
    low = f"{_dollars(cheapest[0])} ({cheapest[1]})"
    high = f"{_dollars(dearest[0])} ({dearest[1]})"
    return f" (Claude's draft cost from {low} to {high} per 1,000 phrases)"


def _when_plain_ml(result: SectionsResult) -> str:
    claude_cost = _claude_cost(result)
    return "\n".join(
        [
            "Choose plain machine learning when:",
            "",
            "- the volume is high and the label set is fixed (here: D, A and R);",
            "- a label should cost microseconds, not seconds: about "
            f"{result.timing.predict_ms_per_1000:.1f} microseconds a phrase here;",
            f"- a call should cost $0{claude_cost};",
            "- it must run offline, on the machine that holds the data, with nothing leaving "
            "the server;",
            "- the same phrase must get the same answer every time.",
            "",
            "Claude is the better choice when there is little labelled data, when the labels may "
            "change or grow, and when the meaning runs across sentences (whether a phrase is a "
            "Response can depend on the Action before it).",
            "",
            f"The set is small ({result.phrases} phrases), so the intervals are wide and a "
            "one-point difference means nothing. The gold labels are AI-written until a "
            "registered nurse reviews them.",
        ]
    )


def render(result: SectionsResult, today: date) -> str:
    """The whole report as Markdown, ending with one newline."""
    counts = ", ".join(f"{s} {result.per_section[s]}" for s in SECTIONS)
    held_out = ", ".join(result.split.held_out)
    command = "python -m nursing_evals.sections"
    for comparison in result.claude:
        if comparison.results_read:
            command += f" --results evals/results/{comparison.run_id}.json"
        else:  # read from an export alone
            command += f" --export evals/results/{comparison.run_id}{EXPORT_SUFFIX}"
    sections = [
        "# Section labels: a plain classifier and Claude",
        f"Generated by `{command} --write docs/evals/sections.md`; edits are overwritten.",
        "\n".join(
            [
                f"- Date: {today.isoformat()}",
                f"- Data: {result.cases} cases, {result.phrases} phrases ({counts}); synthetic "
                "gold set, AI-reviewed; the section labels are AI-written; nurse review pending",
                f"- Seed: {result.seed}",
                "- Cost: none (runs on this machine)",
            ]
        ),
        "## Why D, A and R",
        "A phrase of a nurse's rough note is Data (what she saw or measured), Action (what she "
        "did) or Response (how the patient answered). F (Focus) is the draft's own summary of "
        "the Data, not a phrase the nurse wrote, and US DAR notes have no F, so the classifier "
        "chooses among D, A and R only.",
        "## Method",
        "\n".join(
            [
                "- Features: TF-IDF of the phrase alone, over its words and over character n-grams "
                "of 2 to 5 letters.",
                "- Five models: logistic regression (balanced classes; the main one), linear "
                "SVC, complement naive Bayes, a majority-section baseline and a keyword rule.",
                f"- Split: {result.folds}-fold cross-validation over the "
                f"{len(result.split.development)} development cases, grouped by case so one "
                "case's style never sits in both "
                f"train and test; the held-out cases ({held_out}) are scored once.",
                "- No tuning: library defaults, apart from balanced class weights for the two "
                "linear models and more iterations (1,000) for logistic regression.",
                "- Retrained every run from the gold cases; nothing is loaded from a model file.",
            ]
        ),
        "## Cross-validated (development cases)",
        _model_table(result.models, held_out=False),
        "## Held-out cases (scored once)",
        _model_table(result.models, held_out=True),
        "## Confusion matrix (logistic regression, cross-validated)",
        "Rows are the gold section, columns the predicted section.",
        _confusion(result),
        "## Learning curve",
        _curve(result.learning_curve),
        _curve_note(result),
        f"## The {len(result.worst)} phrases it got most wrong",
        _worst(result.worst),
        "## Against Claude",
        _against_claude(result),
        "## When plain ML is the better choice",
        _when_plain_ml(result),
    ]
    return "\n\n".join(sections) + "\n"
