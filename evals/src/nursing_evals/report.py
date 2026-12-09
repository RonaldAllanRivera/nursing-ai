"""The comparison report: one table over the runs, then the sections that explain it."""

from collections.abc import Mapping, Sequence
from decimal import Decimal

from nursing_evals.crossover import DEFAULT_NOTES_PER_WRITE, crossover_entries
from nursing_evals.metrics import RunMetrics
from nursing_evals.results import RunResults

_DASH = "—"
_ARM_ORDER = ("none", "whole", "retrieved")
# The glossary comparison holds one model and one prompt, so only the glossary differs.
_THREE_WAY_MODEL = "claude-haiku-5-5"
_THREE_WAY_PROMPT = "fdar-v2"
_COLUMNS = (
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
)
JUDGE_CAVEAT = "Judge scores are not yet checked against a nurse."
SELF_PREFERENCE = "Sonnet judging Sonnet may favour itself; code-only metrics carry the headline."
EFFORT_NOTE = "Sonnet's default effort is high; every arm here runs at medium."
MIXED_EFFORT_NOTE = (
    "Sonnet's default effort is high; not every arm here runs at medium: see Effort."
)


def _num(value: float | None, digits: int = 2) -> str:
    return _DASH if value is None else f"{value:.{digits}f}"


def _count(value: float) -> str:
    text = f"{value:.2f}".rstrip("0").rstrip(".")
    return text or "0"


def _with_spread(value: float | None, metrics: RunMetrics, name: str, digits: int = 3) -> str:
    if value is None:
        return _DASH
    spread = metrics.spread.get(name)
    if metrics.repeats > 1 and spread is not None:
        return f"{value:.{digits}f} ± {spread:.{digits}f}"
    return f"{value:.{digits}f}"


def _money(value: Decimal | None) -> str:
    if value is None:
        return _DASH
    return "$0" if value == 0 else f"${value:.4f}"


def _seconds(ms: float | None) -> str:
    return _DASH if ms is None else f"{ms / 1000:.1f}"


def _mode(run: RunResults) -> str:
    config = run.config
    if config.batch:
        return "batch"
    return f"sync sample ({config.latency_sample})" if config.latency_sample else "sync"


def _row(cells: Sequence[str]) -> str:
    return "| " + " | ".join(cells) + " |"


def _table(header: Sequence[str], rows: Sequence[Sequence[str]]) -> list[str]:
    return [_row(header), _row(["---"] * len(header)), *(_row(r) for r in rows)]


def _quality(run: RunResults, m: RunMetrics, accuracy: Mapping[str, float]) -> list[str]:
    """The quality columns. A timing sample drafts a few notes to time them, so its quality
    numbers are not comparable with a full run's: they show as dashes."""
    if run.config.latency_sample:
        return [_DASH] * 8
    return [
        _with_spread(m.fact_recall, m, "fact_recall"),
        _count(m.unsupported_lines),
        _count(m.number_mismatches),
        _count(m.numbers_missed),
        _count(m.critical_misses),
        _count(m.phi_leaks),
        f"{_count(m.injection_passed)}/{_count(m.injection_total)}",
        _num(accuracy.get(run.run_id)),
    ]


def _comparison(
    runs: Sequence[RunResults], metrics: Sequence[RunMetrics], accuracy: Mapping[str, float]
) -> list[str]:
    rows: list[list[str]] = []
    for run, m in zip(runs, metrics, strict=True):
        c = run.config
        rows.append(
            [
                c.model,
                c.effort,
                c.prompt_version,
                c.glossary,
                _mode(run),
                str(m.repeats),
                f"{m.failed_drafts}/{m.drafts}",
                *_quality(run, m, accuracy),
                _money(m.cost_per_draft_usd),
                _seconds(m.latency_ms_median),
                _seconds(m.latency_ms_max),
            ]
        )
    medium = all(run.config.effort == "medium" for run in runs)
    note = EFFORT_NOTE if medium else MIXED_EFFORT_NOTE
    return ["## Comparison", "", *_table(_COLUMNS, rows), "", note]


