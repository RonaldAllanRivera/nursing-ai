"""Reciprocal rank fusion: the properties that make the merge trustworthy."""

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from nursing_core.glossary.fusion import fuse

IDS = [f"G{n:03d}" for n in range(1, 13)]
LEG_NAMES = ["exact", "trigram", "vector"]


@st.composite
def rankings(draw: st.DrawFn) -> dict[str, list[str]]:
    return {
        name: draw(st.lists(st.sampled_from(IDS), unique=True, max_size=len(IDS)))
        for name in LEG_NAMES
    }


@settings(deadline=None, derandomize=True)
@given(rankings(), st.permutations(LEG_NAMES))
def test_fusion_ignores_the_order_of_the_legs(
    ranks: dict[str, list[str]], order: list[str]
) -> None:
    shuffled = {name: ranks[name] for name in order}
    assert fuse(ranks) == fuse(shuffled)


@settings(deadline=None, derandomize=True)
@given(st.lists(st.sampled_from(IDS), unique=True, min_size=2, max_size=len(IDS)))
def test_first_everywhere_is_first_fused(others: list[str]) -> None:
    winner, rest = others[0], others[1:]
    ranks = {
        "exact": [winner, *rest],
        "trigram": [winner, *reversed(rest)],
        "vector": [winner, *rest[1:], *rest[:1]],
    }
    assert fuse(ranks)[0][0] == winner


@settings(deadline=None, derandomize=True)
@given(rankings())
def test_fused_scores_positive_and_sorted(ranks: dict[str, list[str]]) -> None:
    fused = fuse(ranks)
    scores = [score for _, score in fused]
    assert all(score > 0 for score in scores)
    assert scores == sorted(scores, reverse=True)
    assert {entry for entry, _ in fused} == {e for leg in ranks.values() for e in leg}


def test_the_score_is_the_sum_of_one_over_k_plus_rank() -> None:
    fused = dict(fuse({"exact": ["G001", "G002"], "vector": ["G002"]}, k=60))
    assert fused["G001"] == pytest.approx(1 / 61)
    assert fused["G002"] == pytest.approx(1 / 62 + 1 / 61)


def test_ties_break_by_entry_id() -> None:
    assert [e for e, _ in fuse({"exact": ["G005"], "vector": ["G002"]})] == ["G002", "G005"]
