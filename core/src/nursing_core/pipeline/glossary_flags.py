"""Which glossary entries a draft line's quotes hold, and which terms in them have two meanings.

Code, not the model: it reads the text the nurse typed (never the redacted note), so a name that
redaction replaced can't move a term, and it runs on every draft whatever the glossary mode is.
A flagged term changes nothing else: the line keeps its status, and nothing is expanded.
"""

import re
from dataclasses import dataclass
from functools import lru_cache

from nursing_core.domain.facility import Locale
from nursing_core.domain.glossary import GlossaryEntry, GlossaryFile, GlossaryRef
from nursing_core.domain.notes import DraftLine
from nursing_core.glossary.tokens import Token, find_form, note_tokens

_NUMBER = re.compile(r"\d[\d.,/]*")
_VALUE_PERCENT = re.compile(r"\d[\d.]*%")


@dataclass(frozen=True)
class _Note:
    """The typed note tokenized once, with where each token starts and ends."""

    text: str
    tokens: tuple[Token, ...]
    index_by_start: dict[int, int]
    index_by_end: dict[int, int]


@lru_cache(maxsize=8)
def _tokenized(text: str) -> _Note:
    tokens = tuple(note_tokens(text))
    return _Note(
        text,
        tokens,
        {t.start: i for i, t in enumerate(tokens)},
        {t.end: i for i, t in enumerate(tokens)},
    )


def _flagged(entry: GlossaryEntry, note: _Note, start: int, end: int) -> bool:
    """Does the flag rule say to flag this hit? The rules read the neighbours in the whole note."""
    first, last = note.index_by_start[start], note.index_by_end[end]
    match entry.flag:
        case "never":
            return False
        case "unless_number_follows":
            after = note.tokens[last + 1 : last + 2]
            return not (after and _NUMBER.fullmatch(after[0].text))
        case "unless_after_spo2":
            before = first - 1
            if before >= 0 and note.tokens[before].text == "@":
                before -= 1
            return not (before >= 0 and _VALUE_PERCENT.fullmatch(note.tokens[before].text))
        case "always":
            return True


def annotate_glossary(
    line: DraftLine, note_text: str, glossary: GlossaryFile, locale: Locale
) -> DraftLine:
    """The line with `glossary_refs` and `ambiguous_terms` filled from its found source quotes.

    An entry counts when one of its forms is written inside a quote's span in `note_text`; a title
    ("Ms. Villareal") is not MS, and an entry with no meaning for the locale is left out.
    """
    note = _tokenized(note_text)
    entries = [e for e in glossary.terms if e.meanings_for(locale)]
    refs: dict[str, GlossaryRef] = {}
    ambiguous: list[str] = []
    for quote in line.source_quotes:
        if quote.span is None:
            continue
        inside = [t for t in note.tokens if t.start >= quote.span.start and t.end <= quote.span.end]
        hits = sorted(
            (start, end, entry)
            for entry in entries
            for form in entry.forms
            for start, end in find_form(note.text, inside, form)
        )
        for start, end, entry in hits:
            if entry.id not in refs:
                refs[entry.id] = GlossaryRef(
                    entry_id=entry.id,
                    term=entry.term,
                    meanings=tuple(m.text for m in entry.meanings_for(locale)),
                    entry_version=entry.version,
                    ambiguous=entry.is_ambiguous_for(locale),
                )
            if (
                entry.is_ambiguous_for(locale)
                and entry.term not in ambiguous
                and _flagged(entry, note, start, end)
            ):
                ambiguous.append(entry.term)
    return line.model_copy(
        update={"glossary_refs": list(refs.values()), "ambiguous_terms": ambiguous}
    )
