"""Turn a rough note into a checked FDAR draft and its missing-items checklist."""

from collections.abc import Sequence
from functools import cache

from nursing_core.domain import DomainModel
from nursing_core.domain.errors import InvalidModelOutput, PhiLeak
from nursing_core.domain.facility import Locale
from nursing_core.domain.glossary import GlossaryContext, GlossaryEntry, GlossaryFile
from nursing_core.domain.model_output import DraftRequest, ModelLine
from nursing_core.domain.notes import (
    ChecklistItem,
    DraftLine,
    FdarDraft,
    FdarEntry,
    FdarSection,
    GenerationInfo,
    RoughNote,
)
from nursing_core.domain.patient import PatientRecord
from nursing_core.glossary.seed import load_glossary
from nursing_core.pipeline.checklist import missing_items_checklist
from nursing_core.pipeline.glossary_flags import annotate_glossary, typed_note
from nursing_core.pipeline.redact import mentions_identity, redact, restore
from nursing_core.pipeline.text import prepare
from nursing_core.pipeline.verify import check_line
from nursing_core.ports import GlossaryRetriever, LlmProvider
from nursing_core.prompts import FDAR_PROMPT_VERSION, GLOSSARY_PROMPTS
from nursing_core.providers.anthropic import user_content


class PipelineResult(DomainModel):
    draft: FdarDraft
    checklist: list[ChecklistItem]
    generation: GenerationInfo


@cache
def packaged_glossary() -> GlossaryFile:
    """The seed, read once per process: the annotation and the whole-glossary arm both use it."""
    return load_glossary()


def _context(entry: GlossaryEntry, locale: Locale) -> GlossaryContext:
    return GlossaryContext(
        term=entry.term,
        meanings=tuple(m.text for m in entry.meanings_for(locale)),
        ambiguous=entry.is_ambiguous_for(locale),
    )


def glossary_contexts(glossary: GlossaryFile, locale: Locale) -> list[GlossaryContext]:
    """The whole glossary as the model is shown it: every entry with a meaning in the locale. Note
    drafts and handoffs both send these, so their bytes, and the cached prefix, are the same."""
    return [_context(entry, locale) for entry in glossary.terms if entry.meanings_for(locale)]


async def _glossary_for_request(
    redacted_text: str,
    locale: Locale,
    retriever: GlossaryRetriever | None,
    glossary_whole: bool,
) -> list[GlossaryContext]:
    """What the model is shown. The search runs on the redacted text only; only a hit with an
    exact, variant or trigram leg goes in, never one only the vector leg found."""
    if retriever is not None and glossary_whole:
        raise ValueError("a draft takes its glossary from one source: a search or the whole file")
    if retriever is not None:
        matches = await retriever.retrieve(redacted_text, locale)
        return [_context(m.entry, locale) for m in matches if m.legs & {"exact", "trigram"}]
    if glossary_whole:
        return glossary_contexts(packaged_glossary(), locale)
    return []


async def run_fdar_pipeline(
    note: RoughNote,
    patient: PatientRecord,
    earlier_shift_notes: Sequence[RoughNote],
    provider: LlmProvider,
    prompt_version: str = FDAR_PROMPT_VERSION,
    *,
    retriever: GlossaryRetriever | None = None,
    glossary_whole: bool = False,
) -> PipelineResult:
    redacted = redact(note.text, patient.identity)
    # Redaction leaves no known identifier by construction; this guards the live provider anyway.
    if mentions_identity(redacted.text, patient.identity):
        raise PhiLeak("a known identifier was left in the note after redaction")
    locale = patient.facility.locale
    request = DraftRequest(
        redacted_text=redacted.text,
        note_format=note.note_format,
        locale=locale,
        prompt_version=prompt_version,
        glossary=await _glossary_for_request(redacted.text, locale, retriever, glossary_whole),
        glossary_whole=glossary_whole,
    )
    if prompt_version in GLOSSARY_PROMPTS or request.glossary or glossary_whole:
        # A bad request (frame tags in a v2 note, a glossary on v1) fails here, before any
        # provider or budget hold is touched.
        user_content(request)
    result = await provider.draft_fdar(request)
    if not result.output.entries:
        raise InvalidModelOutput("the model returned a draft with no entries")

    source = prepare(note.text)
    typed = typed_note(note.text)  # tokenized once for the whole draft
    identity = patient.identity
    names = [
        *filter(None, (identity.given_name, identity.middle_name, identity.family_name)),
        *identity.nicknames,
        *(relative.name for relative in identity.relatives),
    ]

    def checked(line_id: str, section: FdarSection, line: ModelLine) -> DraftLine:
        restored = line.model_copy(
            update={
                "text": restore(line.text, redacted.mapping),
                "source_quotes": [restore(q, redacted.mapping) for q in line.source_quotes],
            }
        )
        checked_line = check_line(line_id, section, restored, source, patient.facility.units)
        return annotate_glossary(
            checked_line, note.text, packaged_glossary(), locale, names=names, typed=typed
        )

    def section_lines(
        n: int, code: str, section: FdarSection, lines: list[ModelLine]
    ) -> list[DraftLine]:
        return [checked(f"e{n}-{code}{i}", section, line) for i, line in enumerate(lines, 1)]

    entries = [
        FdarEntry(
            focus=checked(f"e{n}-F", FdarSection.FOCUS, entry.focus),
            data=section_lines(n, "D", FdarSection.DATA, entry.data),
            action=section_lines(n, "A", FdarSection.ACTION, entry.action),
            response=section_lines(n, "R", FdarSection.RESPONSE, entry.response),
        )
        for n, entry in enumerate(result.output.entries, 1)
    ]

    texts = [
        earlier.text
        for earlier in earlier_shift_notes
        if earlier.id != note.id and earlier.written_at <= note.written_at
    ]
    checklist = missing_items_checklist(patient.context, [*texts, note.text], note.written_at)
    return PipelineResult(
        draft=FdarDraft(entries=entries), checklist=checklist, generation=result.generation
    )
