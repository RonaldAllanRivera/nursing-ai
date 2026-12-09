"""Case-grouped splits: phrases of one note never land on both sides of a train/test line.

Phrases from one case share patients, abbreviations and habits, so splitting by phrase would let
the model see a case's words in training and be scored on the same case's other words.
"""

import random
from collections.abc import Sequence
from typing import Final

from nursing_core.domain import DomainModel
from sklearn.model_selection import GroupKFold  # pyright: ignore[reportMissingTypeStubs]

from nursing_evals.cases import LabelledPhrase
from nursing_evals.sections.dataset import SEED

N_FOLDS: Final = 5
HELD_OUT_FRACTION: Final = 0.2
_MAX_ATTEMPTS: Final = 100


class Split(DomainModel):
    development: tuple[str, ...]  # case ids, sorted
    held_out: tuple[str, ...]  # case ids, sorted; never in development


class Fold(DomainModel):
    train: tuple[int, ...]  # indices into the sequence that was split, ascending
    test: tuple[int, ...]


def hold_out(
    phrases: Sequence[LabelledPhrase], seed: int = SEED, fraction: float = HELD_OUT_FRACTION
) -> Split:
    """Set whole cases aside for one final score. Both sides keep every section in the data."""
    case_ids = sorted({p.case_id for p in phrases})
    if len(case_ids) < 2:
        msg = "hold_out needs at least 2 cases to keep one on each side"
        raise ValueError(msg)
    count = min(max(1, round(fraction * len(case_ids))), len(case_ids) - 1)
    wanted = {p.section for p in phrases}
    for attempt in range(_MAX_ATTEMPTS):
        held_out = set(random.Random(seed + attempt).sample(case_ids, count))  # noqa: S311 (a seeded draw, not security)
        held_sections = {p.section for p in phrases if p.case_id in held_out}
        development_sections = {p.section for p in phrases if p.case_id not in held_out}
        if held_sections == wanted and development_sections == wanted:
            development = sorted(set(case_ids) - held_out)
            return Split(development=tuple(development), held_out=tuple(sorted(held_out)))
    msg = f"no held-out draw in {_MAX_ATTEMPTS} attempts had every section on both sides"
    raise ValueError(msg)


def group_folds(groups: Sequence[str], n_splits: int, seed: int = SEED) -> list[Fold]:
    """Shuffled folds where every group's indices fall in the same test set."""
    distinct = len(set(groups))
    if n_splits < 2:
        msg = f"n_splits must be at least 2, not {n_splits}"
        raise ValueError(msg)
    if n_splits > distinct:
        msg = f"n_splits is {n_splits} but there are only {distinct} distinct groups"
        raise ValueError(msg)
    indices = list(range(len(groups)))
    splitter = GroupKFold(n_splits=n_splits, shuffle=True, random_state=seed)
    return [
        Fold(
            train=tuple(int(i) for i in train),
            test=tuple(int(i) for i in test),
        )
        for train, test in splitter.split(indices, groups=list(groups))  # pyright: ignore[reportUnknownVariableType, reportUnknownMemberType]
    ]
