"""The LangGraph agent against the one written by hand: same calls, same rows, same draft.

Both read a real `ChartToolbox` over one demo case. Only the model is scripted.
"""

import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from nursing_agent_lg.graph import Start, memory_checkpointer, run_thread
from nursing_agent_lg.graph import run_agent as run_langgraph
from nursing_core.agent.fakes import ScriptedAgentModel
from nursing_core.agent.loop import agent_opening
from nursing_core.agent.loop import run_agent as run_by_hand
from nursing_core.agent.toolbox import ChartToolbox
from nursing_core.agent.tools import ToolName, ToolSpec
from nursing_core.clock import FixedClock
from nursing_core.demo import DEMO_FACILITIES, load_demo_cases
from nursing_core.domain.agent import (
    AgentLimits,
    AgentRun,
    AgentStop,
    AgentTurn,
    ToolCall,
    ToolOutcome,
)
from nursing_core.domain.audit import AuditSource
from nursing_core.domain.errors import InvalidModelOutput, NoteUnsendable
from nursing_core.domain.grants import Caller
from nursing_core.domain.handoff import (
    Handoff,
    ModelHandoffDraft,
    ModelHandoffLine,
    ModelSourceQuote,
)
from nursing_core.domain.notes import GenerationInfo, RoughNote
from nursing_core.domain.patient import PatientRecord, PatientSummary
from nursing_core.domain.shifts import ShiftRef
from nursing_core.domain.users import Role
from nursing_core.pipeline.handoff import check_handoff
from nursing_core.pipeline.redact import RedactionSession
from nursing_core.pipeline.sources import SourcePack
from nursing_core.ports import AgentModel, Clock, Toolbox
from nursing_core.storage.audit import MemoryAuditLog

CASE = load_demo_cases()[0]
FACILITY = next(f for f in DEMO_FACILITIES if f.key == CASE.facility_key)
START = datetime(2026, 11, 12, 8, 0, tzinfo=UTC)
PROMPT = "handoff-v1"
NOTE_AND_VITALS = (("t1", "shift_notes"), ("t2", "vitals_trend"))

type Agent = Callable[..., Awaitable[AgentRun]]

both_agents = pytest.mark.parametrize(
    "agent", [run_by_hand, run_langgraph], ids=["by hand", "langgraph"]
)


class _Clock:
    """A clock you move by hand."""

    def __init__(self) -> None:
        self.at = START

    def now(self) -> datetime:
        return self.at

    def move(self, seconds: float) -> None:
        self.at += timedelta(seconds=seconds)


class _JumpingClock(_Clock):
    """Every look at it is 100 seconds after the one before."""

    def now(self) -> datetime:
        at = self.at
        self.move(100)
        return at


class _Reader:
    """A `ChartReader` over one demo case."""

    def __init__(self, note_text: str | None = None, error: Exception | None = None) -> None:
        note = CASE.rough_note
        self.note = note if note_text is None else note.model_copy(update={"text": note_text})
        self.error = error
        self.record = PatientRecord(
            summary=PatientSummary(
                id=CASE.patient_id,
                display_name=CASE.display_name,
                age=CASE.age,
                sex=CASE.sex,
                ward=CASE.ward,
                bed_label=CASE.bed_label,
                facility_key=CASE.facility_key,
            ),
            encounter_id=note.encounter_id,
            identity=CASE.patient,
            context=CASE.context,
            facility=FACILITY,
        )

    async def patient(self, encounter_id: UUID) -> PatientRecord:
        if self.error is not None:
            raise self.error
        return self.record

    async def shift_notes(
        self, encounter_id: UUID, shift: ShiftRef, *, persona: bool
    ) -> list[RoughNote]:
        return [self.note]

    async def latest_handoff(self, encounter_id: UUID, *, persona: bool) -> Handoff | None:
        return None


class _Toolbox:
    """The real toolbox, keeping each call it got and taking `seconds` over each."""

    def __init__(self, inner: ChartToolbox, clock: _Clock, seconds: float) -> None:
        self._inner = inner
        self._clock = clock
        self._seconds = seconds
        self.calls: list[tuple[str, dict[str, Any]]] = []

    @property
    def specs(self) -> tuple[ToolSpec, ...]:
        return self._inner.specs

    async def call(self, name: str, arguments: Mapping[str, Any]) -> ToolOutcome:
        self.calls.append((name, dict(arguments)))
        self._clock.move(self._seconds)
        return await self._inner.call(name, arguments)


