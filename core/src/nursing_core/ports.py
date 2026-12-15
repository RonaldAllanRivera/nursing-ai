"""The ports core depends on; adapters live at the edges (the API, storage, providers).

The draft pipeline itself takes data and a provider, never a repository, so its tests need no
database.
"""

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Literal, Protocol
from uuid import UUID

from nursing_core.agent.tools import ToolSpec
from nursing_core.domain.agent import AgentRequest, AgentTurn, ToolOutcome
from nursing_core.domain.audit import AuditEvent, NewAuditEvent
from nursing_core.domain.facility import FacilitySettings, Locale, StoredFacility
from nursing_core.domain.glossary import GlossaryMatch
from nursing_core.domain.handoff import Handoff, HandoffDraft
from nursing_core.domain.hashing import SignedNote
from nursing_core.domain.jobs import DraftJob, JobFailure, JobKind, ShiftEntry
from nursing_core.domain.model_output import DraftRequest, ProviderResult
from nursing_core.domain.notes import Discard, GenerationInfo, Note, RoughNote
from nursing_core.domain.patient import PatientRecord, PatientSummary
from nursing_core.domain.shifts import ShiftRef


class Clock(Protocol):
    def now(self) -> datetime:
        """An aware datetime in UTC."""
        ...


class LlmProvider(Protocol):
    async def draft_fdar(self, request: DraftRequest) -> ProviderResult:
        """Raises AiBudgetReached, ModelRefused, InvalidModelOutput, ProviderUnavailable or
        ReplayMissing."""
        ...


class AgentModel(Protocol):
    async def turn(self, request: AgentRequest) -> AgentTurn:
        """One call to the model: it asks for tools or writes the draft. Raises AiBudgetReached,
        ModelRefused, InvalidModelOutput, ProviderUnavailable or ReplayMissing."""
        ...


class DraftJobQueue(Protocol):
    async def enqueue(self, job_id: UUID, kind: JobKind = JobKind.NOTE) -> None: ...


class AuditLog(Protocol):
    """The append-only log of who saw, changed or asked for what."""

    async def record(self, event: NewAuditEvent) -> AuditEvent: ...

    async def record_view(self, event: NewAuditEvent) -> AuditEvent | None:
        """Records a view unless the same person saw the same thing in the last 15 minutes (then
        None). Raises ValueError for an event that isn't a view."""
        ...


class FacilityRepository(Protocol):
    async def list_facilities(self) -> list[StoredFacility]: ...

    async def get_facility(self, key: str) -> StoredFacility:
        """Raises NotFound."""
        ...

    async def update_facility(
        self, key: str, settings: FacilitySettings, expected_version: int, changed_by: UUID
    ) -> StoredFacility:
        """Saves the admin's edit and its history row. Raises NotFound or StaleVersion."""
        ...


class PatientRepository(Protocol):
    async def list_patients(self, facility_key: str) -> list[PatientSummary]: ...

    async def get_patient(self, patient_id: UUID) -> PatientRecord:
        """Raises NotFound."""
        ...

    async def get_patient_by_encounter(self, encounter_id: UUID) -> PatientRecord:
        """The patient a rough note, job or note belongs to. Raises NotFound."""
        ...


class NoteRepository(Protocol):
    async def add_rough_note(
        self,
        note: RoughNote,
        idempotency_key: str,
        body_hash: str,
        daily_cap: int | None = None,
    ) -> tuple[RoughNote, DraftJob]:
        """The same key and body return the first pair; the same key with another body raises
        IdempotencyConflict. With a `daily_cap`, a new note past the author's cap for the day
        raises DailyCapReached."""
        ...

    async def get_rough_note(self, rough_note_id: UUID) -> RoughNote: ...

    async def get_job(self, job_id: UUID) -> DraftJob: ...

    async def claim_job(self, job_id: UUID) -> RoughNote | None:
        """Moves a queued job to running and returns its rough note; None if already claimed."""
        ...

    async def complete_job(self, job_id: UUID, note: Note) -> None: ...

    async def fail_job(self, job_id: UUID, failure: JobFailure) -> None: ...

    async def shift_rough_notes(
        self, encounter_id: UUID, shift: ShiftRef, *, persona: bool | None = None
    ) -> list[RoughNote]:
        """This shift's rough notes for the encounter, oldest first (the checklist reads them);
        with `persona`, only one side's (a demo persona's, or invited people's)."""
        ...

    async def shift_entries(
        self, encounter_id: UUID, shift: ShiftRef, *, persona: bool | None = None
    ) -> list[ShiftEntry]:
        """This shift's rough notes with their jobs and note statuses, oldest first; with
        `persona`, only one side's."""
        ...

    async def get_note(self, note_id: UUID) -> Note: ...

    async def save_draft(self, note: Note, expected_version: int, *, edited_by: UUID) -> Note:
        """Saves a nurse's change to the draft. Raises StaleVersion or NoteLocked."""
        ...

    async def sign(self, note_id: UUID, expected_version: int, record: SignedNote) -> Note:
        """Writes the signed record. Raises StaleVersion or NoteLocked."""
        ...

    async def discard(self, note_id: UUID, expected_version: int, discard: Discard) -> Note:
        """Raises StaleVersion or NoteLocked."""
        ...

    async def redraft(
        self, rough_note_id: UUID, author_id: UUID, now: datetime, daily_cap: int | None = None
    ) -> tuple[DraftJob, bool]:
        """ "Try drafting again": the open job as it is, or a new job after a retryable failure,
        and whether it is new. Raises NotFound, Forbidden, AlreadyDrafted, NotRetryable or
        DailyCapReached."""
        ...

    async def written_by_persona(self, rough_note_id: UUID) -> bool:
        """Whether the rough note's author is a demo persona. Raises NotFound without the note."""
        ...

    async def jobs_since(self, author_id: UUID, since: datetime) -> int:
        """How many draft jobs were created at or after `since` for this author's rough notes."""
        ...

    async def resend_due(self, job_ids: list[UUID], *, limit: int) -> list[UUID]:
        """The jobs, among `job_ids`, whose message should be sent again, marked as sent now: at
        most `limit`, the longest waiting first."""
        ...

    async def queued_job_ids(self) -> list[UUID]:
        """Every queued job, oldest first: the worker re-enqueues them at startup."""
        ...

    async def fail_running_jobs(self, failure: JobFailure) -> int:
        """Fails every running job (a crash left it) and returns how many there were."""
        ...


