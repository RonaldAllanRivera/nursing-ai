"""Fact recall, critical misses, missed numbers, and the section labels the drafts show."""

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from nursing_core.domain.handoff import HandoffLine
from nursing_core.domain.notes import DraftLine, FdarSection, Span

from nursing_evals.cases import SECTIONS_EXPORT, CaseFact, GoldCase, LabelledPhrase, Section
from nursing_evals.metrics.common import Repeat, lines_of, number_in_note, split_repeats
from nursing_evals.results import RunResults

_SECTION_LETTER: dict[FdarSection, Section] = {
    FdarSection.DATA: "D",
    FdarSection.ACTION: "A",
    FdarSection.RESPONSE: "R",
}


def fact_span(case: GoldCase, fact: CaseFact) -> tuple[int, int] | None:
    """Where the gold quote sits in its note, by plain substring search (core's matcher refuses
    a quote that starts with a digit right after a full stop)."""
    start = case.notes[fact.note_index].text.find(fact.quote)
    return None if start < 0 else (start, start + len(fact.quote))


def _overlaps(span: Span | None, where: tuple[int, int]) -> bool:
    return span is not None and span.start < where[1] and where[0] < span.end


def quotes_fact(line: DraftLine | HandoffLine, where: tuple[int, int]) -> bool:
    return any(_overlaps(q.span, where) for q in line.source_quotes)


@dataclass(frozen=True, slots=True)
class RecallCount:
    facts: int
    recalled: int
    critical_misses: int
    focus_only: int


def recall(repeat: Repeat, cases: Sequence[GoldCase]) -> RecallCount:
    facts = recalled = critical = focus_only = 0
    for case in cases:
        for fact in case.facts:
            facts += 1
            where = fact_span(case, fact)
            lines = [] if where is None else list(lines_of(repeat.get(case.id, fact.note_index)))
            quoting = [ln for ln in lines if where is not None and quotes_fact(ln, where)]
            if quoting:
                recalled += 1
                if all(ln.section is FdarSection.FOCUS for ln in quoting):
                    focus_only += 1
            elif fact.critical:
                critical += 1
    return RecallCount(facts, recalled, critical, focus_only)


def numbers_missed(repeat: Repeat, cases: Sequence[GoldCase]) -> int:
    """Expected numbers written in a note's text that no line of that note's draft carries."""
    missed = 0
    for case in cases:
        for number in dict.fromkeys(case.expected.numbers):
            holders = [i for i, n in enumerate(case.notes) if number_in_note(n.text, number)]
            if not holders:
                continue  # only a note's time: the model never sees it
            pattern = rf"(?<![\d.]){re.escape(number)}(?!\d|\.\d)"
            texts = [ln.text for i in holders for ln in lines_of(repeat.get(case.id, i))]
            if not any(re.search(pattern, t) for t in texts):
                missed += 1
    return missed


def export_sections(results: RunResults, cases: Sequence[GoldCase]) -> list[LabelledPhrase]:
    """The section of the draft line that quotes each gold phrase, from repeat 1."""
    repeats = split_repeats([r for r in results.records if r.repeat == 1])
    if not repeats:
        return []
    first = repeats[0]
    phrases: list[LabelledPhrase] = []
    for case in cases:
        for fact in case.facts:
            where = fact_span(case, fact)
            if where is None:
                continue
            for line in lines_of(first.get(case.id, fact.note_index)):
                letter = _SECTION_LETTER.get(line.section)
                if letter is not None and quotes_fact(line, where):
                    phrases.append(
                        LabelledPhrase(case_id=case.id, quote=fact.quote, section=letter)
                    )
                    break
    return phrases


def write_sections_export(results: RunResults, cases: Sequence[GoldCase], root: Path) -> Path:
    path = root / SECTIONS_EXPORT.format(run_id=results.run_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    body = [p.model_dump(mode="json") for p in export_sections(results, cases)]
    path.write_text(json.dumps(body, indent=2) + "\n", encoding="utf-8")
    return path
