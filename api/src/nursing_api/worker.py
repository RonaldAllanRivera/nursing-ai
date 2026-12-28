"""The in-process draft worker: a queue of asyncio tasks and the job that runs core's pipeline.

Nothing here logs note text, names or error messages: only the job id and the error's class.
"""

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Final, Protocol
from uuid import UUID, uuid4

import structlog
from nursing_core.agent.loop import agent_opening, run_agent
from nursing_core.agent.toolbox import ChartToolbox
from nursing_core.agent.tools import AGENT_TOOLS, ToolName
from nursing_core.demo import DEMO_SETUP
from nursing_core.domain.agent import AgentLimits, AgentRun, AgentStop
from nursing_core.domain.audit import AuditSource
from nursing_core.domain.errors import (
    AiBudgetReached,
    DatabaseWaking,
    InvalidModelOutput,
    ModelRefused,
    NoteUnsendable,
    NotFound,
    ReplayMissing,
)
from nursing_core.domain.grants import Caller
from nursing_core.domain.handoff import HandoffMode
from nursing_core.domain.jobs import JobFailure, JobKind
from nursing_core.domain.notes import GenerationInfo, Note, NoteStatus, RoughNote
from nursing_core.domain.patient import PatientRecord
from nursing_core.glossary.local_embedder import local_embedder_if_present
from nursing_core.glossary.retrieval import MIN_FUSED, HybridRetriever
from nursing_core.glossary.seed import load_glossary
from nursing_core.pipeline.fdar import run_fdar_pipeline
from nursing_core.pipeline.handoff import check_handoff, run_packed
from nursing_core.pipeline.redact import RedactionSession
from nursing_core.pipeline.sources import SourcePack
from nursing_core.ports import (
    AgentModel,
    AuditLog,
    Clock,
    GlossaryRetriever,
    LlmProvider,
    Toolbox,
)
from nursing_core.prompts import GLOSSARY_PROMPTS, HANDOFF_PROMPT_VERSION
from nursing_core.storage.chart import PgChartReader
from nursing_core.storage.glossary import PgGlossaryRepository
from nursing_core.storage.handoffs import PgHandoffRepository
from nursing_core.storage.repositories import (
    PgNoteRepository,
    PgPatientRepository,
    PgUsageRepository,
    PgUserRepository,
)
from sqlalchemy.ext.asyncio import AsyncEngine

from nursing_api.settings import Settings
from nursing_api.usage import UsageRecorder

# Claim attempts in all while the database wakes. Each one already waits up to the connect
# timeout, so there is no sleep between them; after the last the error goes back to the queue.
CLAIM_ATTEMPTS = 3

# At most this many in-process jobs at once, like the worker's SQS concurrency.
MAX_CONCURRENT_JOBS = 2

log = structlog.get_logger("nursing_api.worker")

FAILURES: dict[type[Exception], JobFailure] = {
    AiBudgetReached: JobFailure.AI_BUDGET_REACHED,
    ModelRefused: JobFailure.MODEL_REFUSED,
    InvalidModelOutput: JobFailure.INVALID_OUTPUT,
    ReplayMissing: JobFailure.REPLAY_MISSING,
    NoteUnsendable: JobFailure.NOTE_UNSENDABLE,
}


async def claim_with_retries[Claimed](
    claim: Callable[[UUID], Awaitable[Claimed]], job_id: UUID
) -> Claimed:
    """Claims a job, trying again while the database wakes (`DatabaseWaking`), as draft jobs and
    handoffs both do. The last attempt lets the error go, so the queue delivers the message
    again."""
    for attempt in range(1, CLAIM_ATTEMPTS):
        try:
            return await claim(job_id)
        except DatabaseWaking:
            log.warning("database waking", job_id=str(job_id), attempts=attempt)
    return await claim(job_id)


