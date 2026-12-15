"""Handoff drafts: ask for one, then read it when it is ready. It is always an unsigned draft."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Header
from fastapi.responses import JSONResponse

from nursing_api.deps import NurseDep, PatientsDep, ensure_own_facility
from nursing_api.problems import HeaderRefused, PreconditionRequired, not_built, problems
from nursing_api.routes import CSRF, SIGNED_IN, location_header
from nursing_api.routes.rough_notes import MAX_IDEMPOTENCY_KEY
from nursing_api.schemas import HandoffOut

router = APIRouter(prefix="/api/v1", tags=["handoffs"], dependencies=SIGNED_IN)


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
    nurse: NurseDep,
    patients: PatientsDep,
    idempotency_key: Annotated[
        str | None,
        Header(
            alias="Idempotency-Key",
            description="Required: 428 without it. The same key returns the first handoff.",
        ),
    ] = None,
) -> JSONResponse:
    """Starts a handoff draft from the shift's rough notes and the patient's chart. 409
    `no_shift_notes` when the shift has no note yet. It counts toward the daily draft cap."""
    if not idempotency_key:
        raise PreconditionRequired
    if len(idempotency_key) > MAX_IDEMPOTENCY_KEY:
        raise HeaderRefused("header.Idempotency-Key", "too long")
    ensure_own_facility(nurse, await patients.get_patient(patient_id))
    return not_built()


@router.get(
    "/patients/{patient_id}/handoffs/latest",
    response_model=HandoffOut,
    responses=problems(401, 403, 404, 422, 423),
)
async def latest_handoff(patient_id: UUID, nurse: NurseDep, patients: PatientsDep) -> JSONResponse:
    """The newest handoff of this patient, whatever its status; 404 when there is none."""
    ensure_own_facility(nurse, await patients.get_patient(patient_id))
    return not_built()


@router.get(
    "/handoffs/{handoff_id}",
    response_model=HandoffOut,
    responses=problems(401, 403, 404, 422, 423),
)
async def get_handoff(handoff_id: UUID, nurse: NurseDep) -> JSONResponse:
    """One handoff: poll it until its status is `succeeded` or `failed`."""
    del handoff_id, nurse
    return not_built()
