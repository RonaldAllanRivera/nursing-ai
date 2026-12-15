"""The ports: in-test fakes satisfy them, which pyright checks through the typed assignments."""

import inspect
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Literal, get_type_hints
from uuid import UUID

import pytest
from nursing_core.clock import FixedClock, SystemClock
from nursing_core.domain.facility import FacilitySettings, Locale, StoredFacility, preset
from nursing_core.domain.glossary import GlossaryMatch
from nursing_core.domain.handoff import Handoff, HandoffDraft
from nursing_core.domain.hashing import SignedNote
from nursing_core.domain.jobs import DraftJob, JobFailure, JobKind, ShiftEntry
from nursing_core.domain.model_output import DraftRequest, ProviderResult
from nursing_core.domain.notes import Discard, GenerationInfo, Note, RoughNote
from nursing_core.domain.patient import PatientRecord, PatientSummary
from nursing_core.domain.shifts import ShiftRef
from nursing_core.ports import (
    ChartReader,
    Clock,
    DraftJobQueue,
    EmbeddingProvider,
    FacilityRepository,
    GlossaryRetriever,
    HandoffRepository,
    LlmProvider,
    NoteRepository,
    PatientRepository,
)
from nursing_core.storage.notes import PgNoteRepository


class FakeProvider:
    async def draft_fdar(self, request: DraftRequest) -> ProviderResult:
        raise NotImplementedError


class FakeQueue:
    def __init__(self) -> None:
        self.queued: list[tuple[UUID, JobKind]] = []

    async def enqueue(self, job_id: UUID, kind: JobKind = JobKind.NOTE) -> None:
        self.queued.append((job_id, kind))


class FakeFacilities:
    async def list_facilities(self) -> list[StoredFacility]:
        return [StoredFacility(profile=preset("PH", "ph-demo", "SYNTHETIC"), version=1)]

    async def get_facility(self, key: str) -> StoredFacility:
        raise NotImplementedError

    async def update_facility(
        self, key: str, settings: FacilitySettings, expected_version: int, changed_by: UUID
    ) -> StoredFacility:
        raise NotImplementedError


class FakePatients:
    async def list_patients(self, facility_key: str) -> list[PatientSummary]:
        return []

    async def get_patient(self, patient_id: UUID) -> PatientRecord:
        raise NotImplementedError

    async def get_patient_by_encounter(self, encounter_id: UUID) -> PatientRecord:
        raise NotImplementedError


class FakeNotes:
    async def add_rough_note(
        self,
        note: RoughNote,
        idempotency_key: str,
        body_hash: str,
        daily_cap: int | None = None,
    ) -> tuple[RoughNote, DraftJob]:
        raise NotImplementedError

    async def get_rough_note(self, rough_note_id: UUID) -> RoughNote:
        raise NotImplementedError

    async def get_job(self, job_id: UUID) -> DraftJob:
        raise NotImplementedError

    async def claim_job(self, job_id: UUID) -> RoughNote | None:
        return None

    async def complete_job(self, job_id: UUID, note: Note) -> None:
        raise NotImplementedError

    async def fail_job(self, job_id: UUID, failure: JobFailure) -> None:
        raise NotImplementedError

    async def shift_rough_notes(
        self, encounter_id: UUID, shift: ShiftRef, *, persona: bool | None = None
    ) -> list[RoughNote]:
        return []

    async def shift_entries(
        self, encounter_id: UUID, shift: ShiftRef, *, persona: bool | None = None
    ) -> list[ShiftEntry]:
        return []

    async def get_note(self, note_id: UUID) -> Note:
        raise NotImplementedError

    async def save_draft(self, note: Note, expected_version: int, *, edited_by: UUID) -> Note:
        raise NotImplementedError

    async def sign(self, note_id: UUID, expected_version: int, record: SignedNote) -> Note:
        raise NotImplementedError

    async def discard(self, note_id: UUID, expected_version: int, discard: Discard) -> Note:
        raise NotImplementedError

    async def redraft(
        self, rough_note_id: UUID, author_id: UUID, now: datetime, daily_cap: int | None = None
    ) -> tuple[DraftJob, bool]:
        raise NotImplementedError

    async def written_by_persona(self, rough_note_id: UUID) -> bool:
        return False

    async def jobs_since(self, author_id: UUID, since: datetime) -> int:
        return 0

    async def resend_due(self, job_ids: list[UUID], *, limit: int) -> list[UUID]:
        return []

    async def queued_job_ids(self) -> list[UUID]:
        return []

    async def fail_running_jobs(self, failure: JobFailure) -> int:
        return 0