def failure_for(error: Exception) -> JobFailure:
    """The job failure for an error. Provider outages, PHI leaks and anything unexpected are
    all `provider_error`."""
    for kind, failure in FAILURES.items():
        if isinstance(error, kind):
            return failure
    return JobFailure.PROVIDER_ERROR


class JobProviders(Protocol):
    """Gives the provider for one job; `DraftProviders` is the real one."""

    def for_job(self, patient: PatientRecord, *, job_id: UUID, persona: bool) -> LlmProvider: ...


@dataclass(frozen=True)
class GlossarySetup:
    """What drafting needs to show the model glossary entries: the search (none means the whole
    glossary) and the prompt that takes them. Without a setup the worker drafts with the first
    prompt and no glossary."""

    retriever: GlossaryRetriever | None
    prompt_version: str

    def __post_init__(self) -> None:
        if self.prompt_version not in GLOSSARY_PROMPTS:
            raise ValueError("this prompt version takes no glossary")


def glossary_setup(settings: Settings, engine: AsyncEngine) -> GlossarySetup | None:
    """The glossary for the drafts: none when `GLOSSARY_MODE=off`, every entry when `whole`, and
    the search's hits when `retrieved`, which needs the embedding model's file in the directory it
    is baked into. Without it the app refuses to start, rather than failing every job. The
    embedder loads on its first use, so building this checks the file and reads no model."""
    if settings.glossary_mode == "off":
        return None
    if settings.glossary_mode == "whole":
        return GlossarySetup(None, "fdar-v2")
    if settings.embedding_cache_dir is None:
        raise ValueError("GLOSSARY_MODE=retrieved needs EMBEDDING_CACHE_DIR")
    embedder = local_embedder_if_present(settings.embedding_cache_dir)
    if embedder is None:
        raise ValueError(
            "GLOSSARY_MODE=retrieved, but the embedding model is not in EMBEDDING_CACHE_DIR: "
            "bake it into the image or set GLOSSARY_MODE=off"
        )
    retriever = HybridRetriever(PgGlossaryRepository(engine), embedder, min_fused=MIN_FUSED)
    return GlossarySetup(retriever, "fdar-v2")


