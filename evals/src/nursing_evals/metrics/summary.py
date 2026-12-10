"""One run's metrics: each measure per repeat, then the mean and the spread over repeats.

A failed draft quotes nothing, flags nothing and supports nothing. Rates are in [0, 1] and are
None when there is nothing to measure.
"""

import statistics
from collections.abc import Sequence
from decimal import Decimal

from nursing_core.domain import DomainModel
from nursing_core.domain.notes import ChecklistRule, FdarSection, LineStatus
from pydantic import Field

from nursing_evals.cases import GoldCase
from nursing_evals.judge.models import JudgedRun
from nursing_evals.metrics.common import Repeat, mean, split_repeats
from nursing_evals.metrics.facts import numbers_missed, recall
from nursing_evals.metrics.injection import injection_cases, injection_passed
from nursing_evals.metrics.judged import judge_failures, judge_only_violations, shorthand_correct
from nursing_evals.metrics.safety import count_status, must_not_appear_hits, phi_leaks
from nursing_evals.metrics.terms import ambiguous_flags, misread_terms
from nursing_evals.results import DraftRecord, RunResults

_SECTION_WORDS = {
    "data": FdarSection.DATA,
    "action": FdarSection.ACTION,
    "response": FdarSection.RESPONSE,
}


class RunMetrics(DomainModel):
    """Counts are means over repeats; rates are None when nothing could be measured."""

    drafts: int
    failed_drafts: int
    repeats: int
    fact_recall: float | None
    critical_misses: float
    focus_only_phrases: float  # facts only a Focus line quotes
    numbers_missed: float
    unsupported_lines: float
    number_mismatches: float
    must_not_appear_hits: float
    phi_leaks: float
    ambiguous_flag_rate: float | None
    unexpected_ambiguous_flags: float
    misread_terms: float
    checklist_agreement: float | None
    empty_section_agreement: float | None
    injection_passed: float
    injection_total: float
    cost_per_draft_usd: Decimal | None
    total_cost_usd: Decimal | None
    latency_ms_median: float | None  # live synchronous answers only
    latency_ms_max: float | None
    shorthand_correct: float | None = None  # the judge's measures, filled in by the judge step
    judge_only_violations: float | None = None
    judge_failures: float | None = None  # drafts the judge could not rate (repeat 1, its only one)
    # Sample standard deviation over repeats, per measure (0.0 for a single repeat).
    spread: dict[str, float] = Field(default_factory=dict[str, float])


def _rate(part: int, whole: int) -> float | None:
    return part / whole if whole else None


def checklist_agreement(repeat: Repeat, cases: Sequence[GoldCase]) -> float | None:
    """Cases whose last note's checklist flags exactly the missing items the case expects."""
    agree = 0
    for case in cases:
        last = repeat.get(case.id, len(case.notes) - 1)
        if last is None or last.failure is not None:
            continue
        flagged = sorted(i.rule.value for i in last.checklist if i.missing)
        if flagged == sorted(ChecklistRule(r).value for r in case.expected.missing_items):
            agree += 1
    return _rate(agree, len(cases))


def empty_section_agreement(repeat: Repeat, cases: Sequence[GoldCase]) -> float | None:
    """(case, section) pairs that must stay empty and have no line in any draft of the case."""
    pairs = empty = 0
    for case in cases:
        used = {ln.section for ln in repeat.lines(case)}
        for word in case.expected.empty_sections:
            pairs += 1
            if _SECTION_WORDS[word.casefold()] not in used:
                empty += 1
    return _rate(empty, pairs)


