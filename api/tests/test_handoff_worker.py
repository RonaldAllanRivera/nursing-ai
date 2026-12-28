"""The handoff worker: a handoff job is claimed, read, drafted, checked and saved like a note job,
with the real app and database and a scripted model in place of Claude."""

import json
import logging
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from nursing_api.app import create_app
from nursing_api.providers import HandoffProviders, handoff_model_factory
from nursing_api.settings import Settings
from nursing_api.worker import (
    DEMO_HANDOFF_MODE,
    PACKED_TOOLS,
    HandoffWorker,
)
from nursing_core.agent.fakes import FakeToolbox, ScriptedAgentModel
from nursing_core.agent.tools import AGENT_TOOLS, ToolName
from nursing_core.clock import FixedClock
from nursing_core.domain.agent import (
    AgentTurn,
    SourceDoc,
    ToolCall,
    ToolError,
    ToolOutcome,
)
from nursing_core.domain.audit import AuditSource
from nursing_core.domain.errors import DatabaseWaking, InvalidModelOutput
from nursing_core.domain.grants import Caller
from nursing_core.domain.handoff import (
    Handoff,
    HandoffMode,
    ModelHandoffDraft,
    ModelHandoffLine,
    ModelSourceQuote,
)
from nursing_core.domain.jobs import JobFailure, JobKind, JobStatus
from nursing_core.domain.notes import GenerationInfo, LineStatus
from nursing_core.domain.patient import PatientRecord
from nursing_core.domain.shifts import default_shift
from nursing_core.domain.users import Role
from nursing_core.pipeline.redact import RedactionSession
from nursing_core.ports import AgentModel, Toolbox
from nursing_core.providers.anthropic_agent import AnthropicAgentModel
from nursing_core.providers.replay_agent import AGENT_RECORDINGS_DIR, ReplayAgentModel
from nursing_core.storage import tables
from pydantic import SecretStr
from sqlalchemy import func, select

from .helpers import (
    NOW,
    PH_STAFF,
    MutableClock,
    add_invited_nurse,
    client_for,
    post_note,
    sign_in,
)

TEST_KEY = SecretStr("sk-ant-test-not-real")
NOTE_TEXT = "Awake and calm, zebracanary-note-text."


def generation(cost: str = "0.01", *, provider: str = "anthropic") -> GenerationInfo:
    return GenerationInfo(
        provider=provider,  # type: ignore[arg-type]
        model="claude-haiku-5-5",
        prompt_version="handoff-v1",
        input_tokens=100,
        output_tokens=50,
        cost_usd=Decimal(cost),
        latency_ms=10,
    )


def answer_turn(cost: str = "0.01") -> AgentTurn:
    output = ModelHandoffDraft(
        situation=[
            ModelHandoffLine(
                text="Awake and calm.",
                sources=[ModelSourceQuote(source_id="n1", quote="Awake and calm")],
                own_wording=False,
            )
        ],
        background=[],
        assessment=[],
        recommendation=[],
    )
    return AgentTurn(
        blocks=[{"type": "text", "text": "{}"}],
        tool_calls=[],
        output=output,
        generation=generation(cost),
    )


def tool_turn(cost: str = "0.01") -> AgentTurn:
    call = ToolCall(id="t1", name="shift_notes", arguments={})
    return AgentTurn(
        blocks=[{"type": "tool_use", "id": "t1", "name": "shift_notes", "input": {}}],
        tool_calls=[call],
        output=None,
        generation=generation(cost),
    )


def chart_answers(shift_notes: ToolOutcome | None = None) -> dict[ToolName, ToolOutcome]:
    answers = {
        name: ToolOutcome(
            f"{name.value} text",
            docs=(SourceDoc(id=name.value, kind="chart", title=name.value, text=f"{name} text"),),
        )
        for name in AGENT_TOOLS
    }
    answers[ToolName.SHIFT_NOTES] = shift_notes or ToolOutcome(
        NOTE_TEXT,
        docs=(SourceDoc(id="n1", kind="note", title="note n1", text=NOTE_TEXT),),
    )
    return answers