class DraftWorker:
    """Runs one draft job: claim it, run the pipeline, save the note.

    `report_spend` (the worker role's metric) is called once after every job that ran, with what
    the job's AI calls cost: nothing for a replay, a mock answer or a job that failed before a call.
    With a `glossary` the draft is asked for with the glossary prompt and the search's hits.
    """

    def __init__(
        self,
        notes: PgNoteRepository,
        patients: PgPatientRepository,
        usage: PgUsageRepository,
        clock: Clock,
        providers: JobProviders,
        report_spend: Callable[[Decimal], None] | None = None,
        *,
        glossary: GlossarySetup | None = None,
    ) -> None:
        self._notes = notes
        self._patients = patients
        self._usage = usage
        self._clock = clock
        self._providers = providers
        self._report_spend = report_spend
        self._glossary = glossary

    async def run(self, job_id: UUID) -> None:
        rough = await self._claim(job_id)
        if rough is None:
            return  # another worker has it, or it is already done
        recorder: UsageRecorder | None = None
        try:
            try:
                patient = await self._patients.get_patient_by_encounter(rough.encounter_id)
                persona = await self._notes.written_by_persona(rough.id)
                recorder = UsageRecorder(
                    self._providers.for_job(patient, job_id=job_id, persona=persona),
                    self._usage,
                    self._clock,
                    job_id,
                )
                note = await self._draft(rough, patient, recorder, persona=persona)
            except Exception as error:
                log.warning(
                    "draft job failed", job_id=str(job_id), error_class=type(error).__name__
                )
                await self._fail(job_id, failure_for(error))
                return
            try:
                await self._notes.complete_job(job_id, note)
            except NotFound:
                return  # the job was failed or finished by someone else: nothing to do
            except Exception as error:
                log.error("draft not saved", job_id=str(job_id), error_class=type(error).__name__)
                await self._fail(job_id, JobFailure.PROVIDER_ERROR)
        finally:
            if self._report_spend is not None:
                self._report_spend(recorder.cost_usd if recorder is not None else Decimal(0))

    async def _claim(self, job_id: UUID) -> RoughNote | None:
        return await claim_with_retries(self._notes.claim_job, job_id)

    async def _draft(
        self, rough: RoughNote, patient: PatientRecord, provider: LlmProvider, *, persona: bool
    ) -> Note:
        # The checklist reads only the shift notes of the draft's own side: personas share the demo
        # facilities with invited staff, and neither may tick off the other's missing items.
        shift_notes = await self._notes.shift_rough_notes(
            rough.encounter_id, rough.shift, persona=persona
        )
        if persona:  # always the setup the demo was recorded with, whatever the mode
            result = await run_fdar_pipeline(
                rough,
                patient,
                shift_notes,
                provider,
                DEMO_SETUP.prompt_version,
                glossary_whole=DEMO_SETUP.whole_glossary,
            )
        elif self._glossary is None:
            result = await run_fdar_pipeline(rough, patient, shift_notes, provider)
        else:
            result = await run_fdar_pipeline(
                rough,
                patient,
                shift_notes,
                provider,
                self._glossary.prompt_version,
                retriever=self._glossary.retriever,
                glossary_whole=self._glossary.retriever is None,
            )
        return Note(
            id=uuid4(),
            rough_note_id=rough.id,
            encounter_id=rough.encounter_id,
            status=NoteStatus.DRAFT,
            version=1,
            draft=result.draft,
            checklist=result.checklist,
            generation=result.generation,
            signature=None,
            discard=None,
        )

    async def _fail(self, job_id: UUID, failure: JobFailure) -> None:
        try:
            await self._notes.fail_job(job_id, failure)
        except NotFound:
            return  # the job is no longer open
        except Exception as error:
            # No outcome is recorded, so the job stays running. Raise, so the queue delivers the
            # message again: once its lease has run out the next claim retries the job, or the
            # fourth fails it. (In process, the queue's guard logs this and nothing retries.)
            log.error(
                "job could not be marked failed",
                job_id=str(job_id),
                error_class=type(error).__name__,
            )
            raise


ToolboxFactory = Callable[[Caller, RedactionSession, Sequence[ToolName]], Toolbox]


def chart_toolboxes(engine: AsyncEngine, audit: AuditLog, clock: Clock) -> ToolboxFactory:
    """The real chart tools, for a handoff's requester: they read that person's own side of the
    shift's notes, write one audit row a call, and redact with the run's one session, so a name
    keeps its token from the first tool's answer to the finished draft."""
    reader = PgChartReader(engine, clock)

    def toolbox_for(
        caller: Caller, session: RedactionSession, names: Sequence[ToolName]
    ) -> Toolbox:
        # The worker made the session from this same patient, so the identity isn't needed here.
        return ChartToolbox(reader, audit, caller, lambda _identity: session, clock, names)

    return toolbox_for


# Packed mode reads the chart with every tool but the glossary lookup: the glossary is sent whole.
PACKED_TOOLS: Final = tuple(name for name in AGENT_TOOLS if name is not ToolName.LOOKUP_TERM)

# Ruling R3: a demo persona's handoff always runs packed, whatever HANDOFF_MODE says.
DEMO_HANDOFF_MODE: Final = HandoffMode.PACKED


class HandoffRecorder(AgentModel, Protocol):
    """An agent model that keeps the spend of its turns (`AgentUsageRecorder` is the real one)."""

    @property
    def cost_usd(self) -> Decimal: ...

    @property
    def generation(self) -> GenerationInfo | None: ...


class HandoffModels(Protocol):
    """Gives the model for one handoff; `HandoffProviders` is the real one."""

    def for_handoff(self, patient: PatientRecord, *, persona: bool) -> HandoffRecorder: ...