@dataclass
class _Door:
    """One run's own toolbox, audit log, redaction session and clock."""

    toolbox: _Toolbox
    audit: MemoryAuditLog
    session: RedactionSession
    clock: _Clock


def _door(
    *,
    note_text: str | None = None,
    reader_error: Exception | None = None,
    names: tuple[ToolName, ...] = tuple(n for n in ToolName if n != "latest_handoff_draft"),
    seconds_per_call: float = 0,
    clock: _Clock | None = None,
) -> _Door:
    reader = _Reader(note_text, reader_error)
    audit = MemoryAuditLog(FixedClock(START))
    session = RedactionSession(CASE.patient)
    clock = clock or _Clock()
    caller = Caller(
        user_id=UUID(int=1),
        role=Role.STAFF_NURSE,
        facility_key=CASE.facility_key,
        persona=True,
        encounter_id=reader.record.encounter_id,
        shift=CASE.rough_note.shift,
        source=AuditSource.MCP,
    )
    inner = ChartToolbox(reader, audit, caller, lambda _: session, FixedClock(START), names)
    return _Door(_Toolbox(inner, clock, seconds_per_call), audit, session, clock)


def _generation() -> GenerationInfo:
    return GenerationInfo(
        provider="fake",
        model="fake-model",
        prompt_version=PROMPT,
        input_tokens=10,
        output_tokens=5,
        cost_usd=Decimal("0.001"),
        latency_ms=3,
    )


def _tool_turn(*calls: tuple[str, str], **arguments: str) -> AgentTurn:
    asked = [ToolCall(id=i, name=name, arguments=arguments) for i, name in calls]
    return AgentTurn(
        blocks=[
            {"type": "thinking", "thinking": "let me look", "signature": "sig-abc=="},
            *(
                {"type": "tool_use", "id": c.id, "name": c.name, "input": c.arguments}
                for c in asked
            ),
        ],
        tool_calls=asked,
        output=None,
        generation=_generation(),
    )


def _draft() -> ModelHandoffDraft:
    def line(text: str, source_id: str, quote: str) -> ModelHandoffLine:
        return ModelHandoffLine(
            text=text,
            sources=[ModelSourceQuote(source_id=source_id, quote=quote)],
            own_wording=False,
        )

    return ModelHandoffDraft(
        situation=[line("BP 90/60, HR 112.", "n1", "BP 90/60 HR 112")],
        background=[line("Penicillin allergy.", "allergies", "penicillin")],
        assessment=[],
        recommendation=[],
    )


def _answer_turn() -> AgentTurn:
    return AgentTurn(
        blocks=[{"type": "text", "text": "{}"}],
        tool_calls=[],
        output=_draft(),
        generation=_generation(),
    )


def _script() -> list[AgentTurn | Exception]:
    return [
        _tool_turn(*NOTE_AND_VITALS),
        _tool_turn(("t3", "lookup_term"), term="hilo"),
        _tool_turn(("t4", "allergies")),
        _answer_turn(),
    ]


async def _run(
    agent: Agent,
    model: AgentModel,
    toolbox: Toolbox,
    *,
    limits: AgentLimits | None = None,
    clock: Clock | None = None,
) -> AgentRun:
    return await agent(
        model,
        toolbox,
        agent_opening(),
        prompt_version=PROMPT,
        limits=limits or AgentLimits(),
        clock=clock or _Clock(),
    )


