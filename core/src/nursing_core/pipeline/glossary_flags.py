"""Which glossary entries a draft line's quotes hold, and which terms in them have two meanings.

Code, not the model: it reads the text the nurse typed (never the redacted note), so a name that
redaction replaced can't move a term, and it runs on every draft whatever the glossary mode is.
A flagged term changes nothing else: the line keeps its status, and nothing is expanded.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass

from nursing_core.domain.facility import Locale
from nursing_core.domain.glossary import GlossaryEntry, GlossaryFile, GlossaryRef, normal_form
from nursing_core.domain.notes import DraftLine, SourceQuote
from nursing_core.glossary.tokens import Token, find_form, note_tokens

_NUMBER = re.compile(r"\d[\d.,/]*")
_NOT_A_VALUE_GAP = re.compile(r"[^ \t\u00a0:=]")
_VALUE_PERCENT = re.compile(r"\d[\d.]*%")
_INITIAL = re.compile(r"[^\W\d_]\.")  # one letter and a full stop: "T."


@dataclass(frozen=True)
class TypedNote:
    """The typed note tokenized once, with where each token starts and ends. One draft builds one
    (nothing is cached across drafts: the text holds the patient's names)."""

    text: str
    tokens: tuple[Token, ...]
    index_by_start: dict[int, int]
    index_by_end: dict[int, int]


def typed_note(text: str) -> TypedNote:
    tokens = tuple(note_tokens(text))
    return TypedNote(
        text,
        tokens,
        {t.start: i for i, t in enumerate(tokens)},
        {t.end: i for i, t in enumerate(tokens)},
    )


def _flagged(entry: GlossaryEntry, note: TypedNote, start: int, end: int) -> bool:
    """Does the flag rule say to flag this hit? The rules read the neighbours in the whole note."""
    first, last = note.index_by_start[start], note.index_by_end[end]
    match entry.flag:
        case "never":
            return False
        case "unless_number_follows":
            after = note.tokens[last + 1 : last + 2]
            if not after or not _NUMBER.fullmatch(after[0].text):
                return True
            # The number must be on the same line, with only spaces (a no-break space too), tabs,
            # ":" or "=" between: a line break, or a full stop that ends the term ("PR. 1400"),
            # ends the reading. A stop inside a dotted variant ("P.R. 88") does not.
            between = note.text[end : after[0].start]
            stop = note.text[end - 1] == "." and "." not in note.text[start : end - 1]
            return stop or _NOT_A_VALUE_GAP.search(between) is not None
        case "unless_after_spo2":
            before = first - 1
            if before >= 0 and note.tokens[before].text == "@":
                before -= 1
            return not (before >= 0 and _VALUE_PERCENT.fullmatch(note.tokens[before].text))
        case "always":
            return True


# The name checks below are plain string tests, never a pattern built from a name: `re` keeps
# every pattern it compiles in a process-wide cache, where a patient's name would outlive the draft.


def _title_before_name(note: TypedNote, end: int, names: Sequence[str]) -> bool:
    """Is this "Ms"/"Ms." hit (ending at `end`) a title before one of the patient's names? The
    redacted note shows "Ms. [PATIENT_1]"; the typed one can't tell by case ("Ms. dela Cruz").
    The name must be whole: "dela Cruz" is in "dela Cruz awake", not in "dela Cruzado"."""
    rest = note.text[end:].lstrip(".").lstrip().casefold()
    for name in names:
        wanted = name.casefold()
        if wanted and rest.startswith(wanted) and not rest[len(wanted) : len(wanted) + 1].isalpha():
            return True
    return False


def _middle_initial(note: TypedNote, start: int, end: int, names: Sequence[str]) -> bool:
    """Is this hit a middle initial: one letter and a full stop ("T.") directly before a word that
    begins one of the patient's names? That covers "Juan T. Santos" (between two parts of the
    name) and "T. Santos". "T 37.4" and "T. 37.4" stay the vital sign."""
    if not _INITIAL.fullmatch(note.text, start, end):
        return False
    after = note.index_by_end[end] + 1
    if after >= len(note.tokens) or note.text[end : note.tokens[after].start].strip():
        return False
    word = normal_form(note.tokens[after].text)
    return any(normal_form(name.split()[0]) == word for name in names if name.split())


def scan_quotes(
    quotes: Sequence[SourceQuote],
    text: str,
    glossary: GlossaryFile,
    locale: Locale,
    *,
    names: Sequence[str] = (),
    typed: TypedNote | None = None,
) -> tuple[list[GlossaryRef], list[str]]:
    """The glossary entries written inside the found quotes, and the terms among them that have
    two meanings for the locale and read as flagged.

    `text` is what the quotes' spans index: a note, or a handoff's joined sources. `typed` is
    `typed_note(text)`, built once by the caller; without it the text is tokenized here.
    """
    note = typed if typed is not None else typed_note(text)
    entries = [e for e in glossary.terms if e.meanings_for(locale)]
    refs: dict[str, GlossaryRef] = {}
    ambiguous: list[str] = []
    for quote in quotes:
        if quote.span is None:
            continue
        # A token ends inside the quote when its word does: a full stop or colon the quote stops
        # short of ("given MS" for "given MS.") doesn't push it out.
        inside = [
            t
            for t in note.tokens
            if t.start >= quote.span.start and t.start + len(t.text.rstrip(".:")) <= quote.span.end
        ]
        hits = sorted(
            (
                (start, end, entry)
                for entry in entries
                for form in entry.forms
                for start, end in find_form(note.text, inside, form)
            ),
            key=lambda hit: (hit[0], hit[1]),
        )
        for start, end, entry in hits:
            if note.text[start:end] in ("Ms", "Ms.") and _title_before_name(note, end, names):
                continue
            if _middle_initial(note, start, end, names):
                continue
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
    return list(refs.values()), ambiguous


def annotate_glossary(
    line: DraftLine,
    note_text: str,
    glossary: GlossaryFile,
    locale: Locale,
    *,
    names: Sequence[str] = (),
    typed: TypedNote | None = None,
) -> DraftLine:
    """The line with `glossary_refs` and `ambiguous_terms` filled from its found source quotes.

    An entry counts when one of its forms is written inside a quote's span in `note_text`; a title
    ("Ms. Villareal", or "Ms." before one of `names`, the patient's own) is not MS, a middle
    initial ("Juan T. Santos": "T." before a word that begins one of `names`) is not T, and an
    entry with no meaning for the locale is left out. `typed` is `typed_note(note_text)`, built
    once per draft by the caller; without it the note is tokenized here.
    """
    refs, ambiguous = scan_quotes(
        line.source_quotes, note_text, glossary, locale, names=names, typed=typed
    )
    return line.model_copy(update={"glossary_refs": refs, "ambiguous_terms": ambiguous})
