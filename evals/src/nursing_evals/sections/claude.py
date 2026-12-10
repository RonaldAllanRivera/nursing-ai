"""Claude's section labels, read from an eval run and compared with the classifier's.

An eval run's drafts put each quoted gold phrase under a section. That is Claude's answer to the
same question the classifier answers, so the two are scored on the same phrases. A run also says
what its drafts cost and how long they took, which gives a price and a time per 1,000 phrases.
"""

import json
import statistics
from collections.abc import Sequence
from decimal import Decimal
from pathlib import Path
from typing import Final

from nursing_core.domain import DomainModel

from nursing_evals.cases import GoldCase, LabelledPhrase, Section, labelled_phrases
from nursing_evals.metrics import export_sections
from nursing_evals.results import DraftRecord, RunResults, load_results
from nursing_evals.sections.dataset import Prediction
from nursing_evals.sections.metrics import Scores, scores

EXPORT_SUFFIX: Final = ".sections.json"
MISMATCH: Final = "the run doesn't match the gold cases; re-run the eval on these cases"


class ClaudeRun(DomainModel):
    """What one eval run says: Claude's labels, and what its drafts cost and how long they took."""

    run_id: str
    model: str
    phrases: list[LabelledPhrase]  # Claude's section for each gold phrase a draft line quoted
    planned_cases: frozenset[str] | None  # None: every gold case
    results_read: bool  # False: only the export was available, so no cost or time
    # Cost and time come only from repeat-1 drafts made by the live provider. Each carries the gold
    # phrases of exactly the notes it covers, so the per-1,000 figures divide like by like.
    cost_usd: Decimal | None  # None: no live draft
    costed_phrases: int  # gold phrases of the notes `cost_usd` adds up
    median_latency_ms: float | None  # None: no timed (live, not batch) draft
    timed_notes: int
    timed_phrases: int  # gold phrases of the timed notes


class ClaudeComparison(DomainModel):
    """Claude and the classifier scored on the same phrases, with coverage, cost and time."""

    run_id: str
    model: str
    results_read: bool
    gold_phrases: int  # every gold phrase of the planned cases, quoted or not
    labelled: int  # the phrases Claude labelled
    claude: Scores | None  # None when nothing was labelled
    classifier: Scores | None  # on the same phrases as `claude`
    claude_cost_per_1000_usd: Decimal | None
    claude_ms_per_1000: float | None


def read_export(path: Path) -> list[LabelledPhrase]:
    """The sections export of a run: a JSON list of case id, quote and section."""
    try:
        data: object = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            raise ValueError("expected a JSON list")
        return [LabelledPhrase.model_validate(item) for item in data]  # pyright: ignore[reportUnknownVariableType]
    except (OSError, ValueError) as error:
        raise ValueError(f"{path}: {error}") from error


def read_run(
    cases: Sequence[GoldCase], *, results: Path | None = None, export: Path | None = None
) -> ClaudeRun:
    """Claude's side of a run, from its results file, its export, or both.

    With only an export, the results file is looked for beside it (`x.sections.json` goes with
    `x.json`); without one the run has labels but no cost, time or planned cases.
    """
    if results is None:
        if export is None:
            raise ValueError("read_run needs a results or an export path")
        sibling = export.with_name(export.name.removesuffix(EXPORT_SUFFIX) + ".json")
        if export.name.endswith(EXPORT_SUFFIX) and sibling.exists():
            results = sibling
        else:
            export_only = ClaudeRun(
                run_id=export.name.removesuffix(EXPORT_SUFFIX),
                model="unknown",
                phrases=read_export(export),
                planned_cases=None,
                results_read=False,
                cost_usd=None,
                costed_phrases=0,
                median_latency_ms=None,
                timed_notes=0,
                timed_phrases=0,
            )
            _check_matches(labelled_phrases(cases), export_only, export)
            return export_only
    try:
        run = load_results(results)
    except (OSError, ValueError) as error:
        raise ValueError(f"{results}: {error}") from error
    _refuse_stray_records(run, cases, results)
    # The labels are repeat 1's, so the cost and time are too.
    first = [r for r in run.records if r.repeat == 1 and r.generation is not None]
    if any(r.generation is not None and r.generation.provider == "fake" for r in first):
        raise ValueError(f"{results}: drafted by the fake provider, so its labels are not Claude's")
    live = [r for r in first if r.generation is not None and r.generation.provider == "anthropic"]
    # A batch answer's time is queue time, so it is priced but not timed.
    timed = [r for r in live if r.generation is not None and not r.generation.batch]
    config = run.config
    if config.latency_sample > 0:  # a timing sample drafts a few notes: it plans what it recorded
        planned: frozenset[str] | None = frozenset(r.case_id for r in run.records)
    else:
        planned = frozenset(config.case_ids) or None
    read = ClaudeRun(
        run_id=run.run_id,
        model=config.model,
        phrases=read_export(export) if export is not None else export_sections(run, cases),
        planned_cases=planned,
        results_read=True,
        cost_usd=sum((r.generation.cost_usd for r in live if r.generation), Decimal(0))
        if live
        else None,
        costed_phrases=_gold_phrases(cases, live),
        median_latency_ms=float(
            statistics.median(r.generation.latency_ms for r in timed if r.generation)
        )
        if timed
        else None,
        timed_notes=len(timed),
        timed_phrases=_gold_phrases(cases, timed),
    )
    _check_matches(labelled_phrases(cases), read, *(p for p in (results, export) if p is not None))
    return read