class HandoffWorker:
    """Runs one handoff job: claim it, read the chart, ask the model, check the draft, save it.

    `report_spend` (the worker role's metric) is called once after every handoff that ran, with
    what its turns cost: nothing for a replay or for a handoff that failed before a call. The
    packaged glossary is read once here, never per job. Nothing is logged but the handoff's id (as
    `job_id`, the log's allowed key), the error's class and the stop reason (as `reason`): never a
    note, a name, the model's words or a message.
    """

    def __init__(
        self,
        handoffs: PgHandoffRepository,
        patients: PgPatientRepository,
        users: PgUserRepository,
        clock: Clock,
        models: HandoffModels,
        toolbox_for: ToolboxFactory,
        report_spend: Callable[[Decimal], None] | None = None,
        *,
        limits: AgentLimits = AgentLimits(),  # noqa: B008 - frozen, so safe to share
    ) -> None:
        self._handoffs = handoffs
        self._patients = patients
        self._users = users
        self._clock = clock
        self._models = models
        self._toolbox_for = toolbox_for
        self._report_spend = report_spend
        self._limits = limits
        self._glossary = load_glossary()

    async def run(self, handoff_id: UUID) -> None:
        handoff = await claim_with_retries(self._handoffs.claim, handoff_id)
        if handoff is None:
            return  # another worker has it, or it is already done
        recorder: HandoffRecorder | None = None
        try:
            try:
                patient = await self._patients.get_patient_by_encounter(handoff.encounter_id)
                requester = await self._users.get_user(handoff.requested_by)
                caller = Caller(
                    user_id=requester.id,
                    role=requester.role,
                    facility_key=requester.facility_key,
                    persona=requester.persona,
                    encounter_id=handoff.encounter_id,
                    shift=handoff.shift,
                    source=AuditSource.AGENT,
                )
                session = RedactionSession(patient.identity)  # one for the whole run
                recorder = self._models.for_handoff(patient, persona=requester.persona)
                toolbox = self._toolbox_for(caller, session, AGENT_TOOLS)
                run = await self._read(handoff.mode, recorder, toolbox, patient)
            except Exception as error:
                await self._fail_with(handoff_id, error, recorder)
                return
            if run.stop is not AgentStop.DONE or run.output is None:
                # Never a partial draft: a run that hit a limit has none to show.
                log.warning(
                    "handoff stopped at a limit", job_id=str(handoff_id), reason=run.stop.value
                )
                await self._fail(handoff_id, JobFailure.INVALID_OUTPUT, run.generation)
                return
            try:
                draft = check_handoff(
                    run.output,
                    SourcePack(run.docs),
                    session,
                    patient.facility.units,
                    patient.facility.locale,
                )
            except Exception as error:
                await self._fail_with(handoff_id, error, recorder)
                return
            try:
                await self._handoffs.complete(
                    handoff_id,
                    draft,
                    run.generation,
                    steps=run.steps,
                    tool_calls=len(run.tool_calls),
                )
            except NotFound:
                return  # the handoff was failed or finished by someone else: nothing to do
            except Exception as error:
                log.error(
                    "handoff not saved",
                    job_id=str(handoff_id),
                    error_class=type(error).__name__,
                )
                await self._fail(handoff_id, JobFailure.PROVIDER_ERROR, run.generation)
        finally:
            if self._report_spend is not None:
                self._report_spend(recorder.cost_usd if recorder is not None else Decimal(0))

    async def _read(
        self, mode: HandoffMode, model: AgentModel, toolbox: Toolbox, patient: PatientRecord
    ) -> AgentRun:
        """The row's own mode decides, as it was chosen when the handoff was asked for."""
        if mode is HandoffMode.PACKED:
            return await run_packed(
                model,
                toolbox,
                PACKED_TOOLS,
                glossary=self._glossary,
                locale=patient.facility.locale,
                prompt_version=HANDOFF_PROMPT_VERSION,
                limits=self._limits,
                clock=self._clock,
            )
        return await run_agent(
            model,
            toolbox,
            agent_opening(),
            prompt_version=HANDOFF_PROMPT_VERSION,
            limits=self._limits,
            clock=self._clock,
        )

    async def _fail_with(
        self, handoff_id: UUID, error: Exception, recorder: HandoffRecorder | None
    ) -> None:
        """Fails the handoff for an error, keeping what the model's turns so far were billed."""
        log.warning("handoff failed", job_id=str(handoff_id), error_class=type(error).__name__)
        await self._fail(
            handoff_id,
            failure_for(error),
            recorder.generation if recorder is not None else None,
        )

    async def _fail(
        self, handoff_id: UUID, failure: JobFailure, generation: GenerationInfo | None = None
    ) -> None:
        try:
            await self._handoffs.fail(handoff_id, failure, generation)
        except NotFound:
            return  # the handoff is no longer open
        except Exception as error:
            # No outcome is recorded, so the handoff stays running. Raise, so the queue delivers
            # the message again, as for a draft job.
            log.error(
                "handoff could not be marked failed",
                job_id=str(handoff_id),
                error_class=type(error).__name__,
            )
            raise


