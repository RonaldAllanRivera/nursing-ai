"""The whole experiment on the real gold phrases, run once and shared by these tests."""

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

import pytest
from nursing_evals.cases import LabelledPhrase
from nursing_evals.sections import evaluate
from nursing_evals.sections.claude import ClaudeRun, read_export
from nursing_evals.sections.dataset import SEED, Prediction, load_phrases
from nursing_evals.sections.evaluate import SectionsResult, fit_predict, out_of_fold, run_experiment
from nursing_evals.sections.metrics import scores
from nursing_evals.sections.models import MAIN_MODEL, MODEL_NAMES, ModelName
from nursing_evals.sections.split import N_FOLDS, hold_out

FIXTURE = Path(__file__).parent / "fixtures" / "claude-run.sections.json"
PLANNED = frozenset({"GC-01", "GC-02", "GC-03"})


@pytest.fixture(scope="module")
def phrases() -> list[LabelledPhrase]:
    return load_phrases()


@pytest.fixture(scope="module")
def claude() -> ClaudeRun:
    return ClaudeRun(
        run_id="run-1",
        model="claude-opus-5-5",
        phrases=read_export(FIXTURE),
        planned_cases=PLANNED,
        results_read=True,
        cost_usd=Decimal("0.35"),
        costed_phrases=15,
        median_latency_ms=2000.0,
        timed_notes=2,
        timed_phrases=11,
    )


@pytest.fixture(scope="module")
def experiment(phrases: list[LabelledPhrase], claude: ClaudeRun) -> SectionsResult:
    return run_experiment(phrases, SEED, [claude])


def test_experiment_scores_every_model_and_holds_out_whole_cases(
    experiment: SectionsResult, phrases: list[LabelledPhrase]
) -> None:
    result = experiment
    assert [m.name for m in result.models] == list(MODEL_NAMES)
    assert result.seed == SEED
    assert result.cases == len({p.case_id for p in phrases})
    assert result.phrases == len(phrases)
    assert sum(result.per_section.values()) == len(phrases)
    for section in ("D", "A", "R"):
        assert result.per_section[section] == sum(1 for p in phrases if p.section == section)

    development = set(result.split.development)
    held_out = set(result.split.held_out)
    assert held_out
    assert not development & held_out
    assert development | held_out == {p.case_id for p in phrases}
    held_phrases = sum(1 for p in phrases if p.case_id in held_out)
    assert result.folds == min(N_FOLDS, len(development))

    for model in result.models:
        assert model.cross_validated.phrases == len(phrases) - held_phrases
        assert model.held_out.phrases == held_phrases
        low, high = model.cross_validated_interval.low, model.cross_validated_interval.high
        assert 0 <= low <= high <= 1
        low, high = model.held_out_interval.low, model.held_out_interval.high
        assert 0 <= low <= high <= 1

    by_name = {m.name: m for m in result.models}
    assert (
        by_name[MAIN_MODEL].cross_validated.macro_f1 > by_name["majority"].cross_validated.macro_f1
    )

    assert len(result.worst) <= 10
    assert all(p.predicted != p.truth for p in result.worst)
    assert all(p.case_id in development for p in result.worst)  # development out-of-fold only
    assert result.learning_curve
    assert result.timing.phrases_trained == len(phrases) - held_phrases
    assert result.timing.train_seconds >= 0
    assert result.timing.predict_ms_per_1000 >= 0


def test_the_claude_comparison_covers_every_phrase_the_run_labelled(
    experiment: SectionsResult, phrases: list[LabelledPhrase], claude: ClaudeRun
) -> None:
    assert len(experiment.claude) == 1
    comparison = experiment.claude[0]
    assert comparison.run_id == "run-1"
    assert comparison.labelled == len(claude.phrases)
    assert comparison.gold_phrases == sum(1 for p in phrases if p.case_id in PLANNED)
    assert comparison.claude is not None
    assert comparison.classifier is not None
    assert comparison.classifier.phrases == comparison.claude.phrases == len(claude.phrases)


def test_experiment_is_deterministic_apart_from_timing(
    experiment: SectionsResult, phrases: list[LabelledPhrase], claude: ClaudeRun
) -> None:
    again = run_experiment(phrases, SEED, [claude])
    assert again.timing is not experiment.timing
    assert again.model_copy(update={"timing": experiment.timing}) == experiment


