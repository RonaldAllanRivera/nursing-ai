"""What the routes write to the audit log: a view of a patient or a note."""

from uuid import UUID

from nursing_core.domain.audit import AuditKind, AuditSource, NewAuditEvent
from nursing_core.ports import AuditLog

from nursing_api.deps import Nurse


async def viewed(
    audit: AuditLog,
    nurse: Nurse,
    kind: AuditKind,
    *,
    encounter_id: UUID | None,
    subject_id: UUID | None,
) -> None:
    """Records that this nurse opened this subject (`AuditLog.record_view`: once per 15 minutes).

    It never catches: if the row can't be written the request fails (no view without a record)."""
    await audit.record_view(
        NewAuditEvent(
            kind=kind,
            source=AuditSource.API,
            actor_id=nurse.user.id,
            encounter_id=encounter_id,
            subject_id=subject_id,
        )
    )
