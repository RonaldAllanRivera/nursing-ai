"""The glossary of ward shorthand and Taglish: what a word means, never what care to give.

A meaning with no regions applies in every facility locale. An entry is ambiguous for a facility
when two or more of its meanings apply to that facility's locale, so `#` (number everywhere,
pounds in en-US) is ambiguous on a US ward only. No code path asks which country a facility is in.
"""

from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import Field, StringConstraints, field_validator

from nursing_core.domain import DomainModel
from nursing_core.domain.facility import Locale

GlossaryText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
EntryId = Annotated[str, StringConstraints(pattern=r"^G\d{3}$")]
FlagRule = Literal["always", "unless_number_follows", "unless_after_spo2", "never"]
SearchLeg = Literal["exact", "trigram", "vector"]


def normal_form(word: str) -> str:
    """How a written word and a term or variant are compared: case-folded, without a trailing
    full stop or colon, so "M.S." and "m.s" are one form, and so are "PR:" and "pr"."""
    return word.rstrip(".:").casefold()


class GlossaryType(StrEnum):
    SHORTHAND = "shorthand"
    SYMBOL = "symbol"
    TAGLISH = "taglish"


class GlossaryMeaning(DomainModel):
    text: GlossaryText
    regions: tuple[Locale, ...] = ()  # () = every locale

    def applies_to(self, locale: Locale) -> bool:
        return not self.regions or locale in self.regions


class GlossaryEntry(DomainModel):
    id: EntryId  # G001…; never reused or renumbered
    term: GlossaryText
    type: GlossaryType
    variants: tuple[GlossaryText, ...] = ()
    meanings: tuple[GlossaryMeaning, ...] = Field(min_length=1)
    example: GlossaryText
    note: str | None = None
    version: int = Field(default=1, ge=1)  # bumped when a meaning changes
    ambiguous: bool  # as written in the file; the validator checks it against the meanings
    # When an ambiguous term in a nurse's quote is flagged (the gold set's checklist): vital-sign
    # abbreviations before their number and RA right after an SpO2 value are not; words written
    # neutrally (anak, apo, asawa, siya) never are.
    flag: FlagRule = "always"

    @field_validator("meanings", mode="before")
    @classmethod
    def _plain_text_is_a_meaning_everywhere(cls, value: Any) -> Any:
        if isinstance(value, list | tuple):
            items: list[Any] = list(value)  # pyright: ignore[reportUnknownArgumentType]
            return tuple({"text": m} if isinstance(m, str) else m for m in items)
        return value

    @property
    def forms(self) -> tuple[str, ...]:
        """The term and every variant: the ways a nurse writes it."""
        return (self.term, *self.variants)

    def meanings_for(self, locale: Locale) -> tuple[GlossaryMeaning, ...]:
        return tuple(m for m in self.meanings if m.applies_to(locale))

    def is_ambiguous_for(self, locale: Locale) -> bool:
        return len(self.meanings_for(locale)) >= 2

    def is_ambiguous_somewhere(self) -> bool:
        return any(self.is_ambiguous_for(locale) for locale in Locale)


class GlossaryFile(DomainModel):
    version: GlossaryText
    review_status: Literal["ai_reviewed", "nurse_reviewed"]
    terms: tuple[GlossaryEntry, ...]


class GlossaryRef(DomainModel):
    """Which entry explained a word in a draft line: a snapshot, so the trace stays true if the
    entry changes later."""

    entry_id: EntryId
    term: str
    meanings: tuple[str, ...]
    entry_version: int = Field(ge=1)
    ambiguous: bool


class GlossaryContext(DomainModel):
    """What the model sees of one entry: its term and the meanings for the facility's locale."""

    term: str
    meanings: tuple[str, ...]
    ambiguous: bool


class GlossaryMatch(DomainModel):
    """One entry the search found in a redacted note, with the legs that found it."""

    entry: GlossaryEntry
    legs: frozenset[SearchLeg]
    score: float
    spans: tuple[tuple[int, int], ...]  # exact/variant spans in the redacted note