class ToolboxSpy:
    """A `ToolboxFactory` that hands out one fake toolbox and remembers how it was asked."""

    def __init__(self, toolbox: FakeToolbox | None = None) -> None:
        self.toolbox = toolbox or FakeToolbox(chart_answers())
        self.callers: list[Caller] = []
        self.sessions: list[RedactionSession] = []
        self.names: list[tuple[ToolName, ...]] = []

    def __call__(
        self, caller: Caller, session: RedactionSession, names: Sequence[ToolName]
    ) -> Toolbox:
        self.callers.append(caller)
        self.sessions.append(session)
        self.names.append(tuple(names))
        return self.toolbox


class ModelSpy:
    """An `AgentModelFor` that gives one scripted model, and counts how often it was asked for."""

    def __init__(self, script: list[AgentTurn | Exception]) -> None:
        self.model = ScriptedAgentModel(script)
        self.asked = 0

    def __call__(self, patient: PatientRecord) -> AgentModel:
        del patient
        self.asked += 1
        return self.model


@asynccontextmanager
async def handoff_app(
    database_url: str,
    clock: MutableClock,
    *,
    models: ModelSpy | None = None,
    toolboxes: ToolboxSpy | None = None,
    **settings_values: object,
) -> AsyncGenerator[FastAPI]:
    settings = Settings.model_validate(
        {"database_url": database_url, "app_env": "test", **settings_values}
    )
    app = create_app(settings, clock=clock, agent_model_for=models, toolbox_for=toolboxes)
    async with app.router.lifespan_context(app):
        yield app


def live_values(cap: str = "5.00") -> dict[str, object]:
    return {"ai_mode": "live", "ai_monthly_cap_usd": cap, "anthropic_api_key": TEST_KEY}


async def ask(
    app: FastAPI,
    mode: HandoffMode = HandoffMode.PACKED,
    *,
    user_id: UUID = PH_STAFF,
    key: str | None = None,
) -> Handoff:
    """A queued handoff for the Philippines demo patient, as the endpoint will store it."""
    patient = (await app.state.patients.list_patients("ph-demo"))[0]
    record = await app.state.patients.get_patient(patient.id)
    now = app.state.clock.now()
    queued = Handoff(
        id=uuid4(),
        encounter_id=record.encounter_id,
        requested_by=user_id,
        shift=default_shift(now, record.facility),
        mode=mode,
        status=JobStatus.QUEUED,
        failure=None,
        draft=None,
        generation=None,
        created_at=now,
    )
    return await app.state.handoffs.add(queued, key or str(uuid4()))


async def names_of(app: FastAPI, handoff: Handoff) -> list[str]:
    """The names of the patient the handoff is about: canaries that must not reach a log."""
    patient = await app.state.patients.get_patient_by_encounter(handoff.encounter_id)
    names = [patient.identity.given_name, patient.identity.family_name]
    assert all(names)
    return names


async def drafted_rows(app: FastAPI) -> int:
    async with app.state.engine.connect() as conn:
        count = await conn.scalar(
            select(func.count())
            .select_from(tables.audit_event)
            .where(tables.audit_event.c.kind == "handoff_drafted")
        )
    return count or 0


async def usage_rows(app: FastAPI) -> list[Any]:
    async with app.state.engine.connect() as conn:
        return list((await conn.execute(select(tables.ai_usage))).all())


async def open_holds(app: FastAPI) -> int:
    async with app.state.engine.connect() as conn:
        count = await conn.scalar(select(func.count()).select_from(tables.ai_spend_hold))
    return count or 0


# --- the drafts ---------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_packed_mode_calls_each_chart_tool_once(
    database_url: str, clock: MutableClock
) -> None:
    toolboxes = ToolboxSpy()
    models = ModelSpy([answer_turn()])
    async with handoff_app(database_url, clock, models=models, toolboxes=toolboxes) as app:
        handoff = await ask(app, HandoffMode.PACKED)
        await app.state.handoff_worker.run(handoff.id)
        done = await app.state.handoffs.get(handoff.id)
    assert done.status is JobStatus.SUCCEEDED, done.failure
    assert toolboxes.toolbox.calls == [(name.value, {}) for name in PACKED_TOOLS]
    assert ToolName.LOOKUP_TERM not in PACKED_TOOLS
    assert len(models.model.requests) == 1  # one call: code read the chart, the model wrote


