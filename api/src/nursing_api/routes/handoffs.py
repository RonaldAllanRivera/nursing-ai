"""Handoff drafts: ask for one, then read it when it is ready. It is always an unsigned draft."""

from typing import Annotated
from uuid import UUID, uuid4

import structlog
from fastapi import APIRouter, Depends, Header, Request, Response
from nursing_core.domain.audit import AuditKind
from nursing_core.domain.errors import DailyCapReached, NotFound
from nursing_core.domain.handoff import Handoff, HandoffMode
from nursing_core.domain.jobs import JobKind, JobStatus
from nursing_core.domain.patient import PatientRecord
from nursing_core.storage.handoffs import PgHandoffRepository

from nursing_api.audit import viewed
from nursing_api.deps import (
    AuditDep,
    ClockDep,
    NotesDep,
    Nurse,
    NurseDep,
    PatientsDep,
    QueueDep,
    ensure_own_facility,
)
from nursing_api.problems import (
    DailyDraftLimit,
    HeaderRefused,
    NoShiftNotes,
    PreconditionRequired,
    problems,
)
from nursing_api.routes import CSRF, SIGNED_IN, location_header
from nursing_api.routes.rough_notes import MAX_IDEMPOTENCY_KEY, daily_cap_for
from nursing_api.schemas import HandoffOut
from nursing_api.worker import DEMO_HANDOFF_MODE

router = APIRouter(prefix="/api/v1", tags=["handoffs"], dependencies=SIGNED_IN)
log = structlog.get_logger("nursing_api.handoffs")


def get_handoffs(request: Request) -> PgHandoffRepository:
    handoffs: PgHandoffRepository = request.app.state.handoffs
    return handoffs


HandoffsDep = Annotated[PgHandoffRepository, Depends(get_handoffs)]


def handoff_out(handoff: Handoff, patient: PatientRecord) -> HandoffOut:
    return HandoffOut(
        id=handoff.id,
        kind="unsigned_draft",
        encounter_id=handoff.encounter_id,
        shift=handoff.shift,
        mode=handoff.mode,
        status=handoff.status,
        failure=handoff.failure,
        draft=handoff.draft,
        generation=handoff.generation,
        created_at=handoff.created_at,
        patient=patient.summary,
    )


async def read_handoff(
    handoff: Handoff,
    patient: PatientRecord,
    nurse: Nurse,
    handoffs: PgHandoffRepository,
    queue: QueueDep,
    audit: AuditDep,
) -> HandoffOut:
    """Answers a poll: sends the message again if no worker has taken the handoff up, and records
    a view once there is a draft to see. A poll before that is no view: it would start the 15
    minutes in which a second look adds no row, and the read that shows the draft would leave none.

    As `resend_stuck` does for a note's job: the database picks the handoff and marks it sent, so
    it goes again at most once a minute, and a failed send never fails the poll.
    """
    if handoff.status in (JobStatus.QUEUED, JobStatus.RUNNING):
        for handoff_id in await handoffs.resend_due([handoff.id], limit=1):
            try:
                await queue.enqueue(handoff_id, JobKind.HANDOFF)
            except Exception as error:  # the poll answers anyway
                log.warning(
                    "handoff resend failed",
                    job_id=str(handoff_id),
                    error_class=type(error).__name__,
                )
    if handoff.draft is not None:
        await record_handoff_view(audit, nurse, handoff)
    return handoff_out(handoff, patient)


async def record_handoff_view(audit: AuditDep, nurse: Nurse, handoff: Handoff) -> None:
    await viewed(
        audit,
        nurse,
        AuditKind.HANDOFF_VIEWED,
        encounter_id=handoff.encounter_id,
        subject_id=handoff.id,
    )


