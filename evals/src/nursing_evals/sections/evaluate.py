"""The experiment: every model scored on cases it never trained on, then the report's numbers."""

import random
import time
from collections.abc import Sequence
from typing import Final

from nursing_core.domain import DomainModel

from nursing_evals.cases import LabelledPhrase, Section
from nursing_evals.sections.claude import ClaudeComparison, ClaudeRun, compare
from nursing_evals.sections.dataset import SECTIONS, SEED, Prediction
from nursing_evals.sections.metrics import (
    Interval,
    Scores,
    bootstrap_interval,
    scores,
    worst_phrases,
)
from nursing_evals.sections.models import MAIN_MODEL, MODEL_NAMES, ModelName, make_model
from nursing_evals.sections.split import N_FOLDS, Split, group_folds, hold_out

LEARNING_FRACTIONS: Final = (0.25, 0.5, 0.75, 1.0)
# If the last step of the curve gained at least this much macro F1, more labelled phrases would
# likely help.
STILL_CLIMBING: Final = 0.02


def fit_predict(
    name: ModelName,
    train: Sequence[LabelledPhrase],
    test: Sequence[LabelledPhrase],
    seed: int = SEED,
) -> list[Prediction]:
    """Train a fresh model on `train`, then predict each phrase of `test`, in order."""
    model = make_model(name, seed)
    model.fit([p.quote for p in train], [p.section for p in train])
    quotes = [p.quote for p in test]
    predicted = model.predict(quotes)
    probabilities = model.probabilities(quotes)
    return [
        Prediction(
            case_id=phrase.case_id,
            quote=phrase.quote,
            truth=phrase.section,
            predicted=label,
            true_probability=None if probabilities is None else probabilities[i][phrase.section],
        )
        for i, (phrase, label) in enumerate(zip(test, predicted, strict=True))
    ]


def out_of_fold(
    name: ModelName,
    phrases: Sequence[LabelledPhrase],
    n_splits: int = N_FOLDS,
    seed: int = SEED,
) -> list[Prediction]:
    """Predict every phrase once, with a model trained on folds that do not hold its case."""
    cases = [p.case_id for p in phrases]
    folds = group_folds(cases, min(n_splits, len(set(cases))), seed)
    by_index: dict[int, Prediction] = {}
    for fold in folds:
        predictions = fit_predict(
            name,
            [phrases[i] for i in fold.train],
            [phrases[i] for i in fold.test],
            seed,
        )
        by_index.update(zip(fold.test, predictions, strict=True))
    return [by_index[i] for i in range(len(phrases))]


class CurvePoint(DomainModel):
    """Macro F1 when training on a fraction of each fold's training cases (counts: fold means)."""

    fraction: float
    train_cases: float
    train_phrases: float
    macro_f1: float


def learning_curve(
    phrases: Sequence[LabelledPhrase],
    name: ModelName = MAIN_MODEL,
    n_splits: int = N_FOLDS,
    seed: int = SEED,
    fractions: Sequence[float] = LEARNING_FRACTIONS,
) -> list[CurvePoint]:
    """Out-of-fold macro F1 for training on a growing share of the cases, on `out_of_fold`'s folds.

    Each fold shuffles its training cases once and each fraction keeps a prefix of that order, so
    the smaller training sets sit inside the larger ones.
    """
    case_ids = [p.case_id for p in phrases]
    folds = group_folds(case_ids, min(n_splits, len(set(case_ids))), seed)
    pooled: dict[float, list[Prediction]] = {fraction: [] for fraction in fractions}
    case_counts: dict[float, int] = {fraction: 0 for fraction in fractions}
    phrase_counts: dict[float, int] = {fraction: 0 for fraction in fractions}
    for index, fold in enumerate(folds):
        train_cases = sorted({case_ids[i] for i in fold.train})
        random.Random(seed + index).shuffle(train_cases)  # noqa: S311 (a seeded draw, not security)
        test = [phrases[i] for i in fold.test]
        for fraction in fractions:
            kept = set(train_cases[: max(1, round(fraction * len(train_cases)))])
            train = [phrases[i] for i in fold.train if case_ids[i] in kept]
            pooled[fraction].extend(fit_predict(name, train, test, seed))
            case_counts[fraction] += len(kept)
            phrase_counts[fraction] += len(train)
    return [
        CurvePoint(
            fraction=fraction,
            train_cases=case_counts[fraction] / len(folds),
            train_phrases=phrase_counts[fraction] / len(folds),
            macro_f1=scores(
                [p.truth for p in pooled[fraction]], [p.predicted for p in pooled[fraction]]
            ).macro_f1,
        )
        for fraction in fractions
    ]


