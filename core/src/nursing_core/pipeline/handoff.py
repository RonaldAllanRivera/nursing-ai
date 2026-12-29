"""Turn a model's SBAR draft into a checked handoff, and run the "packed" way of asking for one.

Both follow the note pipeline (`fdar.py`): the model writes tokens, code restores the original
words, finds each quote in the source it cites, and works out the status, the numbers that
differ and the terms with two meanings. The model decides none of those.
"""

from collections.abc import Sequence
from decimal import Decimal

from nursing_core.agent.loop import collect_docs, limit_reached
from nursing_core.agent.tools import ToolName
from nursing_core.domain.agent import (
    AgentLimits,
    AgentMessage,
    AgentRequest,
    AgentRun,
    AgentStop,
    SourceDoc,
    ToolCall,
    ToolError,
)
from nursing_core.domain.errors import InvalidModelOutput, NoteUnsendable
from nursing_core.domain.facility import Locale
from nursing_core.domain.glossary import GlossaryFile
from nursing_core.domain.handoff import (
    HandoffDraft,
    HandoffLine,
    ModelHandoffDraft,
    ModelHandoffLine,
    SbarSection,
)
from nursing_core.domain.notes import LineStatus, SourceQuote
from nursing_core.domain.units import UnitDefaults
from nursing_core.pipeline.fdar import glossary_contexts, packaged_glossary
from nursing_core.pipeline.glossary_flags import scan_quotes, typed_note
from nursing_core.pipeline.redact import RedactionSession
from nursing_core.pipeline.sources import SourcePack
from nursing_core.pipeline.text import prepare
from nursing_core.pipeline.verify import assess_text
from nursing_core.ports import AgentModel, Clock, Toolbox
from nursing_core.providers.anthropic import glossary_text

_ASK = "\n\nWrite the handoff draft from these sources."
_NAME_TOKENS = ("[PATIENT_", "[NICKNAME_", "[RELATIVE_")


def _names(session: RedactionSession) -> list[str]:
    """The original spellings of the patient's and her family's names, for the "Ms." and
    middle-initial rules of the glossary flags."""
    return [
        original for token, original in session.mapping.items() if token.startswith(_NAME_TOKENS)
    ]


def check_handoff(
    output: ModelHandoffDraft,
    pack: SourcePack,
    session: RedactionSession,
    units: UnitDefaults,
    locale: Locale,
) -> HandoffDraft:
    """The model's draft with every line checked against the source it cites.

    A line with no quote at all is `no_source` ("Not in your note"), in the model's own words too:
    there is nothing it sums up. So is a recommendation in the model's own words: the nurse
    decides what to recommend, so it never counts as found or as a summary. A quote of the word
    list (`lookup_term`) bears nothing out, as it says what a word means and nothing about the
    patient: a line with no other quote is `no_source`.
    """
    source = prepare(pack.source_text)  # prepared once for the whole handoff
    typed = typed_note(pack.source_text)
    names = _names(session)
    glossary = packaged_glossary()
    sections = (
        (SbarSection.SITUATION, output.situation),
        (SbarSection.BACKGROUND, output.background),
        (SbarSection.ASSESSMENT, output.assessment),
        (SbarSection.RECOMMENDATION, output.recommendation),
    )

    def checked(section: SbarSection, number: int, line: ModelHandoffLine) -> HandoffLine:
        quotes: list[SourceQuote] = []
        bearing: list[SourceQuote] = []  # the quotes the line is checked against
        for cited in line.sources:
            quote = session.restore(cited.quote)
            found = SourceQuote(text=quote, span=pack.locate(cited.source_id, quote))
            quotes.append(found)
            # A word list entry says what a word means, never anything about the patient.
            if found.span is None or not cited.source_id.startswith(ToolName.LOOKUP_TERM):
                bearing.append(found)
        text = session.restore(line.text)
        if not bearing or (section is SbarSection.RECOMMENDATION and line.own_wording):
            status, mismatches = LineStatus.NO_SOURCE, []
        else:
            status, mismatches = assess_text(
                text, bearing, line.own_wording, source, units, pack.sources
            )
        _, ambiguous = scan_quotes(
            quotes, pack.source_text, glossary, locale, names=names, typed=typed
        )
        return HandoffLine(
            id=f"{section.value}{number}",
            section=section,
            text=text,
            status=status,
            source_quotes=quotes,
            number_mismatches=mismatches,
            ambiguous_terms=ambiguous,
        )

    lines = [
        checked(section, number, line)
        for section, model_lines in sections
        for number, line in enumerate(model_lines, 1)
    ]
    filled = {line.section for line in lines}
    return HandoffDraft(
        lines=lines,
        empty_sections=[section for section in SbarSection if section not in filled],
        source_text=pack.source_text,
        sources=pack.sources,
    )