class InProcessQueue:
    """Runs jobs as tracked asyncio tasks, each kind by its own `run`. Implements core's
    `DraftJobQueue`."""

    def __init__(
        self,
        runs: Mapping[JobKind, Callable[[UUID], Awaitable[None]]],
        notes: PgNoteRepository,
        handoffs: PgHandoffRepository,
    ) -> None:
        self._runs = runs
        self._notes = notes
        self._handoffs = handoffs
        self._tasks: set[asyncio.Task[None]] = set()
        self._slots = asyncio.Semaphore(MAX_CONCURRENT_JOBS)

    @property
    def pending(self) -> int:
        """How many jobs are still running or waiting."""
        return len(self._tasks)

    async def enqueue(self, job_id: UUID, kind: JobKind = JobKind.NOTE) -> None:
        task = asyncio.create_task(self._guarded(job_id, kind))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _guarded(self, job_id: UUID, kind: JobKind) -> None:
        # A task's exception must never go unretrieved (asyncio would log its message).
        try:
            async with self._slots:
                await self._runs[kind](job_id)
        except Exception as error:
            log.error("draft job crashed", job_id=str(job_id), error_class=type(error).__name__)

    async def start(self, wait_seconds: float) -> None:
        """After a restart: fail the jobs and handoffs a crash left running, and run the queued
        ones again.

        Waits for the database no longer than `wait_seconds`; if it can't be reached the recovery
        is skipped (and logged) so the app still starts and `/health` can say what is wrong.
        """
        try:
            async with asyncio.timeout(wait_seconds):
                await self._notes.fail_running_jobs(JobFailure.PROVIDER_ERROR)
                await self._handoffs.fail_running(JobFailure.PROVIDER_ERROR)
                queued_notes = await self._notes.queued_job_ids()
                queued_handoffs = await self._handoffs.queued_ids()
        except Exception as error:
            log.error("job recovery skipped", error_class=type(error).__name__)
            return
        for job_id in queued_notes:
            await self.enqueue(job_id, JobKind.NOTE)
        for handoff_id in queued_handoffs:
            await self.enqueue(handoff_id, JobKind.HANDOFF)

    async def drain(self) -> None:
        """Wait until every job, including ones queued meanwhile, has finished."""
        while self._tasks:
            await asyncio.gather(*self._tasks)

    async def close(self, wait_seconds: float = 5.0) -> None:
        """Give running jobs a moment to finish, then cancel the rest."""
        if self._tasks:
            _done, unfinished = await asyncio.wait(self._tasks, timeout=wait_seconds)
            for task in unfinished:
                task.cancel()
            await asyncio.gather(*unfinished, return_exceptions=True)
            self._tasks.difference_update(unfinished)