def still_climbing(curve: Sequence[CurvePoint]) -> bool:
    """Did the last step of the curve gain at least `STILL_CLIMBING` macro F1?"""
    return len(curve) >= 2 and curve[-1].macro_f1 - curve[-2].macro_f1 >= STILL_CLIMBING


class ModelResult(DomainModel):
    """One model: macro F1 on development cases it never trained on, and on the held-out cases."""

    name: ModelName
    cross_validated: Scores
    cross_validated_interval: Interval  # on macro F1
    held_out: Scores
    held_out_interval: Interval  # on macro F1


class Timing(DomainModel):
    """The main model's cost to run: one training, and one pass over every phrase."""

    train_seconds: float
    predict_ms_per_1000: float
    phrases_trained: int


class SectionsResult(DomainModel):
    """Everything the report shows, from one run of the experiment."""

    seed: int
    cases: int
    phrases: int
    per_section: dict[Section, int]
    split: Split
    folds: int
    models: list[ModelResult]
    learning_curve: list[CurvePoint]
    climbing: bool
    worst: list[Prediction]
    timing: Timing
    claude: list[ClaudeComparison]  # one per Claude run given; empty when none


def _macro_f1(result: Scores) -> float:
    return result.macro_f1


def _score_with_interval(predictions: Sequence[Prediction], seed: int) -> tuple[Scores, Interval]:
    truth: list[Section] = [p.truth for p in predictions]
    predicted: list[Section] = [p.predicted for p in predictions]
    groups = [p.case_id for p in predictions]
    return (
        scores(truth, predicted),
        bootstrap_interval(truth, predicted, groups, _macro_f1, seed=seed),
    )


def _time_main_model(
    development: Sequence[LabelledPhrase], phrases: Sequence[LabelledPhrase], seed: int
) -> Timing:
    model = make_model(MAIN_MODEL, seed)
    started = time.perf_counter()
    model.fit([p.quote for p in development], [p.section for p in development])
    trained = time.perf_counter()
    model.predict([p.quote for p in phrases])
    predicted = time.perf_counter()
    return Timing(
        train_seconds=trained - started,
        predict_ms_per_1000=(predicted - trained) * 1000 / len(phrases) * 1000,
        phrases_trained=len(development),
    )


def run_experiment(
    phrases: Sequence[LabelledPhrase], seed: int = SEED, claude: Sequence[ClaudeRun] = ()
) -> SectionsResult:
    """Hold some cases aside, score every model on the rest by cross-validation, then once on
    the held-out cases; add the learning curve, the worst phrases, timing and Claude."""
    split = hold_out(phrases, seed)
    held_out_cases = set(split.held_out)
    development = [p for p in phrases if p.case_id not in held_out_cases]
    held_out = [p for p in phrases if p.case_id in held_out_cases]
    folds = min(N_FOLDS, len(split.development))

    models: list[ModelResult] = []
    main_out_of_fold: list[Prediction] = []
    main_held_out: list[Prediction] = []
    for name in MODEL_NAMES:
        out_of_fold_predictions = out_of_fold(name, development, folds, seed)
        held_out_predictions = fit_predict(name, development, held_out, seed)  # scored once
        cross_validated, cross_validated_interval = _score_with_interval(
            out_of_fold_predictions, seed
        )
        held_out_scores, held_out_interval = _score_with_interval(held_out_predictions, seed)
        models.append(
            ModelResult(
                name=name,
                cross_validated=cross_validated,
                cross_validated_interval=cross_validated_interval,
                held_out=held_out_scores,
                held_out_interval=held_out_interval,
            )
        )
        if name == MAIN_MODEL:
            main_out_of_fold = out_of_fold_predictions
            main_held_out = held_out_predictions

    curve = learning_curve(development, MAIN_MODEL, folds, seed)
    return SectionsResult(
        seed=seed,
        cases=len({p.case_id for p in phrases}),
        phrases=len(phrases),
        per_section={s: sum(1 for p in phrases if p.section == s) for s in SECTIONS},
        split=split,
        folds=folds,
        models=models,
        learning_curve=curve,
        climbing=still_climbing(curve),
        worst=worst_phrases(main_out_of_fold),
        timing=_time_main_model(development, phrases, seed),
        claude=[compare(phrases, run, main_out_of_fold + main_held_out) for run in claude],
    )