def _glossary_block(glossary: GlossaryFile, locale: Locale) -> dict[str, object]:
    """The whole glossary for the locale, as the note drafts send it, marked to be cached."""
    return {
        "type": "text",
        "text": glossary_text(glossary_contexts(glossary, locale)),
        "cache_control": {"type": "ephemeral"},
    }


async def run_packed(
    model: AgentModel,
    toolbox: Toolbox,
    tools: Sequence[ToolName],
    *,
    glossary: GlossaryFile | None,
    locale: Locale | None = None,
    prompt_version: str,
    limits: AgentLimits,
    clock: Clock,
) -> AgentRun:
    """Code calls every named tool once, in order, then asks the model once for the draft.

    The shift's notes are the one source a draft can't go without: an answer for them that
    failed stops the run. A chart tool that failed is left out and the run goes on; one whose
    text can't be sent leaves its refusal sentence in its place. `locale`
    picks each glossary entry's meanings, so a glossary needs one.
    """
    if glossary is not None and locale is None:
        raise ValueError("a glossary needs the facility's locale to pick its meanings")
    started = clock.now()
    texts: list[str] = []
    docs: dict[str, SourceDoc] = {}
    calls: list[ToolCall] = []
    for number, name in enumerate(tools, 1):
        outcome = await toolbox.call(name.value, {})
        calls.append(ToolCall(id=f"packed-{number}", name=name.value, arguments={}))
        if outcome.error is not None:
            if name is ToolName.SHIFT_NOTES:
                if outcome.error is ToolError.UNSENDABLE:
                    raise NoteUnsendable("the shift's notes can't be sent")
                raise ValueError("the shift's notes could not be read")
            if outcome.error is ToolError.UNSENDABLE:
                # The refusal sentence stands where the block would, so the draft can say a part
                # of the chart is missing. It is no source.
                texts.append(outcome.text)
            continue
        texts.append(outcome.text)
        collect_docs(docs, outcome.docs)

    blocks: list[dict[str, object]] = []
    if glossary is not None and locale is not None:
        blocks.append(_glossary_block(glossary, locale))
    blocks.append({"type": "text", "text": "\n\n".join(texts) + _ASK})

    if (
        limit_reached(
            limits,
            steps=0,
            tokens=0,
            cost_usd=Decimal(0),
            seconds=(clock.now() - started).total_seconds(),
        )
        is not None
    ):
        raise InvalidModelOutput("the run reached its time limit before the model was asked")
    turn = await model.turn(
        AgentRequest(
            prompt_version=prompt_version,
            messages=(AgentMessage(role="user", blocks=blocks),),
            tools=(),
        )
    )
    if turn.output is None:
        raise InvalidModelOutput(
            "the model asked for tools instead of writing the draft", generation=turn.generation
        )
    return AgentRun(
        stop=AgentStop.DONE,
        output=turn.output,
        steps=1,
        tool_calls=calls,
        docs=list(docs.values()),
        generation=turn.generation,
    )
