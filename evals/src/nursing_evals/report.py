"""The comparison report: one table over the runs, then the sections that explain it."""

import json
from collections.abc import Mapping, Sequence
from decimal import ROUND_HALF_EVEN, Decimal, localcontext
from typing import Any, NamedTuple

from nursing_core.providers.pricing import cost_usd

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
SECTION_ACCURACY_NOTE = "Section accuracy is scored on repeat 1's labels."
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


_UNSENT = ("BatchNotSent", "BatchUnknown", "NotSent")


def whole_run(run: RunResults) -> bool:
    """The one definition of a whole run, which alone is compared with other runs: every case was
    asked for (no `--cases`), it is not a timing sample, it finished (a batch run whose open
    batches were never read has no `finished_at`), and no draft was left unsent (a record failing
    with BatchNotSent, BatchUnknown or NotSent: the run was stopped or lost a batch)."""
    c = run.config
    return (
        not c.case_ids
        and not c.latency_sample
        and run.finished_at is not None
        and not any((r.failure or "").startswith(_UNSENT) for r in run.records)
    )


def _partial(run: RunResults) -> bool:
    """A run that is not whole and not a timing sample (which has its own mode)."""
    return not run.config.latency_sample and not whole_run(run)


def _mode(run: RunResults) -> str:
    config = run.config
    if config.batch:
        mode = "batch"
    else:
        mode = f"sync sample ({config.latency_sample})" if config.latency_sample else "sync"
    if config.provider != "anthropic":  # a fake or replay run has real-looking numbers and no cost
        mode = f"{mode} ({config.provider})"
    return f"{mode} partial" if _partial(run) else mode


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
    # The labels come from repeat 1, while the other numbers of a repeated run average its repeats.
    repeat_one = any(
        m.repeats > 1 and not run.config.latency_sample and run.run_id in accuracy
        for run, m in zip(runs, metrics, strict=True)
    )
    lines = ["## Comparison", "", *_table(_COLUMNS, rows), ""]
    if repeat_one:
        lines += [SECTION_ACCURACY_NOTE, ""]
    return [*lines, note]


def _three_way(run: RunResults) -> bool:
    """A whole arm of the three-way: a whole run (`whole_run`), so a partial one never sits beside
    the full run of the same arm."""
    c = run.config
    return c.model == _THREE_WAY_MODEL and c.prompt_version == _THREE_WAY_PROMPT and whole_run(run)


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


def prompt_cost_per_draft(run: RunResults) -> Decimal | None:
    """What the prompts of a run's drafted records cost on average: uncached, cache-write and
    cache-read tokens priced, the answer's output tokens not. Only Claude's drafts are priced: a
    fake or replayed draft has no price of its own. None when no such record was drafted."""
    with localcontext() as context:  # the global context must not change a published number
        context.prec = 50
        costs = [
            cost_usd(
                g.model,
                g.input_tokens - g.cache_creation_tokens - g.cache_read_tokens,
                0,
                g.cache_creation_tokens,
                g.cache_read_tokens,
                batch=g.batch,
            )
            for r in run.records
            if (g := r.generation) is not None and g.provider == "anthropic"
        ]
        return sum(costs, Decimal(0)) / len(costs) if costs else None


def cached_prompt_tokens(run: RunResults) -> int:
    """The most prompt tokens any record of the run wrote to or read from the cache."""
    return max(
        (
            r.generation.cache_read_tokens + r.generation.cache_creation_tokens
            for r in run.records
            if r.generation is not None
        ),
        default=0,
    )


class GlossaryCost(NamedTuple):
    """The measured cost of the arms of the three-way, per draft, and the arms they come from."""

    whole_prompt: Decimal
    whole_total: Decimal
    retrieved_prompt: Decimal
    retrieved_total: Decimal
    none_prompt: Decimal | None
    cached_prompt_tokens: int
    verdict: str
    arms: tuple[tuple[RunResults, RunMetrics], ...]  # the none, whole and retrieved arms present


def _arms(
    runs: Sequence[RunResults], metrics: Sequence[RunMetrics]
) -> dict[str, tuple[RunResults, RunMetrics]]:
    """One run per arm of the three-way, in the order none, whole, retrieved. When several runs
    fill an arm, the first in input order is the one used, by the verdict and the JSON alike."""
    chosen: dict[str, tuple[RunResults, RunMetrics]] = {}
    for run, m in zip(runs, metrics, strict=True):
        if _three_way(run):
            chosen.setdefault(run.config.glossary, (run, m))
    return {arm: chosen[arm] for arm in _ARM_ORDER if arm in chosen}


