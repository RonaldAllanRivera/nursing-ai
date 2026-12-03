"""Predictions on phrases the model has not seen: never by a model that saw the phrase's case."""

from collections.abc import Sequence

from nursing_evals.cases import LabelledPhrase
from nursing_evals.sections.dataset import SEED, Prediction
from nursing_evals.sections.models import ModelName, make_model
from nursing_evals.sections.split import N_FOLDS, group_folds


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