@pytest.mark.asyncio
async def test_both_agents_make_the_same_calls_rows_and_draft() -> None:
    seen: list[tuple[Any, ...]] = []
    for agent in (run_by_hand, run_langgraph):
        door = _door()
        model = ScriptedAgentModel(_script())
        run = await _run(agent, model, door.toolbox, clock=door.clock)
        assert run.output is not None
        draft = check_handoff(
            run.output, SourcePack(run.docs), door.session, FACILITY.units, FACILITY.locale
        )
        seen.append((model.requests, door.toolbox.calls, door.audit.events, run, draft))
    by_hand, by_graph = seen
    assert by_graph[0] == by_hand[0]  # the requests the model got
    # Equal models can still differ in what is sent: the order of a dict's keys, say.
    assert [r.model_dump_json().encode() for r in by_graph[0]] == [
        r.model_dump_json().encode() for r in by_hand[0]
    ]
    assert by_graph[1] == by_hand[1]  # the tool calls
    assert by_graph[2] == by_hand[2]  # the audit rows, whole
    assert by_graph[3] == by_hand[3]  # the run
    assert by_graph[4] == by_hand[4]  # the checked draft
    requests, calls, rows, run, draft = by_graph
    assert [name for name, _ in calls] == [
        "shift_notes",
        "vitals_trend",
        "lookup_term",
        "allergies",
    ]
    assert len(rows) == 4
    assert requests[-1].messages[1].blocks[0]["signature"] == "sig-abc=="
    assert [doc.id for doc in run.docs][:2] == ["n1", "vitals_trend"]
    assert draft.lines


@pytest.mark.asyncio
async def test_both_agents_meet_a_deadline_at_the_same_point() -> None:
    # Every look at the clock moves it, so a deadline met mid-run also shows that both look as
    # often.
    seen: list[tuple[Any, ...]] = []
    for agent in (run_by_hand, run_langgraph):
        door = _door()
        model = ScriptedAgentModel(_script())
        run = await _run(
            agent, model, door.toolbox, limits=AgentLimits(deadline_s=250), clock=_JumpingClock()
        )
        seen.append((run.stop, run.steps, model.requests, door.audit.events))
    by_hand, by_graph = seen
    assert by_graph == by_hand
    stop, steps, requests, rows = by_graph
    assert (stop, steps, len(requests), len(rows)) == (AgentStop.DEADLINE, 2, 2, 3)


@both_agents
@pytest.mark.parametrize(
    ("limits", "stop", "steps"),
    [
        (AgentLimits(max_steps=2), AgentStop.STEP_CAP, 2),
        (AgentLimits(max_tokens=30), AgentStop.TOKEN_CAP, 2),
        (AgentLimits(max_cost_usd=Decimal("0.0015")), AgentStop.COST_CAP, 2),
        (AgentLimits(deadline_s=60), AgentStop.DEADLINE, 1),
    ],
    ids=["steps", "tokens", "cost", "time"],
)
@pytest.mark.asyncio
async def test_a_run_at_a_limit_has_no_draft(
    agent: Agent, limits: AgentLimits, stop: AgentStop, steps: int
) -> None:
    door = _door(seconds_per_call=60 if stop is AgentStop.DEADLINE else 0)
    model = ScriptedAgentModel(_script())
    run = await _run(agent, model, door.toolbox, limits=limits, clock=door.clock)
    assert (run.stop, run.steps, run.output) == (stop, steps, None)
    assert len(model.requests) == steps
    assert run.generation.cost_usd == Decimal("0.001") * steps


@both_agents
@pytest.mark.parametrize(
    ("limits", "stop"),
    [
        (
            AgentLimits(max_steps=1, max_tokens=1, max_cost_usd=Decimal("0.0001"), deadline_s=1),
            AgentStop.STEP_CAP,
        ),
        (
            AgentLimits(max_tokens=1, max_cost_usd=Decimal("0.0001"), deadline_s=1),
            AgentStop.TOKEN_CAP,
        ),
        (AgentLimits(max_cost_usd=Decimal("0.0001"), deadline_s=1), AgentStop.COST_CAP),
    ],
    ids=["steps first", "then tokens", "then cost"],
)
@pytest.mark.asyncio
async def test_limits_reached_together_are_named_in_order(
    agent: Agent, limits: AgentLimits, stop: AgentStop
) -> None:
    door = _door(seconds_per_call=5)
    model = ScriptedAgentModel(_script())
    run = await _run(agent, model, door.toolbox, limits=limits, clock=door.clock)
    assert run.stop is stop


@both_agents
@pytest.mark.parametrize("max_steps", [1, 30])
@pytest.mark.asyncio
async def test_a_run_at_max_steps_ends_as_the_step_cap(agent: Agent, max_steps: int) -> None:
    door = _door()
    model = ScriptedAgentModel([_tool_turn((f"t{n}", "allergies")) for n in range(max_steps)])
    run = await _run(agent, model, door.toolbox, limits=AgentLimits(max_steps=max_steps))
    assert (run.stop, run.steps) == (AgentStop.STEP_CAP, max_steps)
    assert len(door.toolbox.calls) == max_steps


