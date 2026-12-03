"""Predictions on phrases the model has not seen: never by a model that saw the phrase's case."""

import random
from collections.abc import Sequence
from typing import Final

from nursing_core.domain import DomainModel

from nursing_evals.cases import LabelledPhrase
from nursing_evals.sections.dataset import SEED, Prediction
from nursing_evals.sections.metrics import scores
from nursing_evals.sections.models import MAIN_MODEL, ModelName, make_model
from nursing_evals.sections.split import N_FOLDS, group_folds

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
