"""One handoff case as a chart the real tools can read, without a database."""

from uuid import UUID

from nursing_core.domain.audit import AuditSource
from nursing_core.domain.errors import NotFound
from nursing_core.domain.grants import Caller
from nursing_core.domain.handoff import Handoff
from nursing_core.domain.notes import RoughNote
from nursing_core.domain.patient import PatientRecord
from nursing_core.domain.shifts import ShiftRef
from nursing_core.domain.users import Role

from nursing_evals.cases import SyntheticCase, to_patient_record, to_rough_notes
from nursing_evals.runner import facility_for


class CaseChart:
    """Core's `ChartReader` for one case's patient, and the caller it is read for: a staff nurse
    of the case's facility, on the shift of its notes."""

    def __init__(self, case: SyntheticCase) -> None:
        facility = facility_for(case.facility_key)
        self.record = to_patient_record(case, facility)
        self._notes = to_rough_notes(case, facility)
        self.caller = Caller(
            user_id=self._notes[0].author_id,
            role=Role.STAFF_NURSE,
            facility_key=case.facility_key,
            persona=False,
            encounter_id=self.record.encounter_id,
            shift=self._notes[0].shift,
            source=AuditSource.AGENT,
        )

    def _only_this_patient(self, encounter_id: UUID) -> None:
        if encounter_id != self.record.encounter_id:
            raise NotFound

    async def patient(self, encounter_id: UUID) -> PatientRecord:
        self._only_this_patient(encounter_id)
        return self.record

    async def shift_notes(
        self, encounter_id: UUID, shift: ShiftRef, *, persona: bool
    ) -> list[RoughNote]:
        self._only_this_patient(encounter_id)
        return [note for note in self._notes if note.shift == shift]

    async def latest_handoff(self, encounter_id: UUID, *, persona: bool) -> Handoff | None:
        self._only_this_patient(encounter_id)
        return None