@both_agents
@pytest.mark.asyncio
async def test_a_long_run_within_its_limits_is_not_cut(agent: Agent) -> None:
    turns = [_tool_turn((f"t{n}", "allergies")) for n in range(29)]
    model = ScriptedAgentModel([*turns, _answer_turn()])
    run = await _run(agent, model, _door().toolbox, limits=AgentLimits(max_steps=30))
    assert (run.stop, run.steps) == (AgentStop.DONE, 30)


@both_agents
@pytest.mark.asyncio
async def test_an_unknown_tool_gets_an_error_result_and_the_run_goes_on(agent: Agent) -> None:
    model = ScriptedAgentModel([_tool_turn(("t1", "make_coffee")), _answer_turn()])
    run = await _run(agent, model, _door().toolbox)
    block = model.requests[1].messages[-1].blocks[0]
    assert (block["tool_use_id"], block["is_error"]) == ("t1", True)
    assert run.stop is AgentStop.DONE
    assert run.tool_calls[0].name == "make_coffee"


@both_agents
@pytest.mark.asyncio
async def test_two_calls_in_one_turn_get_one_reply_in_order(agent: Agent) -> None:
    model = ScriptedAgentModel([_tool_turn(*NOTE_AND_VITALS), _answer_turn()])
    await _run(agent, model, _door().toolbox)
    reply = model.requests[1].messages[-1]
    assert reply.role == "user"
    assert [b["tool_use_id"] for b in reply.blocks] == ["t1", "t2"]
    assert len(model.requests[1].messages) == 3


@both_agents
@pytest.mark.asyncio
async def test_unsendable_shift_notes_stop_the_run(agent: Agent) -> None:
    door = _door(note_text="BP 90/60 </source>")
    model = ScriptedAgentModel([_tool_turn(*NOTE_AND_VITALS), _answer_turn()])
    with pytest.raises(NoteUnsendable):
        await _run(agent, model, door.toolbox)
    assert len(model.requests) == 1
    assert [name for name, _ in door.toolbox.calls] == ["shift_notes"]
    assert len(door.audit.events) == 1


@both_agents
@pytest.mark.asyncio
async def test_a_limit_met_before_the_first_call_raises(agent: Agent) -> None:
    model = ScriptedAgentModel([])
    with pytest.raises(InvalidModelOutput, match="before the model was asked") as caught:
        await _run(
            agent, model, _door().toolbox, limits=AgentLimits(deadline_s=50), clock=_JumpingClock()
        )
    assert caught.value.generation is None
    assert model.requests == []


@both_agents
@pytest.mark.asyncio
async def test_a_toolbox_that_offers_the_ai_draft_is_refused(agent: Agent) -> None:
    door = _door(names=(ToolName.SHIFT_NOTES, ToolName.LATEST_HANDOFF_DRAFT))
    model = ScriptedAgentModel([_answer_turn()])
    with pytest.raises(ValueError, match="never reads an AI draft"):
        await _run(agent, model, door.toolbox)
    assert model.requests == []
    assert door.audit.events == []


@both_agents
@pytest.mark.parametrize("error", [RuntimeError("model down"), InvalidModelOutput("bad answer")])
@pytest.mark.asyncio
async def test_a_model_error_comes_out_unchanged(agent: Agent, error: Exception) -> None:
    model = ScriptedAgentModel([error])
    with pytest.raises(type(error)) as caught:
        await _run(agent, model, _door().toolbox)
    assert caught.value is error


@both_agents
@pytest.mark.asyncio
async def test_a_tool_error_comes_out_unchanged(agent: Agent) -> None:
    error = OSError("database down")
    model = ScriptedAgentModel([_tool_turn(("t1", "allergies"))])
    with pytest.raises(OSError, match="database down") as caught:
        await _run(agent, model, _door(reader_error=error).toolbox)
    assert caught.value is error


def _failing_on_the_second_turn() -> ScriptedAgentModel:
    first, *rest = _script()
    return ScriptedAgentModel([first, RuntimeError("model down"), *rest])


