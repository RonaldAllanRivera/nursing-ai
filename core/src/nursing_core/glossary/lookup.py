"""Looking one word up in the glossary: what it means on a ward of this locale. Pure, no reading."""

from difflib import get_close_matches
from typing import Final

from nursing_core.domain import DomainModel
from nursing_core.domain.facility import Locale
from nursing_core.domain.glossary import GlossaryFile, normal_form

MAX_CLOSE: Final = 3
CLOSE_CUTOFF: Final = 0.6  # difflib's ratio: "hilu" finds "hilo" and "hilot", "zzzz" nothing


class TermLookup(DomainModel):
    """The answer to one word. `term` is the matched entry's own term (None: no entry matched),
    never the word that was asked, so an answer can't repeat what a nurse typed."""

    term: str | None
    meanings: tuple[str, ...]  # the entry's meanings for the locale, in the file's order
    ambiguous: bool  # two or more meanings on this locale
    close: tuple[str, ...]  # entry terms with near spellings, only when nothing matched


def look_up(term: str, locale: Locale, glossary: GlossaryFile) -> TermLookup:
    """The entry whose term or variant has the same normal form as `term`; the first in the file
    wins a tie. An entry with no meaning for the locale doesn't match, and isn't offered."""
    wanted = normal_form(term.strip())
    by_form: dict[str, str] = {}  # normal form -> the term of the first entry that writes it
    for entry in glossary.terms:
        if not entry.meanings_for(locale):
            continue
        for form in entry.forms:
            by_form.setdefault(normal_form(form), entry.term)
    for entry in glossary.terms:
        if entry.meanings_for(locale) and wanted in {normal_form(f) for f in entry.forms}:
            return TermLookup(
                term=entry.term,
                meanings=tuple(m.text for m in entry.meanings_for(locale)),
                ambiguous=entry.is_ambiguous_for(locale),
                close=(),
            )
    if not by_form:
        return TermLookup(term=None, meanings=(), ambiguous=False, close=())
    near = get_close_matches(wanted, list(by_form), n=len(by_form), cutoff=CLOSE_CUTOFF)
    terms = list(dict.fromkeys(by_form[form] for form in near))
    return TermLookup(term=None, meanings=(), ambiguous=False, close=tuple(terms[:MAX_CLOSE]))
