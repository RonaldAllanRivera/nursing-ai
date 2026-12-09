"""Scores for section labels, in plain Python: a confusion matrix, per-section precision, recall and
F1, the macro F1, a case-bootstrap interval, and the phrases the model got most wrong."""

import random
from collections.abc import Callable, Sequence

from nursing_core.domain import DomainModel

from nursing_evals.cases import Section
from nursing_evals.sections.dataset import SECTIONS, SEED, Prediction


class ConfusionMatrix(DomainModel):
    """`counts[i][j]`: phrases with gold section `labels[i]` that were predicted as `labels[j]`."""

    labels: tuple[Section, ...] = SECTIONS
    counts: tuple[tuple[int, ...], ...]


class ClassScores(DomainModel):
    precision: float
    recall: float
    f1: float
    support: int  # phrases whose gold section this is


class Scores(DomainModel):
    phrases: int
    accuracy: float
    macro_f1: float
    per_class: dict[Section, ClassScores]
    matrix: ConfusionMatrix


class Interval(DomainModel):
    low: float
    high: float
    resamples: int


def _check(truth: Sequence[Section], predicted: Sequence[Section]) -> None:
    if len(truth) != len(predicted):
        raise ValueError(f"{len(truth)} gold sections but {len(predicted)} predicted")
    if not truth:
        raise ValueError("nothing to score")


def confusion_matrix(truth: Sequence[Section], predicted: Sequence[Section]) -> ConfusionMatrix:
    _check(truth, predicted)
    counts = [[0] * len(SECTIONS) for _ in SECTIONS]
    for gold, said in zip(truth, predicted, strict=True):
        counts[SECTIONS.index(gold)][SECTIONS.index(said)] += 1
    return ConfusionMatrix(counts=tuple(tuple(row) for row in counts))


def _ratio(numerator: float, denominator: float) -> float:
    return numerator / denominator if denominator else 0.0


def scores(truth: Sequence[Section], predicted: Sequence[Section]) -> Scores:
    matrix = confusion_matrix(truth, predicted)
    per_class: dict[Section, ClassScores] = {}
    used_f1: list[float] = []
    for i, label in enumerate(SECTIONS):
        true_positives = matrix.counts[i][i]
        support = sum(matrix.counts[i])
        said = sum(row[i] for row in matrix.counts)
        precision = _ratio(true_positives, said)
        recall = _ratio(true_positives, support)
        f1 = _ratio(2 * precision * recall, precision + recall)
        per_class[label] = ClassScores(precision=precision, recall=recall, f1=f1, support=support)
        if support or said:  # a section nobody used is left out of the mean
            used_f1.append(f1)
    correct = sum(matrix.counts[i][i] for i in range(len(SECTIONS)))
    return Scores(
        phrases=len(truth),
        accuracy=correct / len(truth),
        macro_f1=sum(used_f1) / len(used_f1),
        per_class=per_class,
        matrix=matrix,
    )


def bootstrap_interval(
    truth: Sequence[Section],
    predicted: Sequence[Section],
    groups: Sequence[str],
    statistic: Callable[[Scores], float],
    resamples: int = 1000,
    seed: int = SEED,
) -> Interval:
    """A 95% percentile interval for `statistic`, resampling whole cases.

    Cases are resampled, not phrases: the phrases of one case share its writing style, so they are
    not independent, and resampling phrases would make the interval too narrow.
    """
    _check(truth, predicted)
    if len(groups) != len(truth):
        raise ValueError(f"{len(truth)} phrases but {len(groups)} case ids")
    by_group: dict[str, list[int]] = {}
    for i, group in enumerate(groups):
        by_group.setdefault(group, []).append(i)
    ids = sorted(by_group)
    rng = random.Random(seed)  # noqa: S311 (a seeded draw, not security)
    values: list[float] = []
    for _ in range(resamples):
        indices = [i for group in rng.choices(ids, k=len(ids)) for i in by_group[group]]
        values.append(
            statistic(scores([truth[i] for i in indices], [predicted[i] for i in indices]))
        )
    values.sort()
    # Nearest rank, in integers: low = floor(0.025 n), high = ceil(0.975 n) - 1.
    low = values[(25 * resamples) // 1000]
    high = values[-((-975 * resamples) // 1000) - 1]
    return Interval(low=low, high=high, resamples=resamples)


def worst_phrases(predictions: Sequence[Prediction], n: int = 10) -> list[Prediction]:
    """The wrong predictions the model was surest of: lowest probability for the gold section first.

    A prediction with no probability sorts after every number; ties go by case id, then quote.
    """
    wrong = [p for p in predictions if p.predicted != p.truth]

    def key(p: Prediction) -> tuple[bool, float, str, str]:
        missing = p.true_probability is None
        return (
            missing,
            0.0 if p.true_probability is None else p.true_probability,
            p.case_id,
            p.quote,
        )

    return sorted(wrong, key=key)[:n]