@pytest.mark.asyncio
async def test_a_packed_handoff_completes_with_a_checked_draft_and_one_audit_row(
    database_url: str, clock: MutableClock
) -> None:
    toolboxes = ToolboxSpy()
    async with handoff_app(
        database_url, clock, models=ModelSpy([answer_turn()]), toolboxes=toolboxes
    ) as app:
        handoff = await ask(app)
        await app.state.handoff_worker.run(handoff.id)
        done = await app.state.handoffs.get(handoff.id)
        assert await drafted_rows(app) == 1
    assert done.status is JobStatus.SUCCEEDED
    assert done.draft is not None
    (line,) = done.draft.lines
    assert (line.id, line.status) == ("S1", LineStatus.SOURCE_FOUND)
    assert done.generation is not None
    # The caller is the requester, the encounter and shift fixed, one redaction for the run.
    (caller,) = toolboxes.callers
    assert (caller.user_id, caller.role, caller.persona) == (PH_STAFF, Role.STAFF_NURSE, True)
    assert (caller.encounter_id, caller.shift, caller.source) == (
        handoff.encounter_id,
        handoff.shift,
        AuditSource.AGENT,
    )
    assert len(toolboxes.sessions) == 1
    assert toolboxes.names == [AGENT_TOOLS]


@pytest.mark.asyncio
async def test_an_agent_handoff_completes_with_a_checked_draft_and_one_audit_row(
    database_url: str, clock: MutableClock
) -> None:
    toolboxes = ToolboxSpy()
    models = ModelSpy([tool_turn(), answer_turn()])
    async with handoff_app(database_url, clock, models=models, toolboxes=toolboxes) as app:
        handoff = await ask(app, HandoffMode.AGENT)
        await app.state.handoff_worker.run(handoff.id)
        done = await app.state.handoffs.get(handoff.id)
        assert await drafted_rows(app) == 1
    assert done.status is JobStatus.SUCCEEDED, done.failure
    assert done.draft is not None
    assert [line.status for line in done.draft.lines] == [LineStatus.SOURCE_FOUND]
    assert toolboxes.toolbox.calls == [("shift_notes", {})]  # the model chose; code didn't pack
    assert len(models.model.requests) == 2
    assert done.generation is not None
    assert done.generation.cost_usd == Decimal("0.02")  # both turns, summed


def test_a_demo_persona_always_runs_packed() -> None:
    assert DEMO_HANDOFF_MODE is HandoffMode.PACKED


# --- with the real chart tools --------------------------------------------------------------------


async def tool_rows(app: FastAPI) -> list[Any]:
    async with app.state.engine.connect() as conn:
        event = tables.audit_event
        query = select(event).where(event.c.kind == "tool_called").order_by(event.c.seq)
        return list((await conn.execute(query)).all())