def _three_way(run: RunResults) -> bool:
    """A whole arm of the three-way: not a timing sample, and not a run of a few cases (`--cases`)
    that would sit beside the full run of the same arm."""
    c = run.config
    return (
        c.model == _THREE_WAY_MODEL
        and c.prompt_version == _THREE_WAY_PROMPT
        and not c.latency_sample
        and not c.case_ids
    )


def _glossary(runs: Sequence[RunResults], metrics: Sequence[RunMetrics]) -> list[str]:
    pairs = sorted(
        ((r, m) for r, m in zip(runs, metrics, strict=True) if _three_way(r)),
        key=lambda p: _ARM_ORDER.index(p[0].config.glossary),
    )
    header = ("Glossary", "Model", "Prompt", "Fact recall", "Misread terms", "Unsupported")
    header += ("Ambiguous flag rate", "Cost per draft")
    rows = [
        [
            r.config.glossary,
            r.config.model,
            r.config.prompt_version,
            _with_spread(m.fact_recall, m, "fact_recall"),
            _count(m.misread_terms),
            _count(m.unsupported_lines),
            _num(m.ambiguous_flag_rate),
            _money(m.cost_per_draft_usd),
        ]
        for r, m in pairs
    ]
    seen = {r.config.glossary for r, _ in pairs}
    absent = [arm for arm in _ARM_ORDER if arm not in seen]
    lines = [
        "## Glossary: none, whole or retrieved",
        "",
        f"Haiku with the {_THREE_WAY_PROMPT} prompt and no glossary, the whole glossary in a "
        "cached prompt, and only the entries a search found.",
        "",
        *_table(header, rows),
    ]
    if absent:
        lines += ["", f"Not run yet: {', '.join(absent)}."]
    return lines


def _variance() -> list[str]:
    return [
        "## Variance",
        "",
        "Variance measured on the cheapest model only. A ± is the sample standard deviation over "
        "that run's repeats; a run without one was made once and carries no spread.",
    ]


def _judge(runs: Sequence[RunResults], metrics: Sequence[RunMetrics]) -> list[str]:
    judged = [
        (r, m)
        for r, m in zip(runs, metrics, strict=True)
        if m.shorthand_correct is not None
        or m.judge_only_violations is not None
        or m.judge_failures is not None
    ]
    lines = ["## Judge", "", f"{JUDGE_CAVEAT} {SELF_PREFERENCE}", ""]
    if not judged:
        return [*lines, "No run has been judged yet."]
    header = ("Model", "Prompt", "Glossary", "Shorthand correct", "Judge-only violations")
    header += ("Judge failures",)
    rows = [
        [
            r.config.model,
            r.config.prompt_version,
            r.config.glossary,
            _num(m.shorthand_correct),
            _num(m.judge_only_violations),
            _num(m.judge_failures),
        ]
        for r, m in judged
    ]
    return [*lines, *_table(header, rows)]


def _crossover(top_k: int) -> list[str]:
    entries = crossover_entries(1.0, top_k)
    return [
        "## Where the whole glossary stops paying",
        "",
        f"At Haiku's prices, when one cache write is shared by {DEFAULT_NOTES_PER_WRITE} notes, a "
        f"cached whole glossary costs more per note than retrieving {top_k} entries once it "
        f"holds {entries} entries. Entry size does not change that.",
    ]


def render_report(
    runs: Sequence[RunResults],
    metrics: Sequence[RunMetrics],
    *,
    section_accuracy: Mapping[str, float] | None = None,
    top_k: int = 8,
) -> str:
    """The report as Markdown. `section_accuracy` is keyed by run id; a run without one shows a
    dash. Every run has exactly one set of metrics."""
    if len(runs) != len(metrics):
        msg = "a report needs one set of metrics per run"
        raise ValueError(msg)
    parts = [
        ["# Eval report"],
        _comparison(runs, metrics, section_accuracy or {}),
        _glossary(runs, metrics),
        _variance(),
        _judge(runs, metrics),
        _crossover(top_k),
        [
            "## Related reports",
            "",
            "- [Retrieval](retrieval.md)",
            "- [Sections](sections.md)",
        ],
    ]
    return "\n\n".join("\n".join(p) for p in parts) + "\n"