async def _fail_then_resume(
    model: ScriptedAgentModel, door: _Door, *, limits: AgentLimits, wait_seconds: float = 0
) -> AgentRun:
    saver = memory_checkpointer()
    with pytest.raises(RuntimeError, match="model down"):
        await run_thread(
            model,
            door.toolbox,
            Start(agent_opening(), PROMPT, limits),
            clock=door.clock,
            checkpointer=saver,
            thread_id="shift-1",
        )
    door.clock.move(wait_seconds)
    return await run_thread(
        model, door.toolbox, None, clock=door.clock, checkpointer=saver, thread_id="shift-1"
    )


@pytest.mark.asyncio
async def test_resuming_from_a_checkpoint_repeats_no_tool_call(
    caplog: pytest.LogCaptureFixture,
) -> None:
    whole = _door()
    uninterrupted = await _run(run_langgraph, ScriptedAgentModel(_script()), whole.toolbox)
    door = _door()
    model = _failing_on_the_second_turn()
    with caplog.at_level(logging.WARNING):
        run = await _fail_then_resume(model, door, limits=AgentLimits())
    assert run == uninterrupted
    assert door.toolbox.calls == whole.toolbox.calls
    assert door.audit.events == whole.audit.events
    # The failed request is made again as it was, the thinking block's signature included.
    assert model.requests[2] == model.requests[1]
    assert caplog.records == []


@pytest.mark.asyncio
async def test_resuming_an_unknown_thread_says_so_in_plain_words() -> None:
    door = _door()
    with pytest.raises(ValueError, match="no checkpoint to resume"):
        await run_thread(
            ScriptedAgentModel([]),
            door.toolbox,
            None,
            clock=door.clock,
            checkpointer=memory_checkpointer(),
            thread_id="never-started",
        )
    assert door.toolbox.calls == []


@pytest.mark.asyncio
async def test_a_resumed_runs_deadline_counts_from_its_first_start() -> None:
    door = _door()
    model = _failing_on_the_second_turn()
    run = await _fail_then_resume(model, door, limits=AgentLimits(deadline_s=60), wait_seconds=61)
    assert (run.stop, run.steps) == (AgentStop.DEADLINE, 1)
    assert run.generation.cost_usd == Decimal("0.001")
    assert len(model.requests) == 2


class _FailsOnce(_Toolbox):
    """Raises the first time the named tool is called, before it reads anything."""

    def __init__(self, door: _Door, name: str) -> None:
        super().__init__(door.toolbox._inner, door.clock, 0)  # pyright: ignore[reportPrivateUsage]  # the same real toolbox
        self._name: str | None = name

    async def call(self, name: str, arguments: Mapping[str, Any]) -> ToolOutcome:
        if name == self._name:
            self._name = None
            raise OSError("database down")
        return await super().call(name, arguments)


@pytest.mark.asyncio
async def test_resuming_a_turn_that_failed_part_way_runs_its_first_tool_again() -> None:
    door = _door()
    door.toolbox = _FailsOnce(door, "vitals_trend")
    saver = memory_checkpointer()
    model = ScriptedAgentModel(_script())
    with pytest.raises(OSError, match="database down"):
        await run_thread(
            model,
            door.toolbox,
            Start(agent_opening(), PROMPT, AgentLimits()),
            clock=door.clock,
            checkpointer=saver,
            thread_id="shift-1",
        )
    run = await run_thread(
        model, door.toolbox, None, clock=door.clock, checkpointer=saver, thread_id="shift-1"
    )

    assert run.stop is AgentStop.DONE
    # One row for each call the toolbox answered: the first tool of that turn has two.
    assert [row.details["tool"] for row in door.audit.events] == [
        "shift_notes",
        "shift_notes",
        "vitals_trend",
        "lookup_term",
        "allergies",
    ]
    assert [call.name for call in run.tool_calls][:2] == ["shift_notes", "vitals_trend"]


def test_the_checkpoint_serializer_revives_no_other_type() -> None:
    serde = memory_checkpointer().serde
    loaded = serde.loads_typed(serde.dumps_typed(CASE.rough_note))
    assert not isinstance(loaded, RoughNote)