def _printed6(value: Decimal) -> Decimal:
    """A cost at the six decimals the report prints it with."""
    with localcontext() as context:
        context.prec = 50
        return value.quantize(Decimal("0.000001"), rounding=ROUND_HALF_EVEN)


def glossary_cost(runs: Sequence[RunResults], metrics: Sequence[RunMetrics]) -> GlossaryCost | None:
    """None unless the three-way holds a whole and a retrieved arm priced from Claude's drafts."""
    arms = _arms(runs, metrics)
    if "whole" not in arms or "retrieved" not in arms:
        return None
    (whole, whole_m), (retrieved, retrieved_m) = arms["whole"], arms["retrieved"]
    whole_prompt = prompt_cost_per_draft(whole)
    retrieved_prompt = prompt_cost_per_draft(retrieved)
    whole_total = whole_m.cost_per_draft_usd
    retrieved_total = retrieved_m.cost_per_draft_usd
    if (
        whole_prompt is None
        or retrieved_prompt is None
        or whole_total is None
        or retrieved_total is None
    ):
        return None
    # The verdict compares what the line prints, so it never contradicts it.
    printed_whole, printed_retrieved = _printed6(whole_total), _printed6(retrieved_total)
    if printed_whole < printed_retrieved:
        verdict = "At this size the whole glossary was the cheaper way."
    elif printed_whole > printed_retrieved:
        verdict = "At this size retrieval was the cheaper way."
    else:
        verdict = "At this size the whole glossary and retrieval cost the same."
    none_prompt = prompt_cost_per_draft(arms["none"][0]) if "none" in arms else None
    return GlossaryCost(
        whole_prompt,
        whole_total,
        retrieved_prompt,
        retrieved_total,
        none_prompt,
        cached_prompt_tokens(whole),
        verdict,
        tuple(arms.values()),
    )


def _money6(value: Decimal) -> str:
    return f"${_printed6(value):f}"


def _uncached(cost: GlossaryCost) -> str:
    """What ends the sentence on retrieval: the no-glossary arm's prompt cost, when it was run."""
    if cost.none_prompt is None:
        return "."
    return (
        f"; with no glossary the prompt cost {_money6(cost.none_prompt)}, "
        "its instructions sent uncached."
    )


def _crossover(top_k: int, cost: GlossaryCost | None) -> list[str]:
    entries = crossover_entries(1.0, top_k)
    lines = [
        "## Where the whole glossary stops paying",
        "",
        f"Counting only the glossary's own tokens, at Haiku's prices, with one cache write shared "
        f"by {DEFAULT_NOTES_PER_WRITE} notes, a cached whole glossary costs more per note than "
        f"retrieving {top_k} entries once it holds {entries} entries. Entry size does not change "
        "that.",
        "",
        "A measurement can differ: the whole glossary's cache breakpoint also covers the "
        "instructions before it, which the no-glossary and retrieved arms send uncached on every "
        "call.",
    ]
    if cost is not None:
        lines += [
            "",
            "Measured in these runs, per draft: the whole glossary's prompt cost "
            f"{_money6(cost.whole_prompt)} and its total {_money6(cost.whole_total)}; retrieval's "
            f"prompt cost {_money6(cost.retrieved_prompt)} and its total "
            f"{_money6(cost.retrieved_total)}{_uncached(cost)} The whole arm's cached prompt held "
            f"{cost.cached_prompt_tokens:,} tokens. {cost.verdict}",
        ]
    return lines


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
        [
            "# Eval report",
            "",
            "Generated by `make eval-report` from the runs listed in results.json; edits are "
            "overwritten.",
        ],
        _comparison(runs, metrics, section_accuracy or {}),
        _glossary(runs, metrics),
        _variance(),
        _judge(runs, metrics),
        _crossover(top_k, glossary_cost(runs, metrics)),
        [
            "## Related reports",
            "",
            "- [Retrieval](retrieval.md)",
            "- [Sections](sections.md)",
        ],
    ]
    return "\n\n".join("\n".join(p) for p in parts) + "\n"


# results.json ------------------------------------------------------------------------------

SCHEMA_VERSION = 2


# Every per-draft average is a repeating decimal, so it is written to a declared scale instead of
# to whatever the thread's Decimal context happens to hold. A total is a sum of exact costs, so it
# is written exactly.
AVERAGE_QUANTUM = Decimal("1E-10")
_MONEY: dict[str, str] = {
    "currency": "USD",
    "average_quantum": "1E-10",
    "rounding": "half-even",
}