def sent_text(models: ModelSpy) -> str:
    """Everything the model was sent in the whole run."""
    return json.dumps(
        [message.blocks for request in models.model.requests for message in request.messages]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", list(HandoffMode))
async def test_a_handoff_on_real_postgres_logs_every_tool_call(
    database_url: str, clock: MutableClock, mode: HandoffMode
) -> None:
    asked = [ToolName.SHIFT_NOTES, ToolName.ALLERGIES, ToolName.LOOKUP_TERM]
    arguments = {ToolName.LOOKUP_TERM: {"term": "BP"}}
    calls = [ToolCall(id=n.value, name=n.value, arguments=arguments.get(n, {})) for n in asked]
    reading = AgentTurn(
        blocks=[{"type": "text", "text": "reading"}],
        tool_calls=calls,
        output=None,
        generation=generation(),
    )
    script: list[AgentTurn | Exception] = [answer_turn()]
    if mode is HandoffMode.AGENT:
        script.insert(0, reading)
    models = ModelSpy(script)
    async with handoff_app(database_url, clock, models=models) as app:  # the app's own tools
        patient = (await app.state.patients.list_patients("ph-demo"))[0]
        name = (await app.state.patients.get_patient(patient.id)).identity.given_name
        invited = await add_invited_nurse(app, "ph-demo")
        for author, text in (
            (PH_STAFF, f"{name} seen. {NOTE_TEXT}"),
            (invited, "othersidecanary: pain 6/10."),  # same patient, same shift
        ):
            async with client_for(app) as client:
                await sign_in(client, author)
                posted = await post_note(client, patient.id, text, "note-1")
                assert posted.status_code == 202, posted.text
        handoff = await ask(app, mode)
        await app.state.handoff_worker.run(handoff.id)
        done = await app.state.handoffs.get(handoff.id)
        rows = await tool_rows(app)

    assert done.status is JobStatus.SUCCEEDED, done.failure
    assert done.draft is not None
    assert [line.status for line in done.draft.lines] == [LineStatus.SOURCE_FOUND]
    expected = asked if mode is HandoffMode.AGENT else PACKED_TOOLS
    assert [row.details["tool"] for row in rows] == [tool.value for tool in expected]
    assert {row.details["outcome"] for row in rows} == {"ok"}
    assert {(row.source, row.actor_id, row.encounter_id) for row in rows} == {
        ("agent", PH_STAFF, handoff.encounter_id)
    }
    # The requester's own side only, and with the run's one redaction: the model never sees the
    # name, and the nurse sees it again in the draft's source.
    sent = sent_text(models)
    assert "zebracanary-note-text" in sent
    assert "othersidecanary" not in sent
    assert name not in sent
    assert f"{name} seen." in done.draft.source_text
    assert "othersidecanary" not in done.draft.source_text


# --- failures -----------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_run_stopped_by_a_limit_is_a_failed_handoff_not_a_partial_one(
    database_url: str, clock: MutableClock, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    models = ModelSpy([tool_turn("0.001") for _ in range(8)])  # only ever asks for tools: 8 steps
    async with handoff_app(database_url, clock, models=models, toolboxes=ToolboxSpy()) as app:
        handoff = await ask(app, HandoffMode.AGENT)
        await app.state.handoff_worker.run(handoff.id)
        failed = await app.state.handoffs.get(handoff.id)
        assert await drafted_rows(app) == 0
        names = await names_of(app, handoff)
    assert (failed.status, failed.failure) == (JobStatus.FAILED, JobFailure.INVALID_OUTPUT)
    assert failed.draft is None
    assert failed.generation is not None
    assert failed.generation.cost_usd == Decimal("0.008")  # what was billed is kept
    assert "handoff stopped at a limit" in caplog.text
    assert f"'job_id': '{handoff.id}'" in caplog.text
    assert "'reason': 'step_cap'" in caplog.text
    # Metadata only: not the note, nor a name.
    assert "zebracanary-note-text" not in caplog.text
    assert "Awake and calm" not in caplog.text
    assert all(name not in caplog.text for name in names)  # nor the patient's name


@pytest.mark.asyncio
async def test_a_failure_logs_the_handoff_and_the_error_class_only(
    database_url: str, clock: MutableClock, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    canary = "zebracanary-error-text"
    models = ModelSpy([RuntimeError(canary)])
    async with handoff_app(database_url, clock, models=models, toolboxes=ToolboxSpy()) as app:
        handoff = await ask(app)
        await app.state.handoff_worker.run(handoff.id)
        failed = await app.state.handoffs.get(handoff.id)
    assert (failed.status, failed.failure) == (JobStatus.FAILED, JobFailure.PROVIDER_ERROR)
    assert failed.generation is None  # nothing was billed
    assert "handoff failed" in caplog.text
    assert "RuntimeError" in caplog.text
    assert canary not in caplog.text
    assert "zebracanary-note-text" not in caplog.text


@pytest.mark.asyncio
async def test_a_draft_the_model_wrote_never_reaches_the_log(
    database_url: str, clock: MutableClock, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    canary = "zebracanary-model-words"
    written = ModelHandoffDraft(
        situation=[
            ModelHandoffLine(
                text=f"Awake and calm, {canary}.",
                sources=[ModelSourceQuote(source_id="n1", quote="Awake and calm")],
                own_wording=False,
            )
        ],
        background=[],
        assessment=[],
        recommendation=[],
    )
    turn = answer_turn().model_copy(update={"output": written})
    async with handoff_app(
        database_url, clock, models=ModelSpy([turn]), toolboxes=ToolboxSpy()
    ) as app:
        handoff = await ask(app)
        await app.state.handoff_worker.run(handoff.id)
        done = await app.state.handoffs.get(handoff.id)
        names = await names_of(app, handoff)
    assert done.status is JobStatus.SUCCEEDED
    assert done.draft is not None
    assert canary in done.draft.lines[0].text  # the model's words were saved...
    assert canary not in caplog.text  # ...and never logged
    assert all(name not in caplog.text for name in names)


@pytest.mark.asyncio
async def test_a_billed_answer_that_is_refused_keeps_its_cost(
    database_url: str, clock: MutableClock
) -> None:
    bad = InvalidModelOutput("no", generation=generation("0.03"))
    async with handoff_app(
        database_url, clock, models=ModelSpy([bad]), toolboxes=ToolboxSpy()
    ) as app:
        handoff = await ask(app)
        await app.state.handoff_worker.run(handoff.id)
        failed = await app.state.handoffs.get(handoff.id)
        rows = await usage_rows(app)
    assert failed.failure is JobFailure.INVALID_OUTPUT
    assert failed.generation is not None
    assert failed.generation.cost_usd == Decimal("0.03")
    assert [row.cost_usd for row in rows] == [Decimal("0.03")]


@pytest.mark.asyncio
async def test_notes_that_cannot_be_sent_fail_the_handoff_as_note_unsendable(
    database_url: str, clock: MutableClock
) -> None:
    refused = ToolOutcome("withheld", error=ToolError.UNSENDABLE)
    toolboxes = ToolboxSpy(FakeToolbox(chart_answers(refused)))
    models = ModelSpy([answer_turn()])
    async with handoff_app(database_url, clock, models=models, toolboxes=toolboxes) as app:
        handoff = await ask(app)
        await app.state.handoff_worker.run(handoff.id)
        failed = await app.state.handoffs.get(handoff.id)
    assert (failed.status, failed.failure) == (JobStatus.FAILED, JobFailure.NOTE_UNSENDABLE)
    assert models.model.requests == []  # the model was never asked


@pytest.mark.asyncio
async def test_a_mock_handoff_has_no_recording_and_fails_replay_missing(
    database_url: str, clock: MutableClock
) -> None:
    # No canned handoffs exist (ruling R4): mock mode replays recordings, and none are made yet.
    async with handoff_app(database_url, clock, toolboxes=ToolboxSpy()) as app:
        handoff = await ask(app)
        await app.state.handoff_worker.run(handoff.id)
        failed = await app.state.handoffs.get(handoff.id)
        assert await usage_rows(app) == []
    assert (failed.status, failed.failure) == (JobStatus.FAILED, JobFailure.REPLAY_MISSING)


@pytest.mark.asyncio
async def test_a_draft_that_cannot_be_saved_fails_as_provider_error(
    database_url: str,
    clock: MutableClock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    canary = "zebracanary-db-text"
    async with handoff_app(
        database_url, clock, models=ModelSpy([answer_turn()]), toolboxes=ToolboxSpy()
    ) as app:

        async def broken(*_args: object, **_kwargs: object) -> None:
            raise RuntimeError(canary)

        monkeypatch.setattr(app.state.handoffs, "complete", broken)
        handoff = await ask(app)
        await app.state.handoff_worker.run(handoff.id)
        failed = await app.state.handoffs.get(handoff.id)
    assert (failed.status, failed.failure) == (JobStatus.FAILED, JobFailure.PROVIDER_ERROR)
    assert failed.generation is not None  # the answer was billed, so its cost is kept
    assert failed.generation.cost_usd == Decimal("0.01")
    assert "handoff not saved" in caplog.text
    assert canary not in caplog.text


@pytest.mark.asyncio
async def test_a_failure_that_cannot_be_recorded_is_raised_to_the_queue(
    database_url: str,
    clock: MutableClock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    canary = "zebracanary-db-text"
    models = ModelSpy([RuntimeError("x")])
    async with handoff_app(database_url, clock, models=models, toolboxes=ToolboxSpy()) as app:

        async def broken(*_args: object, **_kwargs: object) -> None:
            raise RuntimeError(canary)

        monkeypatch.setattr(app.state.handoffs, "fail", broken)
        handoff = await ask(app)
        with pytest.raises(RuntimeError):
            await app.state.handoff_worker.run(handoff.id)
    assert "handoff could not be marked failed" in caplog.text
    assert canary not in caplog.text


@pytest.mark.asyncio
async def test_a_handoff_someone_else_finished_is_left_alone(
    database_url: str, clock: MutableClock
) -> None:
    async with handoff_app(
        database_url, clock, models=ModelSpy([answer_turn()]), toolboxes=ToolboxSpy()
    ) as app:
        handoff = await ask(app)
        worker: HandoffWorker = app.state.handoff_worker
        await worker.run(handoff.id)
        before = await app.state.handoffs.get(handoff.id)
        await worker.run(handoff.id)  # delivered again: not queued, so nothing is claimed
        assert await app.state.handoffs.get(handoff.id) == before
        assert await drafted_rows(app) == 1


@pytest.mark.asyncio
async def test_a_database_that_is_waking_is_tried_again_for_the_claim(
    database_url: str, clock: MutableClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with handoff_app(
        database_url, clock, models=ModelSpy([answer_turn()]), toolboxes=ToolboxSpy()
    ) as app:
        handoff = await ask(app)
        real = app.state.handoffs.claim
        waking = AsyncMock(side_effect=[DatabaseWaking("waking"), DatabaseWaking("waking"), None])
        monkeypatch.setattr(app.state.handoffs, "claim", waking)
        await app.state.handoff_worker.run(handoff.id)  # the third attempt answers: nothing to do
        assert waking.await_count == 3
        monkeypatch.setattr(app.state.handoffs, "claim", AsyncMock(side_effect=DatabaseWaking("w")))
        with pytest.raises(DatabaseWaking):  # the last attempt lets the error go to the queue
            await app.state.handoff_worker.run(handoff.id)
        monkeypatch.setattr(app.state.handoffs, "claim", real)
        await app.state.handoff_worker.run(handoff.id)
        assert (await app.state.handoffs.get(handoff.id)).status is JobStatus.SUCCEEDED


# --- spend --------------------------------------------------------------------------------------


class FakeModels:
    """A `HandoffModels` that gives a script's recorder, or fails to build one."""

    def __init__(self, error: Exception | None = None) -> None:
        self.error = error

    def for_handoff(self, patient: PatientRecord, *, persona: bool) -> Any:
        del patient, persona
        raise self.error or AssertionError("no model")


@pytest.mark.asyncio
async def test_the_spend_is_reported_once_per_handoff_and_zero_without_a_model(
    database_url: str, clock: MutableClock
) -> None:
    reported: list[Decimal] = []
    async with handoff_app(database_url, clock, toolboxes=ToolboxSpy()) as app:
        worker = HandoffWorker(
            app.state.handoffs,
            app.state.patients,
            app.state.users,
            clock,
            FakeModels(RuntimeError("no model could be built")),
            ToolboxSpy(),
            reported.append,
        )
        handoff = await ask(app)
        await worker.run(handoff.id)
    assert reported == [Decimal(0)]


@pytest.mark.asyncio
async def test_the_spend_reported_is_what_the_turns_cost(
    database_url: str, clock: MutableClock
) -> None:
    models = ModelSpy([tool_turn("0.01"), answer_turn("0.02")])
    async with handoff_app(database_url, clock, models=models, toolboxes=ToolboxSpy()) as app:
        reported: list[Decimal] = []
        worker = HandoffWorker(
            app.state.handoffs,
            app.state.patients,
            app.state.users,
            clock,
            app.state.handoff_worker._models,  # pyright: ignore[reportPrivateUsage]
            ToolboxSpy(),
            reported.append,
        )
        handoff = await ask(app, HandoffMode.AGENT)
        await worker.run(handoff.id)
    assert reported == [Decimal("0.03")]


@pytest.mark.asyncio
async def test_every_turn_is_recorded_as_usage_with_no_job_id_and_nothing_is_held(
    database_url: str, clock: MutableClock
) -> None:
    models = ModelSpy([tool_turn("0.01"), answer_turn("0.02")])
    async with handoff_app(database_url, clock, models=models, toolboxes=ToolboxSpy()) as app:
        handoff = await ask(app, HandoffMode.AGENT)
        await app.state.handoff_worker.run(handoff.id)
        rows = await usage_rows(app)
        assert await open_holds(app) == 0
    assert sorted((row.job_id, row.cost_usd) for row in rows if row.job_id is None) == [
        (None, Decimal("0.01")),
        (None, Decimal("0.02")),
    ]
    assert len(rows) == 2


@pytest.mark.asyncio
async def test_a_live_handoff_holds_each_turn_and_releases_it_once_recorded(
    database_url: str, clock: MutableClock
) -> None:
    models = ModelSpy([tool_turn("0.01"), answer_turn("0.02")])
    async with handoff_app(
        database_url, clock, models=models, toolboxes=ToolboxSpy(), **live_values()
    ) as app:
        invited = await add_invited_nurse(app, "ph-demo")
        handoff = await ask(app, HandoffMode.AGENT, user_id=invited)
        await app.state.handoff_worker.run(handoff.id)
        done = await app.state.handoffs.get(handoff.id)
        assert done.status is JobStatus.SUCCEEDED, done.failure
        assert await open_holds(app) == 0
        assert (await app.state.usage.month_total(clock.now()))[0] == Decimal("0.03")
        assert models.asked == 1


@pytest.mark.asyncio
async def test_a_cap_too_small_refuses_the_turn_and_fails_the_handoff(
    database_url: str, clock: MutableClock
) -> None:
    models = ModelSpy([answer_turn()])
    async with handoff_app(
        database_url, clock, models=models, toolboxes=ToolboxSpy(), **live_values("0.0001")
    ) as app:
        invited = await add_invited_nurse(app, "ph-demo")
        handoff = await ask(app, user_id=invited)
        await app.state.handoff_worker.run(handoff.id)
        failed = await app.state.handoffs.get(handoff.id)
        assert await open_holds(app) == 0
    assert (failed.status, failed.failure) == (JobStatus.FAILED, JobFailure.AI_BUDGET_REACHED)
    assert models.model.requests == []  # the model was never called


@pytest.mark.asyncio
async def test_a_persona_never_reaches_the_live_model(
    database_url: str, clock: MutableClock
) -> None:
    models = ModelSpy([answer_turn()])  # would record any request it got
    async with handoff_app(
        database_url, clock, models=models, toolboxes=ToolboxSpy(), **live_values()
    ) as app:
        handoff = await ask(app, user_id=PH_STAFF)  # a demo persona
        await app.state.handoff_worker.run(handoff.id)
        failed = await app.state.handoffs.get(handoff.id)
        assert await usage_rows(app) == []
        assert await open_holds(app) == 0
    assert (failed.status, failed.failure) == (JobStatus.FAILED, JobFailure.REPLAY_MISSING)
    assert models.model.requests == []
    assert models.asked == 0


# --- the queue ----------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_in_process_queue_runs_a_handoff_to_its_outcome(
    database_url: str, clock: MutableClock
) -> None:
    async with handoff_app(
        database_url, clock, models=ModelSpy([answer_turn()]), toolboxes=ToolboxSpy()
    ) as app:
        handoff = await ask(app)
        await app.state.queue.enqueue(handoff.id, JobKind.HANDOFF)
        await app.state.queue.drain()
        assert (await app.state.handoffs.get(handoff.id)).status is JobStatus.SUCCEEDED


@pytest.mark.asyncio
async def test_a_restart_fails_a_running_handoff_and_runs_a_queued_one(
    database_url: str, clock: MutableClock
) -> None:
    async with handoff_app(database_url, clock, toolboxes=ToolboxSpy()) as first:
        running = await ask(first)
        queued = await ask(first)
        assert await first.state.handoffs.claim(running.id) is not None
    models = ModelSpy([answer_turn()])
    async with handoff_app(database_url, clock, models=models, toolboxes=ToolboxSpy()) as app:
        await app.state.queue.drain()
        crashed = await app.state.handoffs.get(running.id)
        rerun = await app.state.handoffs.get(queued.id)
    assert (crashed.status, crashed.failure) == (JobStatus.FAILED, JobFailure.PROVIDER_ERROR)
    assert rerun.status is JobStatus.SUCCEEDED


@pytest.mark.asyncio
async def test_a_handoff_arriving_from_sqs_runs_the_handoff_worker(
    database_url: str, clock: MutableClock
) -> None:
    models = ModelSpy([answer_turn()])
    async with handoff_app(
        database_url, clock, models=models, toolboxes=ToolboxSpy(), app_role="worker"
    ) as app:
        handoff = await ask(app)
        body = json.dumps({"job_id": str(handoff.id), "kind": "handoff"})
        async with client_for(app) as client:
            response = await client.post(
                "/events", json={"Records": [{"messageId": "m", "body": body}]}
            )
        assert response.status_code == 200
        assert (await app.state.handoffs.get(handoff.id)).status is JobStatus.SUCCEEDED


# --- which model drafts ------------------------------------------------------------------------


def providers(
    *, live: bool, cap: Decimal | None, inner: ModelSpy | None = None
) -> HandoffProviders:
    usage: Any = None  # nothing is called until a turn is taken
    return HandoffProviders(
        inner or ModelSpy([]),
        usage,
        FixedClock(NOW),
        cap,
        live,  # type: ignore[arg-type]
    )


def test_live_mode_without_a_cap_never_means_no_limit() -> None:
    with pytest.raises(ValueError, match="AI_MONTHLY_CAP_USD"):
        providers(live=True, cap=None).for_handoff(None, persona=False)  # type: ignore[arg-type]


def test_a_persona_gets_a_replay_even_in_live_mode_and_with_an_override() -> None:
    spy = ModelSpy([answer_turn()])
    recorder = providers(live=True, cap=Decimal(5), inner=spy).for_handoff(
        None,  # type: ignore[arg-type]
        persona=True,
    )
    assert spy.asked == 0
    assert isinstance(recorder._inner, ReplayAgentModel)  # pyright: ignore[reportPrivateUsage]
    assert recorder._cap is None  # pyright: ignore[reportPrivateUsage]


def test_mock_and_replay_modes_both_replay_the_recordings() -> None:
    for mode in ("mock", "replay"):
        settings = Settings(database_url="postgresql+asyncpg://u@localhost/u", ai_mode=mode)  # type: ignore[arg-type]
        usage: Any = None
        recorder = handoff_model_factory(settings, usage, FixedClock(NOW)).for_handoff(
            None,  # type: ignore[arg-type]
            persona=False,
        )
        inner = recorder._inner  # pyright: ignore[reportPrivateUsage]
        assert isinstance(inner, ReplayAgentModel)
        assert inner.recordings == AGENT_RECORDINGS_DIR
        assert recorder._cap is None  # pyright: ignore[reportPrivateUsage]


def test_live_mode_builds_the_agent_model_with_the_cap_and_the_live_model() -> None:
    settings = Settings.model_validate(
        {"database_url": "postgresql+asyncpg://u@localhost/u", **live_values()}
    )
    usage: Any = None
    recorder = handoff_model_factory(settings, usage, FixedClock(NOW)).for_handoff(
        None,  # type: ignore[arg-type]
        persona=False,
    )
    assert isinstance(recorder._inner, AnthropicAgentModel)  # pyright: ignore[reportPrivateUsage]
    assert recorder._cap == Decimal("5.00")  # pyright: ignore[reportPrivateUsage]
    assert recorder._model == "claude-haiku-5-5"  # pyright: ignore[reportPrivateUsage]


@pytest.mark.parametrize("missing", ["ai_monthly_cap_usd", "anthropic_api_key"])
def test_live_mode_without_its_cap_or_key_refuses(missing: str) -> None:
    values = live_values()
    values.pop(missing)
    settings = Settings.model_validate(
        {"database_url": "postgresql+asyncpg://u@localhost/u", "ai_mode": "live", **values}
    )
    usage: Any = None
    with pytest.raises(ValueError, match="live"):
        handoff_model_factory(settings, usage, FixedClock(NOW))
