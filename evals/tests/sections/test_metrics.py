"""Scores, the case bootstrap and the worst-phrase list, checked against numbers worked by hand."""

from collections.abc import Sequence
from typing import cast

import pytest
from nursing_evals.cases import Section
from nursing_evals.sections.dataset import Prediction
from nursing_evals.sections.metrics import (
    Scores,
    bootstrap_interval,
    confusion_matrix,
    scores,
    worst_phrases,
)
from sklearn.metrics import (  # pyright: ignore[reportMissingTypeStubs]
    f1_score,  # pyright: ignore[reportUnknownVariableType]
    precision_recall_fscore_support,  # pyright: ignore[reportUnknownVariableType]
)

# Ten phrases, worked by hand (rows: gold, columns: predicted, order D A R). Column sums
# (3, 4, 3) differ from row sums (4, 3, 3) so precision and recall differ and a swap shows.
#         D  A  R   support   predicted
#     D   3  1  0      4         3      D: P 3/3 = 1,   R 3/4,  F1 = 2*1*(3/4)/(1 + 3/4)     = 6/7
#     A   0  2  1      3         4      A: P 2/4 = 1/2, R 2/3,  F1 = 2*(1/2)*(2/3)/(1/2 + 2/3) = 4/7
#     R   0  1  2      3         3      R: P 2/3,       R 2/3,  F1 = 2/3
# accuracy = (3 + 2 + 2) / 10 = 0.7; macro F1 = (6/7 + 4/7 + 2/3) / 3 = 44/63 = 0.6984...
_TRUTH: list[Section] = ["D", "D", "D", "D", "A", "A", "A", "R", "R", "R"]
_PREDICTED: list[Section] = ["D", "D", "A", "D", "A", "A", "R", "R", "R", "A"]


def _sklearn_macro(truth: list[Section], predicted: list[Section]) -> float:
    return float(f1_score(truth, predicted, average="macro", zero_division=0))  # pyright: ignore[reportArgumentType]


def test_metrics_match_a_hand_worked_matrix() -> None:
    result = scores(_TRUTH, _PREDICTED)

    assert result.matrix.labels == ("D", "A", "R")
    assert result.matrix.counts == ((3, 1, 0), (0, 2, 1), (0, 1, 2))
    assert result.phrases == 10
    assert result.accuracy == pytest.approx(0.7)
    expected: dict[Section, tuple[float, float, float, int]] = {
        "D": (1.0, 3 / 4, 6 / 7, 4),
        "A": (1 / 2, 2 / 3, 4 / 7, 3),
        "R": (2 / 3, 2 / 3, 2 / 3, 3),
    }
    for label, (precision, recall, f1, support) in expected.items():
        assert result.per_class[label].precision == pytest.approx(precision), label
        assert result.per_class[label].recall == pytest.approx(recall), label
        assert result.per_class[label].f1 == pytest.approx(f1), label
        assert result.per_class[label].support == support, label
    assert result.macro_f1 == pytest.approx(44 / 63)


def test_metrics_agree_with_scikit_learn() -> None:
    result = scores(_TRUTH, _PREDICTED)

    columns = cast(
        "tuple[Sequence[float], Sequence[float], Sequence[float], Sequence[int]]",
        precision_recall_fscore_support(
            _TRUTH,
            _PREDICTED,
            labels=["D", "A", "R"],
            zero_division=0,  # pyright: ignore[reportArgumentType]
        ),
    )
    precision, recall, f1, support = columns
    for i, label in enumerate(result.matrix.labels):
        assert result.per_class[label].precision == pytest.approx(precision[i])
        assert result.per_class[label].recall == pytest.approx(recall[i])
        assert result.per_class[label].f1 == pytest.approx(f1[i])
        assert result.per_class[label].support == support[i]
    assert result.macro_f1 == pytest.approx(_sklearn_macro(_TRUTH, _PREDICTED))