@router.post(
    "/patients/{patient_id}/handoffs",
    status_code=202,
    response_model=HandoffOut,
    responses={
        202: {"headers": location_header("The handoff to poll")},
        **problems(401, 403, 404, 409, 422, 423, 428, 429),
    },
    dependencies=CSRF,
)
async def ask_for_handoff(
    patient_id: UUID,
    response: Response,
    request: Request,
    nurse: NurseDep,
    clock: ClockDep,
    patients: PatientsDep,
    notes: NotesDep,
    handoffs: HandoffsDep,
    queue: QueueDep,
    audit: AuditDep,
    idempotency_key: Annotated[
        str | None,
        Header(
            alias="Idempotency-Key",
            description="Required: 428 without it. The same key returns the first handoff.",
        ),
    ] = None,
) -> HandoffOut:
    """Starts a handoff draft from the shift's rough notes and the patient's chart. 409
    `no_shift_notes` when the shift has no note yet. It counts toward the daily draft cap."""
    if not idempotency_key:
        raise PreconditionRequired
    if len(idempotency_key) > MAX_IDEMPOTENCY_KEY:
        raise HeaderRefused("header.Idempotency-Key", "too long")
    patient = await patients.get_patient(patient_id)
    ensure_own_facility(nurse, patient)
    # Only the notes of the nurse's own side count: a demo persona never drafts from an invited
    # person's notes, nor the other way round.
    if not await notes.shift_rough_notes(
        patient.encounter_id, nurse.shift, persona=nurse.user.persona
    ):
        raise NoShiftNotes
    asked = Handoff(
        id=uuid4(),
        encounter_id=patient.encounter_id,
        requested_by=nurse.user.id,
        shift=nurse.shift,
        # A persona is always packed (no agent run for a replay); an invited nurse gets the setting.
        mode=DEMO_HANDOFF_MODE
        if nurse.user.persona
        else HandoffMode(request.app.state.settings.handoff_mode),
        status=JobStatus.QUEUED,
        failure=None,
        draft=None,
        generation=None,
        created_at=clock.now(),
    )
    try:
        stored = await handoffs.add(asked, idempotency_key, daily_cap=daily_cap_for(request, nurse))
    except DailyCapReached:
        raise DailyDraftLimit from None
    # A repeat sends the message again only while the handoff is still `queued`, which is what an
    # earlier failed send leaves behind; a duplicate message is harmless, one worker wins the claim.
    if stored.id == asked.id or stored.status is JobStatus.QUEUED:
        await queue.enqueue(stored.id, JobKind.HANDOFF)
    # A repeat can answer with a draft already written, which is a view of the chart's text.
    if stored.id != asked.id and stored.draft is not None:
        await record_handoff_view(audit, nurse, stored)
    response.headers["Location"] = f"/api/v1/handoffs/{stored.id}"
    return handoff_out(stored, patient)


@router.get(
    "/patients/{patient_id}/handoffs/latest",
    response_model=HandoffOut,
    responses=problems(401, 403, 404, 422, 423),
)
async def latest_handoff(
    patient_id: UUID,
    nurse: NurseDep,
    patients: PatientsDep,
    handoffs: HandoffsDep,
    queue: QueueDep,
    audit: AuditDep,
) -> HandoffOut:
    """The newest handoff of this patient, whatever its status; 404 when there is none."""
    patient = await patients.get_patient(patient_id)
    ensure_own_facility(nurse, patient)
    handoff = await handoffs.latest(patient.encounter_id, persona=nurse.user.persona)
    if handoff is None:
        raise NotFound("no handoff yet")
    return await read_handoff(handoff, patient, nurse, handoffs, queue, audit)


@router.get(
    "/handoffs/{handoff_id}",
    response_model=HandoffOut,
    responses=problems(401, 403, 404, 422, 423),
)
async def get_handoff(
    handoff_id: UUID,
    nurse: NurseDep,
    patients: PatientsDep,
    handoffs: HandoffsDep,
    queue: QueueDep,
    audit: AuditDep,
) -> HandoffOut:
    """One handoff: poll it until its status is `succeeded` or `failed`."""
    handoff = await handoffs.get(handoff_id)
    patient = await patients.get_patient_by_encounter(handoff.encounter_id)
    ensure_own_facility(nurse, patient)
    # As a note (`find_note`): the other side's handoff (a demo persona against an invited person,
    # whose handoffs share the demo facilities) looks like no handoff at all, and is never sent
    # again or recorded as viewed from here.
    if await handoffs.requested_by_persona(handoff.id) is not nurse.user.persona:
        raise NotFound("no such handoff")
    return await read_handoff(handoff, patient, nurse, handoffs, queue, audit)
