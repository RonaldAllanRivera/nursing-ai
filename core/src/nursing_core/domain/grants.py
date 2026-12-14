"""Who a chart tool answers: one person, for one patient and one shift."""

from uuid import UUID

from pydantic import AwareDatetime

from nursing_core.domain import DomainModel
from nursing_core.domain.audit import AuditSource
from nursing_core.domain.shifts import ShiftRef
from nursing_core.domain.users import Role


class Caller(DomainModel):
    """The person a tool call is made for. The patient and the shift are fixed here, never taken
    from the call, so nothing written in a note can point a tool at another patient."""

    user_id: UUID
    role: Role
    facility_key: str | None  # None for the admin
    persona: bool  # a demo persona sees only the personas' notes, an invited person only theirs
    encounter_id: UUID
    shift: ShiftRef
    source: AuditSource  # what the audit log says the call came through


class Grant(DomainModel):
    """A caller an outside program may act as until it expires or is revoked. The token that names
    it is kept only as a hash, so it is never part of this."""

    id: UUID
    caller: Caller
    created_at: AwareDatetime
    expires_at: AwareDatetime  # 12 hours after `created_at` at most, which the database checks
    revoked_at: AwareDatetime | None