def test_macro_f1_skips_a_section_nobody_used() -> None:
    # No R in the gold and none predicted: R is left out of the mean, as scikit-learn does.
    # D: TP 2, predicted 2, support 3 -> P 1, R 2/3, F1 0.8; A: TP 1, predicted 2, support 1 ->
    # P 1/2, R 1, F1 2/3. Macro = (0.8 + 2/3) / 2, not divided by three.
    truth: list[Section] = ["D", "D", "D", "A"]
    predicted: list[Section] = ["D", "D", "A", "A"]

    result = scores(truth, predicted)

    assert result.per_class["R"].f1 == 0.0
    assert result.per_class["R"].support == 0
    assert result.macro_f1 == pytest.approx((0.8 + 2 / 3) / 2)
    assert result.macro_f1 == pytest.approx(_sklearn_macro(truth, predicted))


def test_a_section_never_predicted_scores_zero_not_an_error() -> None:
    result = scores(["D", "A"], ["D", "D"])

    assert result.per_class["A"].precision == 0.0
    assert result.per_class["A"].recall == 0.0
    assert result.per_class["A"].f1 == 0.0


@pytest.mark.parametrize(
    ("truth", "predicted"),
    [(["D", "A"], ["D"]), ([], [])],
    ids=["different lengths", "empty"],
)
def test_scores_refuse_mismatched_lengths(truth: list[Section], predicted: list[Section]) -> None:
    with pytest.raises(ValueError, match=r"gold sections|nothing to score"):
        scores(truth, predicted)
    with pytest.raises(ValueError, match=r"gold sections|nothing to score"):
        confusion_matrix(truth, predicted)


# Six cases of three phrases; cases c1 and c4 each hold one mistake.
_GROUPS = [f"c{i}" for i in range(6) for _ in range(3)]
_FIXTURE_TRUTH: list[Section] = ["D", "A", "R"] * 6
_FIXTURE_PREDICTED: list[Section] = [
    "D" if i in (4, 14) else t for i, t in enumerate(_FIXTURE_TRUTH)
]


def _macro(result: Scores) -> float:
    return result.macro_f1


def test_bootstrap_interval_contains_the_point_estimate() -> None:
    point = scores(_FIXTURE_TRUTH, _FIXTURE_PREDICTED).macro_f1

    interval = bootstrap_interval(
        _FIXTURE_TRUTH, _FIXTURE_PREDICTED, _GROUPS, _macro, resamples=200, seed=7
    )

    assert interval.low <= point <= interval.high
    assert interval.low < interval.high
    assert interval.resamples == 200


def test_bootstrap_interval_of_perfect_predictions_is_one_point() -> None:
    interval = bootstrap_interval(
        _FIXTURE_TRUTH, _FIXTURE_TRUTH, _GROUPS, _macro, resamples=50, seed=7
    )

    assert (interval.low, interval.high) == (1.0, 1.0)


def test_bootstrap_interval_is_deterministic_per_seed() -> None:
    def run(seed: int) -> tuple[float, float]:
        interval = bootstrap_interval(
            _FIXTURE_TRUTH, _FIXTURE_PREDICTED, _GROUPS, _macro, resamples=100, seed=seed
        )
        return (interval.low, interval.high)

    assert run(3) == run(3)


def test_bootstrap_interval_refuses_groups_of_the_wrong_length() -> None:
    with pytest.raises(ValueError, match="case ids"):
        bootstrap_interval(["D", "A"], ["D", "A"], ["c1"], _macro, resamples=10)


def _prediction(
    case_id: str, quote: str, truth: Section, predicted: Section, probability: float | None
) -> Prediction:
    return Prediction(
        case_id=case_id,
        quote=quote,
        truth=truth,
        predicted=predicted,
        true_probability=probability,
    )


def test_worst_phrases_orders_by_the_gold_sections_probability() -> None:
    predictions: Sequence[Prediction] = [
        _prediction("c1", "right", "D", "D", 0.9),
        _prediction("c1", "wrong, no probability", "A", "D", None),
        _prediction("c2", "wrong, 0.30 b", "A", "R", 0.30),
        _prediction("c1", "wrong, 0.30 a", "R", "D", 0.30),
        _prediction("c3", "wrong, 0.05", "D", "R", 0.05),
    ]

    worst = worst_phrases(predictions)

    assert [p.quote for p in worst] == [
        "wrong, 0.05",
        "wrong, 0.30 a",
        "wrong, 0.30 b",
        "wrong, no probability",
    ]
    assert [p.quote for p in worst_phrases(predictions, n=2)] == [
        "wrong, 0.05",
        "wrong, 0.30 a",
    ]