def test_without_claude_the_result_has_no_comparison() -> None:
    # Four cases of three phrases each: one is held out, so three development cases are left and
    # the folds shrink from five to three.
    rows: list[tuple[str, str]] = [
        ("BP 120/80, PR 80", "D"),
        ("paracetamol given", "A"),
        ("pain relieved after meds", "R"),
    ]
    small = [
        LabelledPhrase(case_id=f"GC-{i:02d}", quote=f"{quote} #{i}", section=section)  # pyright: ignore[reportArgumentType]
        for i in range(1, 5)
        for quote, section in rows
    ]
    result = run_experiment(small)
    assert result.claude == []
    assert len(result.split.development) == 3
    assert result.folds == 3
    assert result.cases == 4


@dataclass
class Audited:
    """One experiment run with every training call recorded as (train cases, test cases)."""

    result: SectionsResult
    calls: list[tuple[frozenset[str], frozenset[str]]]
    development: list[LabelledPhrase]
    held_out: list[LabelledPhrase]
    claude: ClaudeRun


@pytest.fixture(scope="module")
def audited(phrases: list[LabelledPhrase]) -> Audited:
    split = hold_out(phrases, SEED)
    held_cases = set(split.held_out)
    development = [p for p in phrases if p.case_id not in held_cases]
    held_out = [p for p in phrases if p.case_id in held_cases]
    # Claude labels every phrase of one development case and one held-out case, both right
    # except the first phrase of each, so the two sides have something to disagree on.
    labelled_cases = {development[0].case_id, held_out[0].case_id}
    chosen = [p for p in phrases if p.case_id in labelled_cases]
    wrong = {(c, next(p for p in chosen if p.case_id == c).quote) for c in labelled_cases}
    labels = [
        p.model_copy(update={"section": "D" if p.section != "D" else "A"})
        if (p.case_id, p.quote) in wrong
        else p
        for p in chosen
    ]
    claude = ClaudeRun(
        run_id="run-1",
        model="claude-opus-5-5",
        phrases=labels,
        planned_cases=frozenset(labelled_cases),
        results_read=True,
        cost_usd=None,
        costed_phrases=0,
        median_latency_ms=None,
        timed_notes=0,
        timed_phrases=0,
    )
    calls: list[tuple[frozenset[str], frozenset[str]]] = []

    def spy(
        name: ModelName,
        train: Sequence[LabelledPhrase],
        test: Sequence[LabelledPhrase],
        seed: int = SEED,
    ) -> list[Prediction]:
        calls.append((frozenset(p.case_id for p in train), frozenset(p.case_id for p in test)))
        return fit_predict(name, train, test, seed)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(evaluate, "fit_predict", spy)
        result = run_experiment(phrases, SEED, [claude])
    return Audited(result, calls, development, held_out, claude)


def test_no_model_trains_on_a_case_it_is_scored_on_or_on_a_held_out_case(
    audited: Audited,
) -> None:
    held_cases = {p.case_id for p in audited.held_out}
    assert audited.calls
    for train, test in audited.calls:
        assert not train & test
        assert not train & held_cases


def test_the_last_learning_curve_point_is_the_cross_validated_run(audited: Audited) -> None:
    main = next(m for m in audited.result.models if m.name == MAIN_MODEL)
    assert audited.result.learning_curve[-1].macro_f1 == main.cross_validated.macro_f1


def test_claudes_comparison_uses_predictions_by_models_that_never_saw_the_case(
    audited: Audited,
) -> None:
    folds = audited.result.folds
    never_saw = [
        *out_of_fold(MAIN_MODEL, audited.development, folds, SEED),
        *fit_predict(MAIN_MODEL, audited.development, audited.held_out, SEED),
    ]
    by_key = {(p.case_id, p.quote): p for p in never_saw}
    keys = [(p.case_id, p.quote) for p in audited.claude.phrases]
    assert {key[0] for key in keys} & {p.case_id for p in audited.held_out}  # a held-out phrase
    comparison = audited.result.claude[0]
    assert comparison.classifier == scores(
        [by_key[key].truth for key in keys], [by_key[key].predicted for key in keys]
    )


def test_every_claude_run_is_compared_on_the_same_never_saw_it_predictions(
    phrases: list[LabelledPhrase], claude: ClaudeRun
) -> None:
    other = claude.model_copy(update={"run_id": "run-2", "model": "claude-haiku-5-5"})
    result = run_experiment(phrases, SEED, [claude, other])
    assert [c.run_id for c in result.claude] == ["run-1", "run-2"]
    assert result.claude[0].classifier == result.claude[1].classifier