def _decimal_text(value: Decimal | None) -> str | None:
    """Money as an exact decimal string, never in exponent form."""
    return None if value is None else format(value, "f")


def _average_text(value: Decimal | None) -> str | None:
    """A per-draft average at the declared scale, whatever the global Decimal context."""
    if value is None:
        return None
    with localcontext() as context:
        context.prec = 50
        return format(value.quantize(AVERAGE_QUANTUM, rounding=ROUND_HALF_EVEN), "f")


def _mode_key(run: RunResults) -> str:
    if run.config.batch:
        return "batch"
    return "sync_sample" if run.config.latency_sample else "sync"


def _run_metrics(run: RunResults, m: RunMetrics, accuracy: Mapping[str, float]) -> dict[str, Any]:
    """Every number the Markdown shows. A timing sample's quality numbers are null."""
    quality = not run.config.latency_sample
    spread = m.spread.get("fact_recall") if m.repeats > 1 else None
    return {
        "fact_recall": m.fact_recall if quality else None,
        "fact_recall_spread": spread if quality else None,
        "unsupported_lines": m.unsupported_lines if quality else None,
        "number_mismatches": m.number_mismatches if quality else None,
        "numbers_missed": m.numbers_missed if quality else None,
        "critical_misses": m.critical_misses if quality else None,
        "phi_leaks": m.phi_leaks if quality else None,
        "injection_passed": m.injection_passed if quality else None,
        "injection_total": m.injection_total if quality else None,
        "misread_terms": m.misread_terms if quality else None,
        "ambiguous_flag_rate": m.ambiguous_flag_rate if quality else None,
        "section_accuracy": accuracy.get(run.run_id) if quality else None,
        "shorthand_correct": m.shorthand_correct,
        "judge_only_violations": m.judge_only_violations,
        "judge_failures": m.judge_failures,
        "cost_per_draft_usd": _average_text(m.cost_per_draft_usd),
        "latency_ms_median": m.latency_ms_median,
        "latency_ms_max": m.latency_ms_max,
    }


def _glossary_json(cost: GlossaryCost | None) -> dict[str, Any] | None:
    if cost is None:
        return None
    arms = [
        {
            "glossary": r.config.glossary,
            "model": r.config.model,
            "prompt": r.config.prompt_version,
            "total_cost_per_draft_usd": _average_text(m.cost_per_draft_usd),
            "prompt_cost_per_draft_usd": _average_text(prompt_cost_per_draft(r)),
            "cached_prompt_tokens": cached_prompt_tokens(r) if _is_whole(r) else None,
        }
        for r, m in cost.arms
    ]
    return {"arms": arms, "verdict": cost.verdict}


def render_results_json(
    runs: Sequence[RunResults],
    metrics: Sequence[RunMetrics],
    *,
    section_accuracy: Mapping[str, float] | None = None,
    top_k: int = 8,
) -> str:
    """The report's numbers as JSON for a public evals page. It holds no timestamp of its own and
    keeps its keys in a fixed order, so the same runs always give the same bytes."""
    if len(runs) != len(metrics):
        msg = "a report needs one set of metrics per run"
        raise ValueError(msg)
    accuracy = section_accuracy or {}
    data: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "money": _MONEY,
        "runs": [
            {
                "run_id": r.run_id,
                "model": r.config.model,
                "effort": r.config.effort,
                "prompt": r.config.prompt_version,
                "glossary": r.config.glossary,
                "mode": _mode_key(r),
                "latency_sample": r.config.latency_sample or None,
                "partial": _partial(r),
                "provider": r.config.provider,
                "repeats": m.repeats,
                "drafts": m.drafts,
                "drafts_cost_usd": _decimal_text(m.total_cost_usd),
                "judge_cost_usd": None
                if r.judge is None
                else _decimal_text(r.judge.total_cost_usd),
                "failed_drafts": m.failed_drafts,
                "metrics": _run_metrics(r, m, accuracy),
            }
            for r, m in zip(runs, metrics, strict=True)
        ],
        "glossary": _glossary_json(glossary_cost(runs, metrics)),
        "crossover": {
            "top_k": top_k,
            "notes_per_write": DEFAULT_NOTES_PER_WRITE,
            "entries": crossover_entries(1.0, top_k),
        },
        "notes": {"judge": JUDGE_CAVEAT, "self_preference": SELF_PREFERENCE},
    }
    return json.dumps(data, indent=2) + "\n"


def _is_whole(run: RunResults) -> bool:
    return run.config.glossary == "whole"
