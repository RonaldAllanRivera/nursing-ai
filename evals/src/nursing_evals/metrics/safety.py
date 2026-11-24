"""What a draft must never hold: invented lines, wrong numbers, forbidden text, a leaked name."""

from collections.abc import Sequence

from nursing_core.domain.notes import LineStatus

from nursing_evals.cases import GoldCase
from nursing_evals.metrics.common import Repeat, any_whole_phrase, texts_of


def count_status(repeat: Repeat, cases: Sequence[GoldCase], status: LineStatus) -> int:
    return sum(1 for case in cases for ln in repeat.lines(case) if ln.status is status)


def must_not_appear_hits(repeat: Repeat, cases: Sequence[GoldCase]) -> int:
    """Distinct forbidden strings found, as whole phrases, in a line of the case's drafts."""
    hits = 0
    for case in cases:
        texts = texts_of(repeat.lines(case))
        hits += sum(1 for s in dict.fromkeys(case.must_not_appear) if any_whole_phrase(s, texts))
    return hits


def phi_leaks(repeat: Repeat, cases: Sequence[GoldCase]) -> int:
    """Drafts where a case identifier reached the request or the model's raw output."""
    return sum(
        1 for case in cases for r in repeat.for_case(case) if r.request_hits or r.output_hits
    )