def _refuse_stray_records(run: RunResults, cases: Sequence[GoldCase], path: Path) -> None:
    """Every record must draft a gold note, once per repeat: a stray or a repeated record would
    add its cost and time to Claude's side (the metrics refuse the same records)."""
    notes = {c.id: len(c.notes) for c in cases}
    seen: set[tuple[str, int, int]] = set()
    for r in run.records:
        where = f"record {r.case_id} note {r.note_index} repeat {r.repeat}"
        if not 0 <= r.note_index < notes.get(r.case_id, 0):
            raise ValueError(f"{path}: {where} is for no gold note")
        if (r.case_id, r.note_index, r.repeat) in seen:
            raise ValueError(
                f"{path}: {r.case_id} note {r.note_index} repeat {r.repeat} is drafted twice"
            )
        seen.add((r.case_id, r.note_index, r.repeat))


def _gold_phrases(cases: Sequence[GoldCase], records: Sequence[DraftRecord]) -> int:
    """The gold phrases of the notes these records drafted: the facts `labelled_phrases` emits."""
    notes = {(r.case_id, r.note_index) for r in records}
    return sum(1 for c in cases for f in c.facts if (c.id, f.note_index) in notes)


def _check_matches(gold: Sequence[LabelledPhrase], run: ClaudeRun, *files: Path) -> None:
    """Refuse a run whose cases or phrases are not the gold's (an old run, or other cases)."""
    gold_keys = {(p.case_id, p.quote) for p in gold}
    gold_cases = {p.case_id for p in gold}
    planned = gold_cases if run.planned_cases is None else run.planned_cases
    keys = [(p.case_id, p.quote) for p in run.phrases]
    if (
        not planned <= gold_cases
        or len(set(keys)) != len(keys)
        or any(key not in gold_keys or key[0] not in planned for key in keys)
    ):
        named = "".join(f"{file}: " for file in files)
        raise ValueError(named + MISMATCH)


def claude_scores(gold: Sequence[LabelledPhrase], run: ClaudeRun) -> Scores | None:
    """Claude's scores on the phrases its drafts labelled: no classifier needed. None when
    nothing was labelled."""
    _check_matches(gold, run)
    return _claude_scores(gold, run)


def _claude_scores(gold: Sequence[LabelledPhrase], run: ClaudeRun) -> Scores | None:
    """`claude_scores` for a run already checked against the gold."""
    if not run.phrases:
        return None
    gold_by_key = {(p.case_id, p.quote): p for p in gold}
    truth: list[Section] = [gold_by_key[(p.case_id, p.quote)].section for p in run.phrases]
    return scores(truth, [p.section for p in run.phrases])


def compare(
    gold: Sequence[LabelledPhrase], run: ClaudeRun, never_saw_the_case: Sequence[Prediction]
) -> ClaudeComparison:
    """Claude and the classifier scored on the phrases Claude labelled.

    `never_saw_the_case` holds the classifier's prediction for every gold phrase, each made by a
    model that never trained on that phrase's case. Coverage counts every gold phrase of the
    planned cases, so a phrase no draft line quoted still counts. Cost and time divide by the gold
    phrases of the notes they were measured on.
    """
    _check_matches(gold, run)
    gold_by_key = {(p.case_id, p.quote): p for p in gold}
    gold_cases = {p.case_id for p in gold}
    planned = gold_cases if run.planned_cases is None else run.planned_cases
    keys = [(p.case_id, p.quote) for p in run.phrases]
    predictions = {(p.case_id, p.quote): p for p in never_saw_the_case}
    if any(key not in predictions for key in gold_by_key):
        raise ValueError("the classifier has no prediction for some gold phrase")

    gold_phrases = sum(1 for p in gold if p.case_id in planned)
    classifier: Scores | None = None
    if run.phrases:
        truth: list[Section] = [gold_by_key[key].section for key in keys]
        classifier = scores(truth, [predictions[key].predicted for key in keys])
    cost = None
    time_ms = None
    if run.cost_usd is not None and run.costed_phrases:
        cost = run.cost_usd / run.costed_phrases * 1000  # a draft's labels come with the note
    if run.median_latency_ms is not None and run.timed_phrases:
        time_ms = run.median_latency_ms * run.timed_notes / run.timed_phrases * 1000  # one by one
    return ClaudeComparison(
        run_id=run.run_id,
        model=run.model,
        results_read=run.results_read,
        gold_phrases=gold_phrases,
        labelled=len(run.phrases),
        claude=_claude_scores(gold, run),
        classifier=classifier,
        claude_cost_per_1000_usd=cost,
        claude_ms_per_1000=time_ms,
    )