class FakeHandoffs:
    async def add(
        self, handoff: Handoff, idempotency_key: str, daily_cap: int | None = None
    ) -> Handoff:
        return handoff

    async def get(self, handoff_id: UUID) -> Handoff:
        raise NotImplementedError

    async def latest(self, encounter_id: UUID, *, persona: bool) -> Handoff | None:
        return None

    async def claim(self, handoff_id: UUID) -> Handoff | None:
        return None

    async def complete(
        self, handoff_id: UUID, draft: HandoffDraft, generation: GenerationInfo
    ) -> None:
        raise NotImplementedError

    async def fail(
        self, handoff_id: UUID, failure: JobFailure, generation: GenerationInfo | None = None
    ) -> None:
        raise NotImplementedError

    async def resend_due(self, handoff_ids: list[UUID], *, limit: int) -> list[UUID]:
        return []

    async def queued_ids(self) -> list[UUID]:
        return []

    async def fail_running(self, failure: JobFailure) -> int:
        return 0

    async def count_since(self, requested_by: UUID, since: datetime) -> int:
        return 0


class FakeEmbeddings:
    model_name = "fake"
    dimension = 2

    async def embed(
        self, texts: Sequence[str], *, kind: Literal["query", "passage"]
    ) -> list[list[float]]:
        return [[1.0, 0.0] for _ in texts]


class FakeRetriever:
    async def retrieve(self, redacted_text: str, locale: Locale) -> list[GlossaryMatch]:
        return []


@pytest.mark.asyncio
async def test_in_test_fakes_satisfy_the_ports() -> None:
    clocks: list[Clock] = [SystemClock(), FixedClock(datetime(2026, 11, 12, tzinfo=UTC))]
    provider: LlmProvider = FakeProvider()
    queue: DraftJobQueue = (sent := FakeQueue())
    facilities: FacilityRepository = FakeFacilities()
    patients: PatientRepository = FakePatients()
    notes: NoteRepository = FakeNotes()
    handoffs: HandoffRepository = FakeHandoffs()
    embeddings: EmbeddingProvider = FakeEmbeddings()
    retriever: GlossaryRetriever = FakeRetriever()

    assert all(clock.now().tzinfo is UTC for clock in clocks)
    assert provider is not None
    job_id = UUID("00000000-0000-4000-8000-000000000001")
    await queue.enqueue(job_id)  # a job is a note's unless it says otherwise
    await queue.enqueue(job_id, JobKind.HANDOFF)
    assert sent.queued == [(job_id, JobKind.NOTE), (job_id, JobKind.HANDOFF)]
    assert [stored.profile.key for stored in await facilities.list_facilities()] == ["ph-demo"]
    assert await patients.list_patients("ph-demo") == []
    assert await notes.claim_job(job_id) is None
    assert await handoffs.latest(job_id, persona=True) is None
    assert await embeddings.embed(["hilo"], kind="query") == [[1.0, 0.0]]
    assert await retriever.retrieve("pt c/o hilo", Locale.EN_PH) == []


def _methods(cls: type) -> dict[str, inspect.Signature]:
    return {
        name: inspect.signature(member)
        for name, member in vars(cls).items()
        if inspect.isfunction(member) and not name.startswith("_")
    }


def test_note_repository_port_matches_the_implementation() -> None:
    # The port is what the API and worker are typed against; a method the Postgres repository
    # has and the port lacks is a contract nobody can see.
    port, real = _methods(NoteRepository), _methods(PgNoteRepository)
    assert sorted(port) == sorted(real)
    for name in port:
        params = [(p.name, p.kind, p.default) for p in port[name].parameters.values()]
        real_params = [(p.name, p.kind, p.default) for p in real[name].parameters.values()]
        assert params == real_params, name
        port_hints = get_type_hints(getattr(NoteRepository, name))
        assert port_hints == get_type_hints(getattr(PgNoteRepository, name)), name


def test_the_chart_reader_only_reads() -> None:
    # Every tool gets its data from this port alone. A method added here is a thing a model can
    # reach, so a new name is a decision: it must read, and never write.
    methods = {name for name, _ in inspect.getmembers(ChartReader, inspect.isfunction)}
    assert {name for name in methods if not name.startswith("_")} == {
        "patient",
        "shift_notes",
        "latest_handoff",
    }
