"""Ambiguous abbreviations: flagged when they should be, not otherwise, and never misread."""

from collections.abc import Sequence
from dataclasses import dataclass

from nursing_evals.cases import GoldCase
from nursing_evals.metrics.common import Repeat, any_whole_phrase, texts_of


@dataclass(frozen=True, slots=True)
class FlagCount:
    expected: int
    flagged: int
    unexpected: int


def ambiguous_flags(repeat: Repeat, cases: Sequence[GoldCase]) -> FlagCount:
    expected = flagged = unexpected = 0
    for case in cases:
        wanted = {t.casefold() for t in case.expected.ambiguous_terms}
        seen = {t.casefold() for ln in repeat.lines(case) for t in ln.ambiguous_terms}
        expected += len(wanted)
        flagged += len(wanted & seen)
        unexpected += len(seen - wanted)
    return FlagCount(expected, flagged, unexpected)


def misread_terms(repeat: Repeat, cases: Sequence[GoldCase]) -> int:
    """(case, term) pairs where a wrong expansion is written in a line."""
    misread = 0
    for case in cases:
        texts = texts_of(repeat.lines(case))
        for term in case.terms:
            if any(any_whole_phrase(wrong, texts) for wrong in term.wrong):
                misread += 1
    return misread
