"""What the chart tools read with: the patient, one side's shift notes, the newest handoff draft.

Every method reads and none writes, so a tool built on this can't change the chart.
"""

from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine

from nursing_core.domain.handoff import Handoff
from nursing_core.domain.notes import RoughNote
from nursing_core.domain.patient import PatientRecord
from nursing_core.domain.shifts import ShiftRef
from nursing_core.ports import Clock
from nursing_core.storage import tables
from nursing_core.storage.patients import PgPatientRepository
from nursing_core.storage.rows import AnyRow, handoff_from_row, shift_from_row

_ROUGH = tables.rough_note
_HANDOFF = tables.handoff
_USER = tables.app_user


def _rough_note(row: AnyRow) -> RoughNote:
    return RoughNote(
        id=row.id,
        encounter_id=row.encounter_id,
        author_id=row.author_id,
        text=row.text,
        written_at=row.written_at,
        shift=shift_from_row(row),
        note_format=row.note_format,
    )


class PgChartReader:
    """Core's `ChartReader` on Postgres. A side is the demo personas' or the invited people's."""

    def __init__(self, engine: AsyncEngine, clock: Clock) -> None:
        self._engine = engine
        self._patients = PgPatientRepository(engine, clock)

    async def patient(self, encounter_id: UUID) -> PatientRecord:
        """Raises NotFound."""
        return await self._patients.get_patient_by_encounter(encounter_id)

    async def shift_notes(
        self, encounter_id: UUID, shift: ShiftRef, *, persona: bool
    ) -> list[RoughNote]:
        query = (
            select(_ROUGH)
            .join(_USER, _USER.c.id == _ROUGH.c.author_id)
            .where(
                _ROUGH.c.encounter_id == encounter_id,
                _ROUGH.c.shift_code == shift.code,
                _ROUGH.c.shift_starts_at == shift.starts_at,
                _USER.c.persona.is_(persona),
            )
            .order_by(_ROUGH.c.written_at, _ROUGH.c.id)
        )
        async with self._engine.begin() as conn:
            return [_rough_note(row) for row in (await conn.execute(query)).all()]

    async def latest_handoff(self, encounter_id: UUID, *, persona: bool) -> Handoff | None:
        query = (
            select(_HANDOFF)
            .join(_USER, _USER.c.id == _HANDOFF.c.requested_by)
            .where(
                _HANDOFF.c.encounter_id == encounter_id,
                _USER.c.persona.is_(persona),
                func.jsonb_typeof(_HANDOFF.c.draft) == "object",
            )
            .order_by(_HANDOFF.c.created_at.desc(), _HANDOFF.c.id.desc())
            .limit(1)
        )
        async with self._engine.begin() as conn:
            row = (await conn.execute(query)).first()
        return None if row is None else handoff_from_row(row)