class HandoffRepository(Protocol):
    """Handoffs: each row is the job and, once it has succeeded, its draft."""

    async def add(
        self, handoff: Handoff, idempotency_key: str, daily_cap: int | None = None
    ) -> Handoff:
        """Saves a new request. The same person's same key returns the first one; that key used for
        another patient raises IdempotencyConflict. With a `daily_cap`, a new request past the
        person's cap for the day raises DailyCapReached (notes and handoffs count together)."""
        ...

    async def get(self, handoff_id: UUID) -> Handoff:
        """Raises NotFound."""
        ...

    async def latest(self, encounter_id: UUID, *, persona: bool) -> Handoff | None:
        """The newest one that side asked for (demo personas, or invited people), whatever its
        status."""
        ...

    async def claim(self, handoff_id: UUID) -> Handoff | None:
        """Moves a queued one to running and returns it; None if it was already claimed."""
        ...

    async def complete(
        self, handoff_id: UUID, draft: HandoffDraft, generation: GenerationInfo
    ) -> None:
        """Raises NotFound when it is no longer open."""
        ...

    async def fail(
        self, handoff_id: UUID, failure: JobFailure, generation: GenerationInfo | None = None
    ) -> None:
        """With a `generation` when the run was billed. Raises NotFound when it is no longer
        open."""
        ...

    async def resend_due(self, handoff_ids: list[UUID], *, limit: int) -> list[UUID]:
        """As for draft jobs: those whose message should be sent again, marked as sent now."""
        ...

    async def queued_ids(self) -> list[UUID]:
        """Every queued one, oldest first: the in-process worker takes them up at startup."""
        ...

    async def fail_running(self, failure: JobFailure) -> int:
        """Fails every running one (a crash left it) and returns how many there were."""
        ...

    async def count_since(self, requested_by: UUID, since: datetime) -> int:
        """How many this person asked for at or after `since`."""
        ...


class EmbeddingProvider(Protocol):
    """Turns texts into vectors of `dimension` floats, normalised. "query" is a note's text,
    "passage" a glossary entry; a model may embed the two differently."""

    model_name: str
    dimension: int

    async def embed(
        self, texts: Sequence[str], *, kind: Literal["query", "passage"]
    ) -> list[list[float]]: ...


class GlossaryRetriever(Protocol):
    async def retrieve(self, redacted_text: str, locale: Locale) -> list[GlossaryMatch]:
        """The glossary entries that explain words in a redacted note, for the facility's locale:
        every exact or variant hit, then the rest by fused rank."""
        ...


class ChartReader(Protocol):
    """What the chart tools read with. It has no method that writes, so no tool can."""

    async def patient(self, encounter_id: UUID) -> PatientRecord:
        """Raises NotFound."""
        ...

    async def shift_notes(
        self, encounter_id: UUID, shift: ShiftRef, *, persona: bool
    ) -> list[RoughNote]:
        """The shift's rough notes of one side (a demo persona's, or invited people's), oldest
        first."""
        ...

    async def latest_handoff(self, encounter_id: UUID, *, persona: bool) -> Handoff | None:
        """The newest handoff of one side that has a draft."""
        ...


class Toolbox(Protocol):
    """The chart tools one caller may use. `call` is the only way to run one."""

    @property
    def specs(self) -> tuple[ToolSpec, ...]: ...

    async def call(self, name: str, arguments: Mapping[str, Any]) -> ToolOutcome:
        """Runs one tool. An unknown name, wrong arguments or something the caller may not read
        is an answer with an `error`, never an exception, so an agent's run goes on."""
        ...
