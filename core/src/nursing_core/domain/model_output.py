"""What the provider returns: no statuses and no spans, since code computes those.

This schema is sent to the model as its structured-output format. It is the same for every
patient and never holds patient data in an enum, const or pattern, because the API caches
schemas apart from the messages.
"""

from typing import Any

from pydantic import Field

from nursing_core.domain import DomainModel
from nursing_core.domain.facility import Locale, NoteFormat
from nursing_core.domain.glossary import GlossaryContext
from nursing_core.domain.notes import GenerationInfo


class ModelLine(DomainModel):
    text: str
    source_quotes: list[str]
    own_wording: bool


class ModelFdarEntry(DomainModel):
    focus: ModelLine
    data: list[ModelLine]
    action: list[ModelLine]
    response: list[ModelLine]


class ModelFdarDraft(DomainModel):
    entries: list[ModelFdarEntry]


class DraftRequest(DomainModel):
    redacted_text: str  # known identifiers already replaced by tokens
    note_format: NoteFormat
    locale: Locale
    prompt_version: str
    # Glossary entries the model sees (prompt v2 only); `glossary_whole` marks the arm that sends
    # every entry for the locale, cached. Both default to nothing, so a v1 request is unchanged.
    glossary: list[GlossaryContext] = Field(default_factory=list[GlossaryContext])
    glossary_whole: bool = False


def request_payload(request: DraftRequest) -> dict[str, Any]:
    """The request as recordings key, store and compare it: fields left at their defaults are
    left out, so a request made before a defaulted field existed keeps its recording."""
    return request.model_dump(mode="json", exclude_defaults=True)


class ProviderResult(DomainModel):
    output: ModelFdarDraft
    generation: GenerationInfo
