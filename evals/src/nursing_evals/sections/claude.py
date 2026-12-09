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
from nursing_evals.results import load_results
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
    drafts: int  # repeat-1 drafts that were generated
    cost_usd: Decimal | None
    median_latency_ms: float | None


class ClaudeComparison(DomainModel):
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
                drafts=0,
                cost_usd=None,
                median_latency_ms=None,
            )
            _check_matches(labelled_phrases(cases), export_only)
            return export_only
    try:
        run = load_results(results)
    except (OSError, ValueError) as error:
        raise ValueError(f"{results}: {error}") from error
    # The labels are repeat 1's, so the cost and time are too.
    generations = [r.generation for r in run.records if r.repeat == 1 and r.generation is not None]
    drafting = [
        g.latency_ms for g in generations if not g.batch and g.provider == "anthropic"
    ]  # a batch answer's time is queue time
    read = ClaudeRun(
        run_id=run.run_id,
        model=run.config.model,
        phrases=read_export(export) if export is not None else export_sections(run, cases),
        planned_cases=frozenset(run.config.case_ids) or None,
        results_read=True,
        drafts=len(generations),
        cost_usd=sum((g.cost_usd for g in generations), Decimal(0)) if generations else None,
        median_latency_ms=float(statistics.median(drafting)) if drafting else None,
    )
    _check_matches(labelled_phrases(cases), read)
    return read


def _check_matches(gold: Sequence[LabelledPhrase], run: ClaudeRun) -> None:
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
        raise ValueError(MISMATCH)


def compare(
    gold: Sequence[LabelledPhrase], run: ClaudeRun, never_saw_the_case: Sequence[Prediction]
) -> ClaudeComparison:
    """Claude and the classifier scored on the phrases Claude labelled.

    `never_saw_the_case` holds the classifier's prediction for every gold phrase, each made by a
    model that never trained on that phrase's case. The denominator for cost and time is every
    gold phrase of the planned cases, so a phrase no draft line quoted still counts.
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
    claude: Scores | None = None
    classifier: Scores | None = None
    if run.phrases:
        truth: list[Section] = [gold_by_key[key].section for key in keys]
        claude = scores(truth, [p.section for p in run.phrases])
        classifier = scores(truth, [predictions[key].predicted for key in keys])
    cost = None
    time_ms = None
    if gold_phrases:
        if run.cost_usd is not None:
            cost = run.cost_usd / gold_phrases * 1000  # a draft's labels come with the note
        if run.median_latency_ms is not None:
            time_ms = run.median_latency_ms * run.drafts / gold_phrases * 1000  # one after another
    return ClaudeComparison(
        run_id=run.run_id,
        model=run.model,
        results_read=run.results_read,
        gold_phrases=gold_phrases,
        labelled=len(run.phrases),
        claude=claude,
        classifier=classifier,
        claude_cost_per_1000_usd=cost,
        claude_ms_per_1000=time_ms,
    )
