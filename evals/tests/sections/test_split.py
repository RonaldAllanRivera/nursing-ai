"""The case-grouped split: a case is never on both sides, and the seed decides the draw."""

import random

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from nursing_evals.sections.dataset import SECTIONS, load_phrases
from nursing_evals.sections.split import HELD_OUT_FRACTION, Fold, group_folds, hold_out


@st.composite
def _grouped(draw: st.DrawFn) -> tuple[list[str], int, int]:
    labels = draw(st.lists(st.text(min_size=1, max_size=4), min_size=2, max_size=8, unique=True))
    counts = [draw(st.integers(min_value=1, max_value=6)) for _ in labels]
    groups = [label for label, n in zip(labels, counts, strict=True) for _ in range(n)]
    random.Random(draw(st.integers(0, 10_000))).shuffle(groups)  # noqa: S311 (test data)
    n_splits = draw(st.integers(min_value=2, max_value=len(labels)))
    seed = draw(st.integers(min_value=0, max_value=10_000))
    return groups, n_splits, seed


@given(_grouped())
@settings(max_examples=50, deadline=None)
def test_no_case_in_two_folds(drawn: tuple[list[str], int, int]) -> None:
    groups, n_splits, seed = drawn
    folds = group_folds(groups, n_splits, seed)
    everything = set(range(len(groups)))
    assert len(folds) == n_splits
    tests = [set(fold.test) for fold in folds]
    assert sorted(i for t in tests for i in t) == sorted(everything)  # each index in one test only
    for fold, test in zip(folds, tests, strict=True):
        assert set(fold.train).isdisjoint(test)
        assert set(fold.train) | test == everything
        assert list(fold.train) == sorted(fold.train)
        assert list(fold.test) == sorted(fold.test)
    for label in set(groups):
        indices = {i for i, g in enumerate(groups) if g == label}
        assert sum(indices <= test for test in tests) == 1, label


def _assignment(folds: list[Fold]) -> list[tuple[int, ...]]:
    return [fold.test for fold in folds]


def test_same_seed_same_folds() -> None:
    groups = [f"c{i % 7}" for i in range(40)]
    assert group_folds(groups, 3, seed=5) == group_folds(groups, 3, seed=5)
    phrases = load_phrases()
    assert hold_out(phrases, seed=5) == hold_out(phrases, seed=5)
    assert len({tuple(_assignment(group_folds(groups, 3, seed=s))) for s in range(10)}) >= 2


def test_held_out_cases_are_whole_and_never_in_development() -> None:
    phrases = load_phrases()
    split = hold_out(phrases)
    case_ids = {p.case_id for p in phrases}
    assert set(split.development).isdisjoint(split.held_out)
    assert set(split.development) | set(split.held_out) == case_ids
    assert list(split.development) == sorted(split.development)
    assert list(split.held_out) == sorted(split.held_out)
    assert len(split.held_out) == round(HELD_OUT_FRACTION * len(case_ids))
    for side in (split.held_out, split.development):
        assert {p.section for p in phrases if p.case_id in side} == set(SECTIONS)


def test_group_folds_refuses_too_many_or_too_few_splits() -> None:
    groups = ["a", "a", "b", "c"]
    with pytest.raises(ValueError, match="at least 2"):
        group_folds(groups, 1)
    with pytest.raises(ValueError, match="only 3 distinct"):
        group_folds(groups, 4)


def test_hold_out_refuses_one_case() -> None:
    one_case = [p for p in load_phrases() if p.case_id == "GC-01"]
    with pytest.raises(ValueError, match="at least 2 cases"):
        hold_out(one_case)
