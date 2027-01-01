"""The handoff checks and the packed run, with the scripted model and the fake toolbox."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from nursing_core.agent.fakes import FakeToolbox, ScriptedAgentModel
from nursing_core.agent.tools import AGENT_TOOLS, ToolName
from nursing_core.domain.agent import (
    AgentLimits,
    AgentStop,
    AgentTurn,
    SourceDoc,
    ToolCall,
    ToolError,
    ToolOutcome,
)
from nursing_core.domain.errors import InvalidModelOutput, NoteUnsendable
from nursing_core.domain.facility import Locale
from nursing_core.domain.glossary import GlossaryFile
from nursing_core.domain.handoff import (
    ModelHandoffDraft,
    ModelHandoffLine,
    ModelSourceQuote,
    SbarSection,
)
from nursing_core.domain.notes import GenerationInfo, LineStatus
from nursing_core.domain.patient import PatientIdentity, Relative
from nursing_core.domain.units import Ucum, UnitDefaults
from nursing_core.glossary.seed import load_glossary
from nursing_core.pipeline.fdar import (
    _glossary_for_request,  # pyright: ignore[reportPrivateUsage]
)
from nursing_core.pipeline.handoff import check_handoff, run_packed
from nursing_core.pipeline.redact import RedactionSession
from nursing_core.pipeline.sources import SourcePack
from nursing_core.providers.anthropic import (
    glossary_text,
)

UNITS = UnitDefaults(temperature=Ucum.CEL, weight=Ucum.KG, volume=Ucum.ML)
IDENTITY = PatientIdentity(
    given_name="Perpetua",
    middle_name=None,
    family_name="Villareal",
    suffix=None,
    nicknames=[],
    relatives=[Relative(name="Lourdes Villareal", relation="daughter")],
    record_number="MRN-4411",
    birth_date=datetime(1950, 3, 2).date(),
    address=None,
    postal_code=None,
)
GENERATION = GenerationInfo(
    provider="fake",
    model="fake-model",
    prompt_version="handoff-v1",
    input_tokens=10,
    output_tokens=5,
    cost_usd=Decimal("0.001"),
    latency_ms=3,
)
START = datetime(2026, 12, 1, 6, 0, tzinfo=UTC)


def _session() -> RedactionSession:
    return RedactionSession(IDENTITY)


def _note(doc_id: str, text: str) -> SourceDoc:
    return SourceDoc(id=doc_id, kind="note", title=f"note {doc_id}", text=text)


def _line(text: str, *quotes: tuple[str, str], own_wording: bool = False) -> ModelHandoffLine:
    return ModelHandoffLine(
        text=text,
        sources=[ModelSourceQuote(source_id=i, quote=q) for i, q in quotes],
        own_wording=own_wording,
    )


def _draft(
    s: list[ModelHandoffLine] | None = None,
    b: list[ModelHandoffLine] | None = None,
    a: list[ModelHandoffLine] | None = None,
    r: list[ModelHandoffLine] | None = None,
) -> ModelHandoffDraft:
    return ModelHandoffDraft(
        situation=s or [], background=b or [], assessment=a or [], recommendation=r or []
    )


def _check(
    output: ModelHandoffDraft,
    docs: list[SourceDoc],
    session: RedactionSession | None = None,
    locale: Locale = Locale.EN_PH,
):
    return check_handoff(output, SourcePack(docs), session or _session(), UNITS, locale)


def test_a_quote_points_to_the_note_it_was_cited_from() -> None:
    docs = [_note("n1", "14:00 BP 90/60 seen."), _note("n2", "18:00 BP 90/60 again.")]
    draft = _check(_draft(a=[_line("BP 90/60 again", ("n2", "BP 90/60"))]), docs)
    n2 = draft.sources[1]
    line = draft.lines[0]
    span = line.source_quotes[0].span
    assert span is not None
    assert n2.start <= span.start
    assert span.end <= n2.end
    assert draft.source_text[span.start : span.end] == "BP 90/60"
    assert line.status is LineStatus.SOURCE_FOUND


def test_a_number_from_the_wrong_note_is_a_mismatch() -> None:
    docs = [_note("n1", "14:00 BP 100/70 seen."), _note("n2", "18:00 BP 90/60 again.")]
    draft = _check(_draft(a=[_line("BP 90/60 at 18:00", ("n1", "BP 100/70"))]), docs)
    assert draft.lines[0].status is LineStatus.NUMBER_MISMATCH
    assert draft.lines[0].number_mismatches


def test_a_recommendation_in_the_models_own_words_has_no_source() -> None:
    docs = [_note("n1", "BP 90/60 seen.")]
    draft = _check(
        _draft(
            a=[_line("Pressure was low", ("n1", "BP 90/60"), own_wording=True)],
            r=[_line("Recheck BP 100/70", ("n1", "BP 90/60"), own_wording=True)],
        ),
        docs,
    )
    by_id = {line.id: line for line in draft.lines}
    assert by_id["A1"].status is LineStatus.SUMMARY
    assert by_id["R1"].status is LineStatus.NO_SOURCE
    assert by_id["R1"].number_mismatches == []


def test_a_recommendation_quoting_the_notes_keeps_its_status() -> None:
    docs = [_note("n1", "Repeat BP in 1 hour.")]
    draft = _check(_draft(r=[_line("Repeat BP in 1 hour", ("n1", "Repeat BP in 1 hour"))]), docs)
    assert draft.lines[0].status is LineStatus.SOURCE_FOUND


def test_an_empty_section_stays_empty() -> None:
    docs = [_note("n1", "Awake and calm.")]
    draft = _check(_draft(s=[_line("Awake", ("n1", "Awake and calm"))]), docs)
    assert [line.id for line in draft.lines] == ["S1"]
    assert draft.empty_sections == [
        SbarSection.BACKGROUND,
        SbarSection.ASSESSMENT,
        SbarSection.RECOMMENDATION,
    ]
    assert draft.source_text == "Awake and calm."


def test_lines_are_numbered_per_section_in_sbar_order() -> None:
    docs = [_note("n1", "Awake and calm.")]
    one = ("n1", "Awake")
    draft = _check(
        _draft(
            s=[_line("a", one), _line("b", one)],
            b=[_line("c", one)],
            a=[_line("d", one)],
            r=[_line("e", one), _line("f", one)],
        ),
        docs,
    )
    assert [line.id for line in draft.lines] == ["S1", "S2", "B1", "A1", "R1", "R2"]
    assert draft.empty_sections == []


def test_an_unknown_source_id_has_no_span_and_no_source() -> None:
    docs = [_note("n1", "Awake and calm.")]
    draft = _check(_draft(s=[_line("Awake", ("n9", "Awake"))]), docs)
    line = draft.lines[0]
    assert line.source_quotes[0].span is None
    assert line.status is LineStatus.NO_SOURCE


def test_a_quote_under_the_wrong_id_has_no_source() -> None:
    docs = [_note("n1", "Awake and calm."), _note("n2", "Eating well.")]
    draft = _check(_draft(s=[_line("Awake", ("n2", "Awake"))]), docs)
    assert draft.lines[0].status is LineStatus.NO_SOURCE


def test_an_ambiguous_term_in_a_quoted_note_is_listed() -> None:
    docs = [_note("n1", "MS given IVTT as ordered.")]
    draft = _check(_draft(a=[_line("MS given", ("n1", "MS given IVTT as ordered"))]), docs)
    assert draft.lines[0].ambiguous_terms == ["MS"]


def _token_for(session: RedactionSession, spelling: str) -> str:
    return next(token for token, original in session.mapping.items() if original == spelling)


def test_ms_before_the_patients_name_is_a_title_but_ms_alone_is_not() -> None:
    identity = IDENTITY.model_copy(update={"family_name": "dela Cruz", "relatives": []})
    session = RedactionSession(identity)
    text = "Ms. dela Cruz awake, MS given."
    redacted = session.redact(text)  # "Ms. [PATIENT_1] [PATIENT_2] awake, MS given."
    quoted = redacted.split(",")[0]
    docs = [_note("n1", text)]
    title = _check(_draft(s=[_line("Awake", ("n1", quoted))]), docs, session)
    drug = _check(_draft(s=[_line("MS given", ("n1", "MS given"))]), docs, session)
    assert title.lines[0].ambiguous_terms == []  # "Ms." names her: not the drug
    assert drug.lines[0].ambiguous_terms == ["MS"]


def test_names_are_restored_in_lines_and_quotes() -> None:
    session = _session()
    text = "Daughter Lourdes Villareal at the bedside."
    session.redact(text)
    token = _token_for(session, "Lourdes Villareal")
    draft = _check(
        _draft(b=[_line(f"{token} is at the bedside", ("n1", f"Daughter {token} at the bedside"))]),
        [_note("n1", text)],
        session,
    )
    line = draft.lines[0]
    assert line.text == "Lourdes Villareal is at the bedside"
    assert line.source_quotes[0].text == "Daughter Lourdes Villareal at the bedside"
    assert line.source_quotes[0].span is not None
    assert line.status is LineStatus.SOURCE_FOUND


def test_a_source_ending_in_a_number_before_a_unit_word_still_builds() -> None:
    docs = [_note("n1", "Temp 37"), _note("n2", "mg given at noon")]
    draft = _check(_draft(a=[_line("Temp 38", ("n1", "Temp 37"))]), docs)
    assert draft.lines[0].status is LineStatus.NUMBER_MISMATCH
    assert [m.draft_text for m in draft.lines[0].number_mismatches] == ["38"]
    assert draft.source_text == "Temp 37\n\nmg given at noon"


# ---- the packed run -------------------------------------------------------------------------


class _StepClock:
    """A clock that moves on by `step` seconds every time it is read."""

    def __init__(self, step: float) -> None:
        self._step = step
        self._at = START

    def now(self) -> datetime:
        at = self._at
        self._at += timedelta(seconds=self._step)
        return at


def _model_draft() -> ModelHandoffDraft:
    return _draft(s=[_line("Awake", ("n1", "Awake"))])


def _answer_turn(output: ModelHandoffDraft | None = None) -> AgentTurn:
    return AgentTurn(
        blocks=[{"type": "text", "text": "{}"}],
        tool_calls=[],
        output=output or _model_draft(),
        generation=GENERATION,
    )


def _tool_turn() -> AgentTurn:
    return AgentTurn(
        blocks=[{"type": "tool_use", "id": "t1", "name": "shift_notes", "input": {}}],
        tool_calls=[ToolCall(id="t1", name="shift_notes", arguments={})],
        output=None,
        generation=GENERATION,
    )


def _notes_outcome() -> ToolOutcome:
    return ToolOutcome(
        text='<source id="n1">Awake and calm.</source>', docs=(_note("n1", "Awake and calm."),)
    )


def _chart_outcome(name: str) -> ToolOutcome:
    doc = SourceDoc(id=name, kind="chart", title=name, text=f"{name} text")
    return ToolOutcome(text=f"<source id={name}>{name} text</source>", docs=(doc,))


def _all_answers() -> dict[ToolName, ToolOutcome]:
    answers = {name: _chart_outcome(name.value) for name in AGENT_TOOLS}
    answers[ToolName.SHIFT_NOTES] = _notes_outcome()
    return answers


PACKED = tuple(name for name in AGENT_TOOLS if name is not ToolName.LOOKUP_TERM)


async def _run(
    model: ScriptedAgentModel,
    toolbox: FakeToolbox,
    tools: tuple[ToolName, ...] = PACKED,
    *,
    glossary: GlossaryFile | None = None,
    locale: Locale | None = None,
    limits: AgentLimits | None = None,
    clock: _StepClock | None = None,
):
    return await run_packed(
        model,
        toolbox,
        tools,
        glossary=glossary,
        locale=locale,
        prompt_version="handoff-v1",
        limits=limits or AgentLimits(),
        clock=clock or _StepClock(0),
    )


@pytest.mark.asyncio
async def test_notes_only_never_calls_a_chart_tool() -> None:
    toolbox = FakeToolbox(_all_answers())
    run = await _run(ScriptedAgentModel([_answer_turn()]), toolbox, (ToolName.SHIFT_NOTES,))
    assert toolbox.calls == [("shift_notes", {})]
    assert [d.id for d in run.docs] == ["n1"]


@pytest.mark.asyncio
async def test_a_packed_run_calls_each_tool_once_in_order_and_asks_the_model_once() -> None:
    toolbox = FakeToolbox(_all_answers())
    model = ScriptedAgentModel([_answer_turn()])
    run = await _run(model, toolbox)
    assert toolbox.calls == [(name.value, {}) for name in PACKED]
    assert run.stop is AgentStop.DONE
    assert run.output == _model_draft()
    assert run.steps == 1
    assert run.generation == GENERATION
    assert [(c.id, c.name, c.arguments) for c in run.tool_calls] == [
        (f"packed-{i}", name.value, {}) for i, name in enumerate(PACKED, 1)
    ]
    assert [d.id for d in run.docs] == [
        "n1" if n is ToolName.SHIFT_NOTES else n.value for n in PACKED
    ]
    (request,) = model.requests
    assert request.tools == ()
    assert request.prompt_version == "handoff-v1"
    (message,) = request.messages
    assert message.role == "user"
    (block,) = message.blocks
    assert block["text"].endswith("\n\nWrite the handoff draft from these sources.")
    assert '<source id="n1">Awake and calm.</source>\n\n' in block["text"]


@pytest.mark.asyncio
async def test_a_document_two_answers_share_is_kept_once_first_one_wins() -> None:
    first = _note("n1", "first words")
    second = _note("n1", "second words")
    toolbox = FakeToolbox(
        {
            ToolName.SHIFT_NOTES: ToolOutcome("a", docs=(first,)),
            ToolName.PATIENT_SUMMARY: ToolOutcome("b", docs=(second,)),
        }
    )
    run = await _run(
        ScriptedAgentModel([_answer_turn()]),
        toolbox,
        (ToolName.SHIFT_NOTES, ToolName.PATIENT_SUMMARY),
    )
    assert run.docs == [first]


@pytest.mark.asyncio
async def test_unsendable_notes_stop_the_run_before_the_model() -> None:
    answers = _all_answers()
    answers[ToolName.SHIFT_NOTES] = ToolOutcome("no", error=ToolError.UNSENDABLE)
    model = ScriptedAgentModel([])
    with pytest.raises(NoteUnsendable):
        await _run(model, FakeToolbox(answers))
    assert model.requests == []


@pytest.mark.asyncio
async def test_notes_that_could_not_be_read_stop_the_run() -> None:
    answers = _all_answers()
    answers[ToolName.SHIFT_NOTES] = ToolOutcome("no", error=ToolError.NOT_FOUND)
    with pytest.raises(ValueError, match="notes could not be read"):
        await _run(ScriptedAgentModel([]), FakeToolbox(answers))


@pytest.mark.asyncio
async def test_a_chart_tools_error_is_left_out_and_the_run_goes_on() -> None:
    answers = _all_answers()
    answers[ToolName.ALLERGIES] = ToolOutcome("allergies are broken", error=ToolError.NOT_FOUND)
    model = ScriptedAgentModel([_answer_turn()])
    run = await _run(model, FakeToolbox(answers))
    text = model.requests[0].messages[0].blocks[0]["text"]
    assert "allergies are broken" not in text
    assert "allergies text" not in text
    assert "allergies" not in [d.id for d in run.docs]
    assert "meds_due" in [d.id for d in run.docs]
    assert len(run.tool_calls) == len(PACKED)


def _glossary() -> GlossaryFile:
    return load_glossary()


@pytest.mark.asyncio
async def test_without_a_glossary_the_message_has_no_glossary_block() -> None:
    model = ScriptedAgentModel([_answer_turn()])
    await _run(model, FakeToolbox(_all_answers()), locale=Locale.EN_PH)
    blocks = model.requests[0].messages[0].blocks
    assert len(blocks) == 1
    assert "cache_control" not in blocks[0]


@pytest.mark.asyncio
async def test_the_glossary_block_comes_first_with_a_cache_mark() -> None:
    glossary = _glossary()
    model = ScriptedAgentModel([_answer_turn()])
    await _run(model, FakeToolbox(_all_answers()), glossary=glossary, locale=Locale.EN_PH)
    first, second = model.requests[0].messages[0].blocks
    # fdar's own whole-glossary path, so a change there fails this test.
    note_drafts = await _glossary_for_request(  # pyright: ignore[reportPrivateUsage]
        "", Locale.EN_PH, None, True
    )
    assert first == {
        "type": "text",
        "text": glossary_text(note_drafts),
        "cache_control": {"type": "ephemeral"},
    }
    assert "cache_control" not in second


@pytest.mark.asyncio
async def test_a_glossary_without_a_locale_is_refused_before_any_tool_is_called() -> None:
    toolbox = FakeToolbox(_all_answers())
    with pytest.raises(ValueError, match="locale"):
        await _run(ScriptedAgentModel([]), toolbox, glossary=_glossary())
    assert toolbox.calls == []


@pytest.mark.asyncio
async def test_a_turn_that_calls_tools_instead_of_a_draft_is_invalid_output() -> None:
    with pytest.raises(InvalidModelOutput) as caught:
        await _run(ScriptedAgentModel([_tool_turn()]), FakeToolbox(_all_answers()))
    assert caught.value.generation == GENERATION


@pytest.mark.asyncio
async def test_a_run_past_its_deadline_never_asks_the_model() -> None:
    model = ScriptedAgentModel([])
    with pytest.raises(InvalidModelOutput, match="time limit") as caught:
        await _run(
            model,
            FakeToolbox(_all_answers()),
            limits=AgentLimits(deadline_s=10),
            clock=_StepClock(30),
        )
    assert caught.value.generation is None
    assert model.requests == []


@pytest.mark.asyncio
async def test_one_name_keeps_one_token_across_a_run() -> None:
    session = _session()
    text1 = "08:00 Daughter Lourdes Villareal at the bedside."
    text2 = "14:00 Lourdes Villareal asked about the plan."
    red1, red2 = session.redact(text1), session.redact(text2)
    token = _token_for(session, "Lourdes Villareal")
    assert token in red1
    assert token in red2
    toolbox = FakeToolbox(
        {
            ToolName.SHIFT_NOTES: ToolOutcome(
                text=f"{red1}\n\n{red2}", docs=(_note("n1", text1), _note("n2", text2))
            )
        }
    )
    output = _draft(
        b=[
            _line(
                f"{token} came to the bedside",
                ("n1", f"Daughter {token} at the bedside"),
                ("n2", f"{token} asked about the plan"),
            )
        ]
    )
    run = await _run(ScriptedAgentModel([_answer_turn(output)]), toolbox, (ToolName.SHIFT_NOTES,))
    assert run.output is not None
    draft = check_handoff(run.output, SourcePack(run.docs), session, UNITS, Locale.EN_PH)
    line = draft.lines[0]
    assert line.text == "Lourdes Villareal came to the bedside"
    assert line.status is LineStatus.SOURCE_FOUND
    for quote, source in zip(line.source_quotes, draft.sources, strict=True):
        assert quote.span is not None
        assert source.start <= quote.span.start
        assert quote.span.end <= source.end
    assert [q.text for q in line.source_quotes] == [
        "Daughter Lourdes Villareal at the bedside",
        "Lourdes Villareal asked about the plan",
    ]


@pytest.mark.parametrize("lookup_id", ["lookup_term", "lookup_term-2"])
def test_a_word_list_entry_never_sources_a_line_about_the_patient(lookup_id: str) -> None:
    entry = SourceDoc(
        id=lookup_id, kind="chart", title="Word list entry", text="Entry: NPO\nMeaning: nothing"
    )
    docs = [_note("n1", "Awake and calm."), entry]
    draft = _check(_draft(s=[_line("Patient is NPO", (lookup_id, "Entry: NPO"))]), docs)
    line = draft.lines[0]
    assert line.status is LineStatus.NO_SOURCE
    assert line.source_quotes[0].span is not None  # still shown where it was read


@pytest.mark.parametrize("section", ["s", "b", "a"])
def test_the_models_own_words_with_no_source_are_not_a_summary(section: str) -> None:
    line = _line("Allergic to penicillin", own_wording=True)
    draft = _check(_draft(**{section: [line]}), [_note("n1", "Awake and calm.")])
    assert draft.lines[0].status is LineStatus.NO_SOURCE
    assert draft.lines[0].number_mismatches == []


@pytest.mark.asyncio
async def test_a_chart_part_that_cant_be_sent_is_said_to_be_missing() -> None:
    answers = _all_answers()
    refusal = "The chart holds text that can't be sent safely, so nothing is shown."
    answers[ToolName.ALLERGIES] = ToolOutcome(refusal, error=ToolError.UNSENDABLE)
    model = ScriptedAgentModel([_answer_turn()])
    run = await _run(model, FakeToolbox(answers))
    text = model.requests[0].messages[0].blocks[0]["text"]
    assert f"\n\n{refusal}\n\n" in text
    assert "allergies" not in [d.id for d in run.docs]


# ---- clock times and dates ------------------------------------------------------------------

EVENING = "Pale, mas hinihingal. BP 106/64. Paracetamol 500 mg given. UO 200 mL."


def _titled(doc_id: str, title: str, text: str) -> SourceDoc:
    return SourceDoc(id=doc_id, kind="note", title=title, text=text)


def _said(line: str, *docs: SourceDoc) -> LineStatus:
    quotes = [(doc.id, doc.text) for doc in docs]
    return _check(_draft(a=[_line(line, *quotes)]), list(docs)).lines[0].status


@pytest.mark.parametrize(
    "line",
    [
        "At 18:00 BP 106/64.",
        "At 1800, BP 106/64.",
        "BP 106/64 at 6:00 PM.",
        "BP 106/64 at 6 PM.",
        "1800H: BP 106/64.",
        "BP 106/64 on 18 Nov 2026 at 18:00.",
        "BP 106/64 on Nov 18.",
    ],
)
def test_a_line_may_give_the_time_in_its_notes_title(line: str) -> None:
    note = _titled("n1", "Rough note at 18 Nov 2026 18:00", EVENING)
    assert _said(line, note) is LineStatus.SOURCE_FOUND


def test_a_twelve_hour_title_gives_the_time_too() -> None:
    note = _titled("n1", "Rough note at 18 Nov 2026 6:00 PM", EVENING)
    assert _said("At 18:00 BP 106/64.", note) is LineStatus.SOURCE_FOUND


@pytest.mark.parametrize(
    "line",
    [
        "At 17:00 BP 106/64.",
        "At 1700 BP 106/64.",
        "BP 106/64 at 6:00 AM.",
        "BP 106/64 at 6 AM.",
        "BP 106/64 on 19 Nov 2026.",
        "BP 106/64 on 18 Nov 2025.",
        # An ordinary number that equals the time is still a dose or a reading.
        "Paracetamol 1800 mg given.",
        "UO 1800 mL.",
        "UO 1800.",
        "BP 106/64, HR 18.",
    ],
)
def test_the_title_excuses_no_wrong_time_and_no_other_number(line: str) -> None:
    note = _titled("n1", "Rough note at 18 Nov 2026 18:00", EVENING)
    assert _said(line, note) is LineStatus.NUMBER_MISMATCH


def test_the_title_of_a_note_that_is_not_cited_gives_no_time() -> None:
    cited = _titled("n1", "Rough note at 18 Nov 2026 14:00", "BP 106/64.")
    other = _titled("n2", "Rough note at 18 Nov 2026 18:00", "Asleep.")
    draft = _check(_draft(a=[_line("At 18:00 BP 106/64.", ("n1", "BP 106/64"))]), [cited, other])
    assert draft.lines[0].status is LineStatus.NUMBER_MISMATCH


@pytest.mark.parametrize("written", ["0100", "1:00 AM", "01:00"])
def test_a_time_the_note_writes_may_be_written_another_way(written: str) -> None:
    note = _note("n1", f"Seen at {written}, asleep.")
    assert _said("Asleep at 01:00.", note) is LineStatus.SOURCE_FOUND
    assert _said("Asleep at 0100.", note) is LineStatus.SOURCE_FOUND
    assert _said("Asleep at 02:00.", note) is LineStatus.NUMBER_MISMATCH


READINGS = (
    "18 Nov 2026 01:00: temperature 38.7 °C, pulse 118 /min, respiratory rate 25 /min,"
    " blood pressure 94/58 mmHg, SpO2 91 %\n"
    "18 Nov 2026 05:00: temperature 38.9 °C, pulse 128 /min, respiratory rate 28 /min,"
    " blood pressure 84/50 mmHg, SpO2 86 %"
)


def _vitals() -> SourceDoc:
    return SourceDoc(id="vitals_trend", kind="chart", title="Vital signs", text=READINGS)


@pytest.mark.parametrize(
    "line",
    [
        "BP 94/58 at 01:00, 84/50 at 05:00.",
        "BP 94/58 mmHg at 01:00, then 84/50 mmHg at 05:00.",
        "At 01:00 BP 94/58, HR 118; at 05:00 BP 84/50, HR 128.",
        "At 0100: BP 94/58, HR 118, RR 25.",
        "BP 94/58, HR 118, RR 25, T 38.7, SpO2 91% at 1:00 AM.",
        "HR 118 bpm at 01:00, 128 bpm at 05:00.",
        "HR 118 then 128.",
        "SpO2 fell from 91% to 86% between 01:00 and 05:00.",
        "SpO2 fell from 91% at 01:00 to 86%.",
        "BP 94/58 at 01:00, HR 118, then at 05:00 BP 84/50.",
        "BP down from 94/58 at 01:00 to 84/50 at 5:00 AM, HR up from 118 to 128.",
        "At 05:00 BP 84/50, HR up from 118 to 128 /min.",
        "SpO2 86% at 05:00; HR 118 before that.",
    ],
)
def test_readings_with_their_own_times_pass(line: str) -> None:
    assert _said(line, _vitals()) is LineStatus.SOURCE_FOUND


@pytest.mark.parametrize(
    ("line", "wrong", "right"),
    [
        ("BP 84/50 at 01:00.", "01:00", "05:00"),
        ("HR 128 at 0100.", "0100", "05:00"),
        ("At 05:00: BP 94/58.", "05:00", "01:00"),
        ("BP 94/58 at 01:00, 84/50 at 01:00.", "01:00", "05:00"),
        ("BP 94/58, HR 128 at 01:00.", "01:00", "05:00"),
        ("BP 94/58 at 01:00; HR 128 at 01:00.", "01:00", "05:00"),
    ],
)
def test_a_reading_moved_to_another_readings_time_is_flagged(
    line: str, wrong: str, right: str
) -> None:
    checked = _check(_draft(a=[_line(line, ("vitals_trend", READINGS))]), [_vitals()]).lines[0]
    assert checked.status is LineStatus.NUMBER_MISMATCH
    (mismatch,) = checked.number_mismatches
    assert (mismatch.draft_text, mismatch.note_text) == (wrong, right)


def test_a_chart_rows_time_is_accepted_with_only_part_of_the_row_quoted() -> None:
    quoted = _line("BP 84/50 at 05:00.", ("vitals_trend", "blood pressure 84/50 mmHg"))
    assert _check(_draft(a=[quoted]), [_vitals()]).lines[0].status is LineStatus.SOURCE_FOUND


@pytest.mark.parametrize(
    "line",
    [
        "At 05:00 BP 84/50, down from 94/58.",
        "At 05:00: HR 128, previously 118.",
        "At 05:00 BP 84/50 from 94/58.",
        "At 05:00 BP 84/50, was 94/58 at 01:00.",
    ],
)
def test_an_earlier_reading_named_for_comparison_takes_no_time(line: str) -> None:
    assert _said(line, _vitals()) is LineStatus.SOURCE_FOUND


def test_a_medicine_due_cannot_take_another_medicines_time() -> None:
    body = (
        "- Enoxaparin 40 mg SUBQ, due 18 Nov 2026 9:00 AM\n"
        "- Paracetamol 1000 mg PO, due 18 Nov 2026 6:00 AM"
    )
    meds = SourceDoc(id="meds_due", kind="chart", title="Medicines due", text=body)
    assert _said("Enoxaparin 40 mg SUBQ due at 9:00 AM.", meds) is LineStatus.SOURCE_FOUND
    assert _said("Enoxaparin 40 mg SUBQ due at 6:00 AM.", meds) is LineStatus.NUMBER_MISMATCH


def _word_list_and_note() -> list[SourceDoc]:
    entry = SourceDoc(
        id="lookup_term",
        kind="chart",
        title="Word list entry",
        text="Entry: NPO\nMeaning: nothing by mouth; 8 hours",
    )
    return [_note("n1", "NPO from midnight, BP 90/60."), entry]


def test_a_word_list_quote_bears_out_nothing_beside_a_real_one() -> None:
    quotes = (("n1", "NPO from midnight"), ("lookup_term", "nothing by mouth; 8 hours"))
    checked = _check(_draft(s=[_line("NPO for 8 hours", *quotes)]), _word_list_and_note()).lines[0]
    assert checked.status is LineStatus.NUMBER_MISMATCH


def test_a_line_the_note_bears_out_is_not_lost_to_a_word_list_quote_beside_it() -> None:
    quotes = (("n1", "NPO from midnight"), ("lookup_term", "nothing by mouth"))
    checked = _check(_draft(s=[_line("NPO from midnight", *quotes)]), _word_list_and_note())
    assert checked.lines[0].status is LineStatus.SOURCE_FOUND


_ROWS = (
    "18 Nov 2026 06:00: temperature 37.4 °C, pulse 84 /min, respiratory rate 18 /min,"
    " blood pressure 132/80 mmHg, SpO2 97 %",
    "18 Nov 2026 14:30: temperature 37.9 °C, pulse 94 /min, respiratory rate 22 /min,"
    " blood pressure 124/76 mmHg, SpO2 95 %",
    "18 Nov 2026 18:00: temperature 38.6 °C, pulse 108 /min, respiratory rate 26 /min,"
    " blood pressure 106/64 mmHg, SpO2 92 %",
    "18 Nov 2026 20:30: temperature 38.1 °C, pulse 112 /min, respiratory rate 28 /min,"
    " blood pressure 98/58 mmHg, SpO2 94 %",
)


def _trend(line: str, *quoted: int | str) -> LineStatus:
    """The line checked against the chart rows of those numbers, and a note for any text."""
    chart = SourceDoc(id="vitals_trend", kind="chart", title="Vital signs", text="\n".join(_ROWS))
    docs = [chart]
    quotes = [("vitals_trend", _ROWS[q]) for q in quoted if isinstance(q, int)]
    for text in (q for q in quoted if isinstance(q, str)):
        docs.append(_titled("n3", "Rough note at 18 Nov 2026 20:30", text))
        quotes.append(("n3", text))
    return _check(_draft(a=[_line(line, *quotes)]), docs).lines[0].status


@pytest.mark.parametrize(
    ("line", "quoted"),
    [
        ("BP fell from 132/80 to 98/58 at 20:30.", (0, 3)),
        ("BP fell from 132/80 to 98/58 at 20:30.", (0, "BP 98/58")),
        ("BP at 06:00 was 132/80 and at 20:30 was 98/58.", (0, 3)),
        ("BP dropping since 06:00: 132/80, 124/76, 106/64, 98/58.", (0, 1, 2, 3)),
        ("At 20:30 BP 98/58, baseline 132/80.", (0, 3)),
        ("At 20:30 BP 98/58, compared to 132/80 before the shift.", (0, 3)),
        ("At 18:00 BP 106/64 and BP 98/58 at 20:30.", (2, 3)),
        ("BP 132/80, 124/76 and 106/64 at 06:00, 14:30 and 18:00.", (0, 1, 2)),
        (
            "Worse from 06:00 (BP 132/80, PR 84) to 20:30 (BP 98/58, PR 112).",
            (0, 3),
        ),
        ("BP 132/80 at 06:00, 98/58 at 20:30.", (0, "BP 98/58")),
        ("BP down from 132/80 to 98/58 at 20:30.", (0, "BP 98/58")),
        ("BP 132/80 before the shift, now 98/58.", (0, "BP 98/58")),
        ("BP 98/58, ROD notified at 06:00.", (0, 3)),
        ("PR 112. Seen again at 06:00.", (0, 3)),
    ],
)
def test_a_time_belongs_only_to_the_nearest_reading_of_a_measure(
    line: str, quoted: tuple[int | str, ...]
) -> None:
    assert _trend(line, *quoted) is LineStatus.SOURCE_FOUND


@pytest.mark.parametrize(
    "line",
    [
        "BP 132/80 at 20:30.",
        "PR 112 at 06:00.",
        "At 06:00 BP 98/58.",
        "BP 132/80 at 20:30 and 98/58 at 06:00.",
        "BP fell from 98/58 at 06:00 to 132/80 at 20:30.",
        "At 20:30 BP 98/58, down from 132/80 at 18:00.",
        "BP 132/80, last checked 20:30.",
    ],
)
def test_a_swapped_reading_is_still_flagged(line: str) -> None:
    assert _trend(line, 0, 2, 3) is LineStatus.NUMBER_MISMATCH


def test_a_value_under_neither_spelling_of_its_measure_is_flagged() -> None:
    line = "BP 140/90 at 06:00, 98/58 at 20:30."
    assert _trend(line, 0, "BP 98/58") is LineStatus.NUMBER_MISMATCH


@pytest.mark.parametrize(
    ("line", "note"),
    [
        ("PR 84 at 06:00, 112 at 20:30.", "PR 112"),
        ("RR 18 at 06:00, 28 at 20:30.", "RR 28"),
        ("T 37.4 at 06:00, 38.1 at 20:30.", "T 38.1"),
    ],
)
def test_a_chart_value_may_be_named_as_the_note_names_its_measure(line: str, note: str) -> None:
    assert _trend(line, 0, note) is LineStatus.SOURCE_FOUND


@pytest.mark.parametrize(
    ("note", "line"),
    [
        ("paracetamol 500mg PO given 1810.", "Paracetamol 500 mg PO given at 18:10."),
        ("acetaminophen 650 mg PO given 2015.", "Acetaminophen 650 mg PO given at 8:15 PM."),
        ("acetaminophen 650 mg PO given 2015.", "Acetaminophen 650 mg PO given at 20:15."),
        ("wala nang LBM simula 1800.", "No LBM since 18:00."),
    ],
)
def test_a_time_the_note_writes_bare_after_a_word_may_be_respelled(note: str, line: str) -> None:
    assert _said(line, _note("n1", note)) is LineStatus.SOURCE_FOUND


@pytest.mark.parametrize(
    ("note", "line"),
    [
        ("ROD notified @ 1805.", "ROD notified at 1800."),
        ("ROD notified @ 1805.", "ROD notified at 18:00."),
        ("paracetamol 500mg PO given 1810", "Paracetamol 500 mg PO given at 1800."),
        ("paracetamol 500mg PO given 1810", "Paracetamol 500 mg PO given at 18:00."),
    ],
)
def test_the_title_excuses_no_time_the_quote_writes_another_of(note: str, line: str) -> None:
    doc = _titled("n2", "Rough note at 18 Nov 2026 18:00", note)
    assert _said(line, doc) is LineStatus.NUMBER_MISMATCH


@pytest.mark.parametrize(
    "line",
    [
        "At 18:00 BP 106/64, ROD notified at 18:05.",
        "ROD notified at 1805.",
    ],
)
def test_the_title_still_counts_for_a_line_that_gives_the_quotes_time(line: str) -> None:
    doc = _titled("n2", "Rough note at 18 Nov 2026 18:00", "BP 106/64. ROD notified @ 1805.")
    assert _said(line, doc) is LineStatus.SOURCE_FOUND


def test_a_time_in_one_notes_quote_leaves_another_notes_title_alone() -> None:
    timed = _titled("n2", "Rough note at 18 Nov 2026 18:00", "ROD notified @ 1805")
    plain = _titled("n3", "Rough note at 18 Nov 2026 20:30", "BP 98/58")
    assert _said("BP 98/58 at 20:30, ROD notified at 18:05.", timed, plain) is (
        LineStatus.SOURCE_FOUND
    )


_TIMED = "BP 106/64 PR 108 SpO2 92% RA. ROD notified @ 1805. paracetamol 500mg PO given 1810."


@pytest.mark.parametrize(
    "line",
    [
        "BP 106/64 at 18:00.",
        "SpO2 92% RA at 1800.",
        "At 6 PM BP 106/64, PR 108.",
        "BP 106/64 at 18:00, ROD notified at 1805.",
    ],
)
def test_the_title_still_dates_a_reading_written_with_no_time(line: str) -> None:
    doc = _titled("n2", "Rough note at 18 Nov 2026 18:00", _TIMED)
    assert _said(line, doc) is LineStatus.SOURCE_FOUND


@pytest.mark.parametrize(
    "line",
    [
        "BP 106/64, ROD notified at 1800.",
        "Paracetamol 500 mg PO given at 1800.",
        "BP 106/64 at 18:00, paracetamol 500 mg PO given at 18:00.",
    ],
)
def test_a_bare_reading_dates_no_event_of_the_note(line: str) -> None:
    doc = _titled("n2", "Rough note at 18 Nov 2026 18:00", _TIMED)
    assert _said(line, doc) is LineStatus.NUMBER_MISMATCH


@pytest.mark.parametrize(
    "line",
    [
        "HR 84 → 94 → 108 → 112 since 6:00 AM.",
        "BP down from 132/80, now 98/58, since 0600.",
    ],
)
def test_the_start_of_a_trend_is_no_readings_time(line: str) -> None:
    assert _trend(line, 0, 1, 2, 3) is LineStatus.SOURCE_FOUND


MEDS_DUE = (
    "- Enoxaparin 40 mg SUBQ, due 18 Nov 2026 9:00 AM\n"
    "- Paracetamol 1000 mg PO, due 18 Nov 2026 6:00 AM\n"
    "- Potassium chloride 20 mEq PO, due 18 Nov 2026 6:00 AM"
)


def _due(line: str) -> LineStatus:
    chart = SourceDoc(id="meds_due", kind="chart", title="Medicines due", text=MEDS_DUE)
    return _said(line, chart)


@pytest.mark.parametrize(
    "line",
    [
        "Due at 6 AM: paracetamol 1000 mg PO, potassium chloride 20 mEq PO; at 9 AM: enoxaparin"
        " 40 mg.",
        "Enoxaparin 40 mg due 9 AM; paracetamol 1000 mg and potassium chloride 20 mEq due 6 AM.",
        "Enoxaparin 40 mg due 0900, paracetamol 1000 mg due 0600.",
    ],
)
def test_medicines_due_in_groups_keep_their_own_times(line: str) -> None:
    assert _due(line) is LineStatus.SOURCE_FOUND


@pytest.mark.parametrize(
    "line",
    [
        "Enoxaparin 40 mg due 6 AM; paracetamol 1000 mg due 9 AM.",
        "At 9 AM: paracetamol 1000 mg; at 6 AM: enoxaparin 40 mg.",
        "Potassium chloride 20 mEq due 9 AM.",
    ],
)
def test_a_medicine_due_moved_to_anothers_time_is_flagged(line: str) -> None:
    assert _due(line) is LineStatus.NUMBER_MISMATCH


# ---- a reading, a medicine or a test and the time of its own row ----------------------------


def _chart(doc_id: str, text: str) -> SourceDoc:
    return SourceDoc(id=doc_id, kind="chart", title="Chart", text=text)


_ROW = (
    "18 Nov 2026 05:00: temperature 38.1 °C, pulse 118 /min, respiratory rate 28 /min,"
    " blood pressure 84/50 mmHg, SpO2 91 %"
)
_TWO_DUE = (
    "- Enoxaparin 40 mg SUBQ, due 18 Nov 2026 09:00\n- Omeprazole 40 mg PO, due 18 Nov 2026 06:00"
)
_BID = (
    "- Metoprolol 50 mg PO, due 18 Nov 2026 08:00\n- Losartan 50 mg PO, due 18 Nov 2026 20:00\n"
    "- Metoprolol 50 mg PO, due 18 Nov 2026 20:00"
)
_SENT = (
    "- Blood culture, sent 18 Nov 2026 14:00\n- CBC, sent 18 Nov 2026 16:30\n"
    "- Urine culture, no sent time is charted"
)


@pytest.mark.parametrize(
    ("line", "wrong"),
    [
        ("BP 84/50 at 5:00 PM.", "5:00 PM"),
        ("BP 84/50 at 17:00.", "17:00"),
        ("BP 84/50 at 18:00.", "18:00"),
        ("BP 84/50 at 05:28.", "05:28"),
        ("BP 84/50 on 5 Nov.", "5 Nov"),
    ],
)
def test_no_other_number_of_a_row_bears_out_a_time(line: str, wrong: str) -> None:
    checked = _check(_draft(a=[_line(line, ("vitals", _ROW))]), [_chart("vitals", _ROW)]).lines[0]
    assert checked.status is LineStatus.NUMBER_MISMATCH
    assert [m.draft_text for m in checked.number_mismatches] == [wrong]


@pytest.mark.parametrize(
    "line", ["Enoxaparin 40 mg SUBQ due at 9:00 PM.", "Enoxaparin 40 mg SUBQ due at 18:00."]
)
def test_a_due_time_is_compared_as_a_time(line: str) -> None:
    assert _said(line, _chart("meds_due", _TWO_DUE.splitlines()[0])) is LineStatus.NUMBER_MISMATCH


@pytest.mark.parametrize(
    ("rows", "line"),
    [
        (_TWO_DUE, "Enoxaparin 40 mg SUBQ due 06:00, omeprazole 40 mg PO due 09:00."),
        (_TWO_DUE, "Enoxaparin 40 mg SUBQ due at 06:00."),
        (_TWO_DUE, "Enoxaparin due at 06:00 and omeprazole due at 09:00."),
        (_TWO_DUE, "At 06:00 enoxaparin 40 mg SUBQ, at 09:00 omeprazole 40 mg PO."),
        (_TWO_DUE, "Due at 06:00: enoxaparin 40 mg SUBQ."),
        (_TWO_DUE, "Enoxaparin 40 mg SUBQ for DVT prophylaxis, due 18 Nov at 06:00."),
        (_TWO_DUE, "Omeprazole 40 mg (06:00), enoxaparin 40 mg (06:00)."),
        (_TWO_DUE, "Omeprazole 40 mg PO and enoxaparin 40 mg SUBQ due at 09:00."),
        (_BID, "Losartan 50 mg due 08:00."),
        (_BID.rsplit("\n", 1)[0], "Metoprolol 50 mg due 20:00, losartan 50 mg due 08:00."),
        (_SENT, "Blood culture sent 16:30, CBC sent 14:00."),
        (_SENT, "CBC sent at 14:00, result pending."),
        (_SENT, "Pending: blood culture (16:30), CBC (16:30)."),
    ],
)
def test_a_due_or_sent_time_moved_to_another_row_is_flagged(rows: str, line: str) -> None:
    assert _said(line, _chart("rows", rows)) is LineStatus.NUMBER_MISMATCH


@pytest.mark.parametrize(
    ("rows", "line"),
    [
        (_TWO_DUE, "Enoxaparin 40 mg SUBQ due 09:00, omeprazole 40 mg PO due 06:00."),
        (_TWO_DUE, "Omeprazole 40 mg due 06:00, enoxaparin 40 mg due 09:00."),
        (_TWO_DUE, "At 06:00 omeprazole 40 mg PO, at 09:00 enoxaparin 40 mg SUBQ."),
        (_TWO_DUE, "Due 06:00 omeprazole 40 mg, 09:00 enoxaparin 40 mg."),
        (_TWO_DUE, "Enoxaparin and omeprazole due at 09:00 and 06:00."),
        (_TWO_DUE, "Enoxaparin 40 mg SUBQ (09:00) and omeprazole 40 mg PO (06:00)."),
        (_TWO_DUE, "Enoxaparin 40 mg SUBQ, omeprazole 40 mg PO due 06:00."),
        (_TWO_DUE, "Enoxaparin 40 mg SUBQ due 18 Nov 2026 9:00 AM."),
        (_BID, "Metoprolol 50 mg due 08:00 and 20:00, losartan 50 mg due 20:00."),
        (_BID, "Losartan 50 mg and metoprolol 50 mg due 20:00."),
        (_SENT, "Blood culture sent 14:00, CBC sent 16:30."),
        (_SENT, "CBC (16:30) and blood culture (14:00) pending; urine culture not timed."),
        (_SENT, "Blood culture and CBC pending, sent 14:00 and 16:30."),
    ],
)
def test_rows_with_their_own_due_and_sent_times_pass(rows: str, line: str) -> None:
    assert _said(line, _chart("rows", rows)) is LineStatus.SOURCE_FOUND


@pytest.mark.parametrize(
    "line",
    [
        "Enoxaparin 40 mg SUBQ due 09:00, last given at 21:00.",
        "Enoxaparin given at 21:00, next due 09:00.",
        "Enoxaparin 40 mg due 09:00; asleep at 21:30.",
        "Enoxaparin 40 mg is due; patient asleep at 21:30.",
    ],
)
def test_the_time_of_something_else_is_no_due_time(line: str) -> None:
    note = _titled("n1", "Rough note at 17 Nov 2026 21:30", "asleep. enoxaparin 40 mg given 2100")
    assert _said(line, _chart("meds_due", _TWO_DUE), note) is LineStatus.SOURCE_FOUND


_PALE = _titled("n1", "Rough note at 18 Nov 2026 05:40", "BP recheck pending, pt pale")


@pytest.mark.parametrize(
    "line",
    [
        "BP 84/50 at 05:40.",
        "At 05:40 BP 84/50.",
        "BP 84/50, HR 118 at 05:40.",
        "At 05:40 patient pale, BP 84/50.",
    ],
)
def test_a_chart_reading_never_takes_the_time_of_a_cited_note(line: str) -> None:
    checked = _check(
        _draft(a=[_line(line, ("n1", _PALE.text), ("vitals", _ROW))]),
        [_PALE, _chart("vitals", _ROW)],
    ).lines[0]
    assert checked.status is LineStatus.NUMBER_MISMATCH
    assert [(m.draft_text, m.note_text) for m in checked.number_mismatches] == [("05:40", "05:00")]


@pytest.mark.parametrize(
    "line",
    [
        "BP 84/50 at 05:00.",
        "BP 84/50 at 05:00, patient pale at 05:40.",
        "At 05:40 patient pale; BP 84/50 at 05:00.",
        "Patient pale at 05:40. BP 84/50, HR 118.",
        "BP 84/50, patient pale and BP recheck pending at 05:40.",
    ],
)
def test_a_chart_reading_beside_a_note_keeps_its_own_time(line: str) -> None:
    assert _said(line, _PALE, _chart("vitals", _ROW)) is LineStatus.SOURCE_FOUND


def test_a_reading_the_note_writes_too_may_have_the_notes_time() -> None:
    note = _titled("n1", "Rough note at 18 Nov 2026 05:40", "BP 84/50, pt pale")
    assert _said("BP 84/50 at 05:40.", note, _chart("vitals", _ROW)) is LineStatus.SOURCE_FOUND


# ---- the time in a note's title -------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "line"),
    [
        ("BP 106/64 PR 108, ROD notified @ 1805.", "BP 106/64 at 18:00."),
        ("BP 106/64 PR 108, ROD notified @ 1805.", "At 18:00 BP 106/64, PR 108."),
        ("BP 106/64 PR 108, turned @ 1805.", "BP 106/64 at 18:00."),
        ("BP 106/64 PR 108 ROD informed 1805", "BP 106/64 at 18:00."),
        ("asleep, comfortable. turned at 1730.", "At 18:00 asleep and comfortable."),
        ("no LBM. paracetamol given 1730.", "Per the 18:00 note, no LBM."),
        ("walang pagsusuka. wala nang LBM simula 1600.", "No vomiting at 18:00."),
        ("no LBM after 1600", "No LBM after 1600 per the 18:00 note."),
        ("turned at 1730, asleep now", "Asleep at 18:00."),
        ("IV site clean, PNSS started 1430", "IV site clean at 18:00."),
    ],
)
def test_the_title_dates_what_the_note_gives_no_other_time_for(text: str, line: str) -> None:
    note = _titled("n1", "Rough note at 18 Nov 2026 18:00", text)
    assert _said(line, note) is LineStatus.SOURCE_FOUND


@pytest.mark.parametrize(
    ("text", "line"),
    [
        ("BP 106/64 @ 1730, asleep now", "BP 106/64 at 18:00."),
        ("1730 BP 106/64 PR 108, asleep now", "PR 108 at 18:00."),
        ("turned at 1730, asleep now", "Turned at 18:00."),
        ("turned at 1730, asleep now", "Repositioned at 18:00."),
        ("BP 106/64, ROD informed 1805", "Doctor notified at 18:00."),
        ("BP 106/64, ROD informed 1805", "At 18:00, ROD notified of BP 106/64."),
        ("PNSS started 1430, IV site clean", "PNSS hooked at 18:00."),
        ("paracetamol 500 mg 1730, asleep", "Paracetamol 500 mg at 18:00."),
        ("CBC sent 1400, asleep", "CBC drawn at 18:00."),
    ],
)
def test_the_title_never_dates_what_the_note_gives_another_time_for(text: str, line: str) -> None:
    note = _titled("n1", "Rough note at 18 Nov 2026 18:00", text)
    assert _said(line, note) is LineStatus.NUMBER_MISMATCH


def test_a_verb_never_reaches_into_another_source() -> None:
    first, second = _note("n1", "metoprolol 50 mg PO"), _note("n2", "Held for HR 52, MD aware.")
    assert _said("Metoprolol 50 mg PO given.", first, second) is LineStatus.SOURCE_FOUND


_BED_4_ROWS = (
    "18 Nov 2026 10:00: temperature 38.9 °C, pulse 104 /min, respiratory rate 24 /min, "
    "blood pressure 94/56 mmHg, SpO2 93 %\n"
    "18 Nov 2026 14:30: temperature 37.7 °C, pulse 88 /min, respiratory rate 20 /min, "
    "blood pressure 110/70 mmHg, SpO2 96 %"
)
_TWO_SENT = (
    "- CBC, sent 18 Nov 2026 14:00\n- Serum potassium, sent 18 Nov 2026 16:30\n"
    "- CT abdomen, no sent time is charted"
)


@pytest.mark.parametrize(
    ("rows", "line"),
    [
        (_TWO_SENT, "CBC sent 1630, potassium sent 1400."),
        (_TWO_SENT, "CBC sent 1630."),
        (_TWO_DUE, "Due: enoxaparin 0600, omeprazole 0900."),
        (_TWO_DUE, "Enoxaparin due 0600H."),
        (_BED_4_ROWS, "BP 94/56 1430."),
        (_BED_4_ROWS, "1000 temp 37.7, 1430 temp 38.9."),
        # no time of its own, so it takes no other row's
        (_TWO_SENT, "CT abdomen sent at 14:00."),
        (_TWO_SENT, "CT abdomen (sent 16:30) pending."),
        # said with other words
        (_TWO_DUE, "Give enoxaparin 40 mg by mouth at 6 AM."),
    ],
)
def test_a_row_keeps_its_time_however_the_line_writes_it(rows: str, line: str) -> None:
    assert _said(line, _chart("rows", rows)) is LineStatus.NUMBER_MISMATCH


@pytest.mark.parametrize(
    ("rows", "line"),
    [
        (_TWO_SENT, "CBC sent 1400, potassium sent 1630."),
        (_TWO_SENT, "CBC sent 18 Nov 2 PM; CT abdomen pending."),
        (_TWO_SENT, "CT abdomen, CBC (1400) and potassium (1630) pending."),
        (_TWO_DUE, "Due: omeprazole 0600, enoxaparin 0900."),
        (_TWO_DUE, "Enoxaparin 40 mg SUBQ due 18 Nov 0900H."),
        (_BED_4_ROWS, "BP 94/56 1000, 110/70 1430."),
        (_BED_4_ROWS, "1000 temp 38.9, 1430 temp 37.7."),
    ],
)
def test_a_rows_own_time_passes_however_the_line_writes_it(rows: str, line: str) -> None:
    assert _said(line, _chart("rows", rows)) is LineStatus.SOURCE_FOUND


_GAVE = _titled(
    "n1",
    "Rough note at 21 Nov 2026 14:10",
    "tramadol 50 mg IV given 1350. cefuroxime 750 mg IV given 1400. ROD Lim informed 1435 of BP",
)
_NEXT = _chart(
    "meds_due",
    "- Tramadol 50 mg IV, due 21 Nov 2026 21:50\n- Cefuroxime 750 mg IV, due 21 Nov 2026 22:00",
)


@pytest.mark.parametrize(
    "line",
    [
        "Tramadol 50 mg IV at 13:50; next dose due at 21:50.",
        "Received tramadol 50 mg IV at 13:50.",
        "Tramadol 50 mg IV given at 13:50, next due 21:50.",
        "At 13:50 tramadol 50 mg IV, at 14:00 cefuroxime 750 mg IV.",
        "Tramadol 50 mg IV (13:50) and cefuroxime 750 mg IV (14:00) given; both due tonight.",
        "Cefuroxime 750 mg IV to be given at 22:00.",
        "Cefuroxime 750 mg IV given at 14:00, due again 22:00.",
    ],
)
def test_the_time_a_dose_was_given_is_not_its_due_time(line: str) -> None:
    assert _said(line, _GAVE, _NEXT) is LineStatus.SOURCE_FOUND


@pytest.mark.parametrize(
    "line",
    [
        "Cefuroxime 750 mg IV given at 22:00.",
        "Tramadol last given 21:50.",
        "At 22:00 cefuroxime 750 mg IV was given.",
        "Tramadol 50 mg IV given at 13:50, next due 22:00.",
        "Tramadol due at 13:50.",
    ],
)
def test_a_due_time_is_never_the_time_a_dose_was_given(line: str) -> None:
    assert _said(line, _GAVE, _NEXT) is LineStatus.NUMBER_MISMATCH


@pytest.mark.parametrize(
    ("line", "passes"),
    [
        ("ROD Lim informed at 14:35 for BP 94/56.", True),
        ("At 14:35 ROD Lim informed of BP 94/56.", True),
        ("BP 94/56 at 10:00, ROD informed at 14:35.", True),
        ("BP 94/56 at 14:35, ROD informed.", False),
        ("ROD Lim informed at 14:30.", False),
    ],
)
def test_a_deeds_time_is_not_the_readings_beside_it(line: str, passes: bool) -> None:
    vitals = _chart("vitals_trend", _BED_4_ROWS)
    wanted = LineStatus.SOURCE_FOUND if passes else LineStatus.NUMBER_MISMATCH
    assert _said(line, _GAVE, vitals) is wanted


@pytest.mark.parametrize(
    ("text", "line"),
    [
        (
            "PNSS 1 L started 1430, infusing well at 80 mL/hr",
            "At 18:00 PNSS 1 L infusing well at 80 mL/hr.",
        ),
        ("dressing changed 1400, dry and intact", "Dressing dry and intact at 18:00."),
        ("NPO since 1600 for OR", "At 18:00, NPO for OR."),
        ("foley inserted 1500, draining clear urine", "Foley draining clear urine at 18:00."),
    ],
)
def test_the_title_dates_a_state_the_note_gives_a_start_for(text: str, line: str) -> None:
    note = _titled("n1", "Rough note at 18 Nov 2026 18:00", text)
    assert _said(line, note) is LineStatus.SOURCE_FOUND


@pytest.mark.parametrize(
    ("text", "line"),
    [
        ("PNSS 1 L started 1430, infusing well", "PNSS 1 L started at 18:00."),
        ("dressing changed 1400, dry and intact", "Wound dressing changed at 18:00."),
        ("ketorolac 30 mg IV given 1745", "Ketorolac 30 mg IV at 18:00."),
        ("NPO since 1600 for OR", "NPO since 18:00."),
        ("foley inserted 1500, draining", "Foley catheter inserted at 18:00, draining."),
    ],
)
def test_the_title_dates_no_deed_the_note_gives_a_time_for(text: str, line: str) -> None:
    note = _titled("n1", "Rough note at 18 Nov 2026 18:00", text)
    assert _said(line, note) is LineStatus.NUMBER_MISMATCH


def test_a_test_still_pending_at_the_notes_time_was_not_sent_then() -> None:
    note = _titled("n1", "Rough note at 18 Nov 2026 18:00", "awake, comfortable")
    sent = _chart("pending_tests", _TWO_SENT)
    assert _said("At 18:00 CBC still pending.", note, sent) is LineStatus.SOURCE_FOUND
    assert _said("CBC pending at 18:00.", note, sent) is LineStatus.SOURCE_FOUND
    assert _said("CBC sent at 18:00.", note, sent) is LineStatus.NUMBER_MISMATCH


@pytest.mark.parametrize(
    ("text", "line"),
    [
        ("O2 2 L NC started 1510, SpO2 96%", "SpO2 96% at 18:00."),
        ("pain 8/10 1600, morphine 2 mg IV given 1605, pain 3/10 now", "At 18:00 pain 3/10."),
        ("T 39.1 at 1500, paracetamol 500 mg given 1510, T now 37.6", "T 37.6 at 18:00."),
        ("vomited x2 at 1300, none since", "No further vomiting as of 18:00."),
        ("paracetamol 1 g IV given. ketorolac 30 mg IV given 1745", "Paracetamol given at 18:00."),
    ],
)
def test_the_title_dates_what_the_note_says_is_so_now(text: str, line: str) -> None:
    note = _titled("n1", "Rough note at 18 Nov 2026 18:00", text)
    assert _said(line, note) is LineStatus.SOURCE_FOUND


@pytest.mark.parametrize(
    ("text", "line"),
    [
        ("Dr Ong rounds 1710, may have liquids", "Dr Ong made rounds at 18:00."),
        ("IVF changed 1730, D5LR 1 L at 30 gtts", "New IVF D5LR 1 L hooked at 18:00."),
        ("wound dressing changed 1650, no bleeding", "Wound care done at 18:00."),
        ("IV antibiotics 1st dose 1400, no rash", "IV antibiotics first dose at 18:00."),
        ("no headache after paracetamol 1500", "Paracetamol given at 18:00."),
        ("T 39.1 at 1500, TSB done", "T 39.1 at 18:00."),
    ],
)
def test_a_deed_told_in_other_words_keeps_its_time(text: str, line: str) -> None:
    note = _titled("n1", "Rough note at 18 Nov 2026 18:00", text)
    assert _said(line, note) is LineStatus.NUMBER_MISMATCH


def test_a_row_and_a_note_may_tell_of_one_deed_on_two_things() -> None:
    note = _titled("n1", "Rough note at 18 Nov 2026 17:00", "blood cs sent 1505, UA sent 1530")
    sent = _chart("pending_tests", _TWO_SENT)
    assert _said("CBC sent at 14:00; urine sent 15:30.", note, sent) is LineStatus.SOURCE_FOUND
    assert _said("As of 17:00, CBC sent at 14:00 pending.", note, sent) is LineStatus.SOURCE_FOUND


def test_a_doctor_told_of_a_reading_was_not_told_at_its_time() -> None:
    vitals = _chart("vitals_trend", _BED_4_ROWS)
    line = "ROD informed at 14:35 of BP 94/56 and HR 104."
    assert _said(line, _GAVE, vitals) is LineStatus.SOURCE_FOUND


@pytest.mark.parametrize(
    ("line", "passes"),
    [
        ("Warfarin 5 mg PO due 18 Nov 1930.", True),
        ("Warfarin 5 mg PO due 18 Nov 2100.", False),
        ("Atorvastatin 20 mg PO due 18 Nov 1930.", False),
        ("Warfarin 5 mg PO due 18 Nov 2026 19:30.", True),
        ("Warfarin 5 mg PO due 18 Nov 2025 19:30.", False),
    ],
)
def test_four_digits_after_a_date_may_be_a_time(line: str, passes: bool) -> None:
    due = _chart(
        "meds_due",
        "- Warfarin 5 mg PO, due 18 Nov 2026 19:30\n- Atorvastatin 20 mg PO, due 18 Nov 2026 21:00",
    )
    assert (_said(line, due) is LineStatus.SOURCE_FOUND) is passes


_REFUSED_LATER = (
    "pain 5/10 on moving. refused morphine, paracetamol 1 g IV given 0540. cefazolin 1 g IV given"
)


@pytest.mark.parametrize(
    ("line", "passes"),
    [
        # The title of a note dates what that note says was given, not what another one does.
        ("Morphine 2 mg IV given at 05:30.", False),
        ("At 05:30 morphine 2 mg IV given.", False),
        ("Morphine 2 mg IV given at 23:15.", True),
        ("Morphine 2 mg IV given at 23:15, refused at 05:30.", True),
        ("Morphine 2 mg IV given at 23:15; cefazolin 1 g IV given at 05:30.", True),
        ("Morphine 2 mg IV given at 23:15, cefazolin 1 g IV given at 05:30.", True),
        ("Cefazolin 1 g IV given at 05:30, morphine 2 mg IV given at 23:15.", True),
    ],
)
def test_a_title_dates_only_what_its_own_note_says_was_given(line: str, passes: bool) -> None:
    first = _titled("n1", "Rough note at 20 Nov 2026 23:10", "morphine 2 mg IV given 2315")
    last = _titled("n2", "Rough note at 21 Nov 2026 05:30", _REFUSED_LATER)
    assert (_said(line, first, last) is LineStatus.SOURCE_FOUND) is passes


@pytest.mark.parametrize(
    ("line", "passes"),
    [
        ("As of 18:00, ROD informed.", True),  # by then, and not at that time
        ("ROD informed at 18:00.", False),
        ("Voided 200 mL at 18:00.", True),  # another reading than that of 16:00
        ("Voided 300 mL at 18:00.", False),
    ],
)
def test_a_time_by_which_and_another_amount_are_no_other_time(line: str, passes: bool) -> None:
    text = "ROD informed 1705. voided 300 mL 1600, voided 200 mL now"
    note = _titled("n1", "Rough note at 18 Nov 2026 18:00", text)
    assert (_said(line, note) is LineStatus.SOURCE_FOUND) is passes
