"""The SBAR handoff: a draft of what the next shift needs to know about one patient.

It is always an unsigned draft: nothing here has a signature, and a screen or an answer that shows
one says so. Every line is checked against the notes and the parts of the chart it cites.
"""

from enum import StrEnum
from typing import Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, Field, NonNegativeInt, PositiveInt, model_validator

from nursing_core.domain import DomainModel
from nursing_core.domain.jobs import JobFailure, JobStatus
from nursing_core.domain.notes import GenerationInfo, LineStatus, NumberMismatch, SourceQuote
from nursing_core.domain.shifts import ShiftRef


class HandoffMode(StrEnum):
    PACKED = "packed"  # code reads the chart with every tool and sends one prompt
    AGENT = "agent"  # the model chooses which tools to call


class SbarSection(StrEnum):
    SITUATION = "S"
    BACKGROUND = "B"
    ASSESSMENT = "A"
    RECOMMENDATION = "R"


class ModelSourceQuote(DomainModel):
    source_id: str
    quote: str


class ModelHandoffLine(DomainModel):
    text: str
    sources: list[ModelSourceQuote]
    own_wording: bool


class ModelHandoffDraft(DomainModel):
    """What the model returns: no statuses and no spans, since code works those out. Its schema
    is the same for every patient and never holds patient data, because the API caches schemas
    apart from the messages."""

    situation: list[ModelHandoffLine]
    background: list[ModelHandoffLine]
    assessment: list[ModelHandoffLine]
    recommendation: list[ModelHandoffLine]


class SourceSpan(DomainModel):
    """Where one source sits in the draft's `source_text`: [start, end) in code points."""

    id: str
    kind: Literal["note", "chart"]
    title: str
    start: NonNegativeInt
    end: PositiveInt


class HandoffLine(DomainModel):
    id: str  # "S1", "B1"...: unique within a handoff
    section: SbarSection
    text: str
    status: LineStatus
    source_quotes: list[SourceQuote]
    number_mismatches: list[NumberMismatch]
    ambiguous_terms: list[str]


class HandoffDraft(DomainModel):
    """The checked lines, and the sources they were checked against, in their original words.
    Every span, of a quote or of a mismatch's number, points into `source_text`."""

    lines: list[HandoffLine]
    empty_sections: list[SbarSection]
    source_text: str = Field(repr=False)
    sources: list[SourceSpan]

    @model_validator(mode="after")
    def _lines_and_sections_agree(self) -> Self:
        ids = [line.id for line in self.lines]
        if len(set(ids)) != len(ids):
            raise ValueError("line ids must be unique within a handoff")
        filled = {line.section for line in self.lines}
        if self.empty_sections != [s for s in SbarSection if s not in filled]:
            raise ValueError("empty_sections must name every section with no line, in order")
        return self

    @model_validator(mode="after")
    def _spans_are_inside_the_sources(self) -> Self:
        spans = [
            *((s.start, s.end) for s in self.sources),
            *(
                (span.start, span.end)
                for line in self.lines
                for span in (
                    *(quote.span for quote in line.source_quotes),
                    *(mismatch.note_span for mismatch in line.number_mismatches),
                )
                if span is not None
            ),
        ]
        if any(not start < end <= len(self.source_text) for start, end in spans):
            raise ValueError("a span points outside the sources")
        return self

    @model_validator(mode="after")
    def _each_quote_lies_inside_one_source(self) -> Self:
        cited = [
            span
            for line in self.lines
            for span in (
                *(quote.span for quote in line.source_quotes),
                *(mismatch.note_span for mismatch in line.number_mismatches),
            )
            if span is not None
        ]
        for span in cited:
            if not any(s.start <= span.start and span.end <= s.end for s in self.sources):
                raise ValueError("a quote or a number must lie inside one source")
        return self


class Handoff(DomainModel):
    """One request for a handoff: the job and, once it has succeeded, its draft."""

    id: UUID
    encounter_id: UUID
    requested_by: UUID
    shift: ShiftRef
    mode: HandoffMode
    status: JobStatus
    failure: JobFailure | None
    draft: HandoffDraft | None
    generation: GenerationInfo | None  # also set for a run that was billed and then failed
    created_at: AwareDatetime

    @model_validator(mode="after")
    def _outcome_matches_status(self) -> Self:
        if (self.status is JobStatus.FAILED) != (self.failure is not None):
            raise ValueError("a failed handoff, and only a failed one, has a failure")
        if (self.status is JobStatus.SUCCEEDED) != (self.draft is not None):
            raise ValueError("a succeeded handoff, and only a succeeded one, has a draft")
        return self
