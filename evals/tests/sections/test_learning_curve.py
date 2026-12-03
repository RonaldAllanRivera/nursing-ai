"""The learning curve: more training cases, same folds, nested subsets of whole cases."""

from collections.abc import Sequence
from itertools import pairwise

import pytest
from nursing_evals.cases import LabelledPhrase, Section
from nursing_evals.sections import evaluate
from nursing_evals.sections.dataset import SEED, Prediction
from nursing_evals.sections.evaluate import (
    LEARNING_FRACTIONS,
    STILL_CLIMBING,
    CurvePoint,
    learning_curve,
    still_climbing,
)
from nursing_evals.sections.models import ModelName

_ROWS: list[tuple[str, Section]] = [
    ("BP 120/80, PR 80", "D"),
    ("paracetamol given", "A"),
    ("pain relieved after meds", "R"),
]


def _cases(count: int) -> list[LabelledPhrase]:
    return [
        LabelledPhrase(case_id=f"case{i:02d}", quote=f"{quote} #{i}", section=section)
        for i in range(count)
        for quote, section in _ROWS
    ]


def _point(f1: float) -> CurvePoint:
    return CurvePoint(fraction=1.0, train_cases=1.0, train_phrases=3.0, macro_f1=f1)


def test_learning_curve_subsets_are_nested_and_whole_cases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    phrases = _cases(10)
    by_case: dict[str, set[str]] = {}
    for phrase in phrases:
        by_case.setdefault(phrase.case_id, set()).add(phrase.quote)
    trains: list[list[LabelledPhrase]] = []
    real = evaluate.fit_predict

    def spy(
        name: ModelName,
        train: Sequence[LabelledPhrase],
        test: Sequence[LabelledPhrase],
        seed: int = SEED,
    ) -> list[Prediction]:
        trains.append(list(train))
        return real(name, train, test, seed)

    monkeypatch.setattr(evaluate, "fit_predict", spy)

    curve = learning_curve(phrases, n_splits=5)

    n_fractions = len(LEARNING_FRACTIONS)
    assert [point.fraction for point in curve] == list(LEARNING_FRACTIONS)
    assert len(trains) == 5 * n_fractions
    for fold in range(5):
        chunk = trains[fold * n_fractions : (fold + 1) * n_fractions]
        case_sets = [{p.case_id for p in train} for train in chunk]
        # 8 training cases per fold: round(0.25*8)=2, 4, 6, 8
        assert [len(s) for s in case_sets] == [2, 4, 6, 8]
        for smaller, larger in pairwise(case_sets):
            assert smaller < larger
        for train, cases in zip(chunk, case_sets, strict=True):
            # every kept case brings all of its phrases, none of another case's
            assert {p.quote for p in train} == {q for c in cases for q in by_case[c]}
    assert curve[0].train_cases == 2.0
    assert curve[-1].train_cases == 8.0
    assert curve[-1].train_phrases == 24.0


def test_learning_curve_is_deterministic() -> None:
    phrases = _cases(10)

    assert learning_curve(phrases, seed=5) == learning_curve(phrases, seed=5)


def test_learning_curve_keeps_at_least_one_case() -> None:
    curve = learning_curve(_cases(5), n_splits=5, fractions=(0.01, 1.0))

    assert curve[0].train_cases == 1.0


def test_still_climbing_threshold() -> None:
    assert still_climbing([_point(0.50), _point(0.50 + STILL_CLIMBING)])
    assert not still_climbing([_point(0.50), _point(0.50 + STILL_CLIMBING - 0.005)])
    assert not still_climbing([_point(0.60), _point(0.50)])
    assert not still_climbing([_point(0.50)])
