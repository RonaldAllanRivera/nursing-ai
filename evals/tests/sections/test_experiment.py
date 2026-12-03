"""The whole experiment on the real gold phrases, run once and shared by these tests."""

from decimal import Decimal
from pathlib import Path

import pytest
from nursing_evals.cases import LabelledPhrase
from nursing_evals.sections.claude import ClaudeRun, read_export
from nursing_evals.sections.dataset import SEED, load_phrases
from nursing_evals.sections.evaluate import SectionsResult, run_experiment
from nursing_evals.sections.models import MAIN_MODEL, MODEL_NAMES
from nursing_evals.sections.split import N_FOLDS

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
        drafts=3,
        cost_usd=Decimal("0.35"),
        median_latency_ms=2000.0,
    )


@pytest.fixture(scope="module")
def experiment(phrases: list[LabelledPhrase], claude: ClaudeRun) -> SectionsResult:
    return run_experiment(phrases, SEED, claude)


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
    comparison = experiment.claude
    assert comparison is not None
    assert comparison.run_id == "run-1"
    assert comparison.labelled == len(claude.phrases)
    assert comparison.gold_phrases == sum(1 for p in phrases if p.case_id in PLANNED)
    assert comparison.claude is not None
    assert comparison.classifier is not None
    assert comparison.classifier.phrases == comparison.claude.phrases == len(claude.phrases)


def test_experiment_is_deterministic_apart_from_timing(
    experiment: SectionsResult, phrases: list[LabelledPhrase], claude: ClaudeRun
) -> None:
    again = run_experiment(phrases, SEED, claude)
    assert again.timing is not experiment.timing
    assert again.model_copy(update={"timing": experiment.timing}) == experiment


def test_without_claude_the_result_has_no_comparison() -> None:
    # Eight cases of three phrases each: few cases, so the folds shrink to the development cases.
    rows: list[tuple[str, str]] = [
        ("BP 120/80, PR 80", "D"),
        ("paracetamol given", "A"),
        ("pain relieved after meds", "R"),
    ]
    small = [
        LabelledPhrase(case_id=f"GC-{i:02d}", quote=f"{quote} #{i}", section=section)  # pyright: ignore[reportArgumentType]
        for i in range(1, 9)
        for quote, section in rows
    ]
    result = run_experiment(small)
    assert result.claude is None
    assert result.folds == min(N_FOLDS, len(result.split.development))
    assert result.cases == 8