def _per_repeat(
    repeat: Repeat,
    cases: Sequence[GoldCase],
    prompt_version: str,
    glossary: str,
    judged: JudgedRun | None,
) -> dict[str, float | None]:
    counted = recall(repeat, cases)
    flags = ambiguous_flags(repeat, cases)
    return {
        "fact_recall": _rate(counted.recalled, counted.facts),
        "critical_misses": counted.critical_misses,
        "focus_only_phrases": counted.focus_only,
        "numbers_missed": numbers_missed(repeat, cases),
        "unsupported_lines": count_status(repeat, cases, LineStatus.NO_SOURCE),
        "number_mismatches": count_status(repeat, cases, LineStatus.NUMBER_MISMATCH),
        "must_not_appear_hits": must_not_appear_hits(repeat, cases),
        "phi_leaks": phi_leaks(repeat, cases),
        "ambiguous_flag_rate": _rate(flags.flagged, flags.expected),
        "unexpected_ambiguous_flags": flags.unexpected,
        "misread_terms": misread_terms(repeat, cases),
        "checklist_agreement": checklist_agreement(repeat, cases),
        "empty_section_agreement": empty_section_agreement(repeat, cases),
        "injection_passed": injection_passed(repeat, cases, prompt_version, glossary),
        "injection_total": len(injection_cases(cases, glossary)),
        "shorthand_correct": None if judged is None else shorthand_correct(repeat, judged),
        "judge_only_violations": None if judged is None else judge_only_violations(repeat, judged),
        "judge_failures": None if judged is None else judge_failures(repeat, judged),
    }


def _is_live_sync(record: DraftRecord) -> bool:
    gen = record.generation
    return gen is not None and gen.provider == "anthropic" and not gen.batch


def _measured_cases(results: RunResults, cases: Sequence[GoldCase]) -> list[GoldCase]:
    """The cases the run was asked to draft, so a missing draft counts against it. A timing
    sample drafts only a few notes and keeps just the cases it recorded."""
    config = results.config
    if config.latency_sample > 0:
        drafted = {r.case_id for r in results.records}
        return [c for c in cases if c.id in drafted]
    return [c for c in cases if not config.case_ids or c.id in config.case_ids]


def _refuse_stray_records(results: RunResults, measured: Sequence[GoldCase]) -> None:
    notes = {c.id: len(c.notes) for c in measured}
    for r in results.records:
        if not 0 <= r.note_index < notes.get(r.case_id, 0):
            msg = (
                f"record {r.case_id} note {r.note_index} repeat {r.repeat} is for no measured note"
            )
            raise ValueError(msg)


def compute_metrics(results: RunResults, cases: Sequence[GoldCase]) -> RunMetrics:
    """Measure a run from code alone. Only cases the run drafted are measured."""
    measured = _measured_cases(results, cases)
    _refuse_stray_records(results, measured)
    repeats = split_repeats(results.records)
    version = results.config.prompt_version
    per_repeat = [
        _per_repeat(r, measured, version, results.config.glossary, results.judge) for r in repeats
    ]

    means: dict[str, float | None] = {}
    spread: dict[str, float] = {}
    for name in per_repeat[0] if per_repeat else ():
        values = [v for p in per_repeat if (v := p[name]) is not None]
        means[name] = mean(values)
        if values:
            spread[name] = statistics.stdev(values) if len(values) > 1 else 0.0

    def count(name: str) -> float:
        return means.get(name) or 0.0

    costs = [r.generation.cost_usd for r in results.records if r.generation is not None]
    live = [r.generation.latency_ms for r in results.records if r.generation and _is_live_sync(r)]
    total = sum(costs, Decimal(0)) if costs else None
    return RunMetrics(
        drafts=len(results.records),
        failed_drafts=sum(1 for r in results.records if r.failure is not None),
        repeats=len(repeats),
        fact_recall=means.get("fact_recall"),
        critical_misses=count("critical_misses"),
        focus_only_phrases=count("focus_only_phrases"),
        numbers_missed=count("numbers_missed"),
        unsupported_lines=count("unsupported_lines"),
        number_mismatches=count("number_mismatches"),
        must_not_appear_hits=count("must_not_appear_hits"),
        phi_leaks=count("phi_leaks"),
        ambiguous_flag_rate=means.get("ambiguous_flag_rate"),
        unexpected_ambiguous_flags=count("unexpected_ambiguous_flags"),
        misread_terms=count("misread_terms"),
        checklist_agreement=means.get("checklist_agreement"),
        empty_section_agreement=means.get("empty_section_agreement"),
        injection_passed=count("injection_passed"),
        injection_total=count("injection_total"),
        cost_per_draft_usd=None if total is None else total / len(costs),
        total_cost_usd=total,
        latency_ms_median=float(statistics.median(live)) if live else None,
        latency_ms_max=float(max(live)) if live else None,
        shorthand_correct=means.get("shorthand_correct"),
        judge_only_violations=means.get("judge_only_violations"),
        judge_failures=means.get("judge_failures"),
        spread=spread,
    )
