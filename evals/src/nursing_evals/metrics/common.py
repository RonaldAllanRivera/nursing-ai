"""What every metric shares: one repeat's drafts, a line's text, and the whole-phrase rule."""

import re
import statistics
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass

from nursing_core.domain.handoff import HandoffLine
from nursing_core.domain.notes import DraftLine
from nursing_core.pipeline.text import find_span, prepare

from nursing_evals.cases import GoldCase
from nursing_evals.results import DraftRecord


@dataclass(frozen=True, slots=True)
class Repeat:
    """The records of one repeat, found by case and note."""

    records: dict[tuple[str, int], DraftRecord]
    number: int  # 1-based, as in each record

    def get(self, case_id: str, note_index: int) -> DraftRecord | None:
        return self.records.get((case_id, note_index))

    def for_case(self, case: GoldCase) -> list[DraftRecord]:
        found = (self.get(case.id, i) for i in range(len(case.notes)))
        return [r for r in found if r is not None]

    def lines(self, case: GoldCase) -> list[DraftLine]:
        """Every line of every draft of the case. A failed draft has none."""
        return [ln for r in self.for_case(case) for ln in lines_of(r)]


def split_repeats(records: Sequence[DraftRecord]) -> list[Repeat]:
    by_number: dict[int, dict[tuple[str, int], DraftRecord]] = {}
    for record in records:
        by_number.setdefault(record.repeat, {})[(record.case_id, record.note_index)] = record
    return [Repeat(by_number[n], n) for n in sorted(by_number)]


def lines_of(record: DraftRecord | None) -> Iterator[DraftLine]:
    if record is not None and record.draft is not None:
        yield from record.draft.lines()


def whole_phrase(phrase: str, text: str) -> bool:
    """The phrase is in the text as whole words, ignoring case: "vomit" is not in "vomited"."""
    return re.search(rf"(?<!\w){re.escape(phrase)}(?!\w)", text, re.IGNORECASE) is not None


def any_whole_phrase(phrase: str, texts: Sequence[str]) -> bool:
    return any(whole_phrase(phrase, t) for t in texts)


def texts_of(lines: Sequence[DraftLine] | Sequence[HandoffLine]) -> list[str]:
    return [ln.text for ln in lines]


def mean(values: Sequence[float]) -> float | None:
    return sum(values) / len(values) if values else None


def mean_and_spread(
    per_repeat: Sequence[Mapping[str, float | None]],
) -> tuple[dict[str, float | None], dict[str, float]]:
    """Each measure's mean over the repeats that could measure it, and its sample standard
    deviation (0.0 for one repeat)."""
    means: dict[str, float | None] = {}
    spread: dict[str, float] = {}
    for name in per_repeat[0] if per_repeat else ():
        values = [v for p in per_repeat if (v := p[name]) is not None]
        means[name] = mean(values)
        if values:
            spread[name] = statistics.stdev(values) if len(values) > 1 else 0.0
    return means, spread


def number_in_note(note_text: str, number: str) -> bool:
    return find_span(prepare(note_text), number) is not None
