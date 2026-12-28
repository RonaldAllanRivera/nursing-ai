"""The handoff repository: a handoff request is stored, claimed and finished like a draft job.

Every method is one transaction. Domain errors carry fixed messages: a database error's text
echoes row values, so none is ever passed on. The job rules (the lease, the attempts, the re-send
window) are the draft jobs' own: their constants and the due test are imported, not copied.
"""

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import and_, func, insert, or_, select, update
from sqlalchemy.ext.asyncio import AsyncEngine

from nursing_core.domain.audit import AuditKind, AuditSource, NewAuditEvent
from nursing_core.domain.errors import IdempotencyConflict, NotFound
from nursing_core.domain.handoff import Handoff, HandoffDraft
from nursing_core.domain.jobs import JobFailure, JobStatus
from nursing_core.domain.notes import GenerationInfo
from nursing_core.ports import Clock
from nursing_core.storage import tables
from nursing_core.storage.audit import append_event
from nursing_core.storage.daily_cap import check_cap, lock_author

# The integrator will make these two public: they take any job table, so the handoffs share them.
from nursing_core.storage.notes import (
    JOB_LEASE,
    MAX_JOB_ATTEMPTS,
    _due,  # pyright: ignore[reportPrivateUsage]
    _last_sent,  # pyright: ignore[reportPrivateUsage]
)
from nursing_core.storage.rows import handoff_from_row, shift_columns

_HANDOFF = tables.handoff
_USER = tables.app_user


class PgHandoffRepository:
    def __init__(self, engine: AsyncEngine, clock: Clock) -> None:
        self._engine = engine
        self._clock = clock

    async def add(
        self, handoff: Handoff, idempotency_key: str, daily_cap: int | None = None
    ) -> Handoff:
        """Saves a new request. The same person's same key returns the first one, at the cap or
        not; that key used for another patient raises IdempotencyConflict. A new request past the
        `daily_cap` raises DailyCapReached. The person's lock is taken first and held to the
        end, so two requests at once can't both pass the cap or both insert the key."""
        if (
            handoff.status is not JobStatus.QUEUED
            or handoff.failure is not None
            or handoff.draft is not None
            or handoff.generation is not None
        ):
            raise ValueError("only a queued handoff with no outcome can be added")
        async with self._engine.begin() as conn:
            await lock_author(conn, handoff.requested_by)
            existing = (
                await conn.execute(
                    select(_HANDOFF).where(
                        _HANDOFF.c.requested_by == handoff.requested_by,
                        _HANDOFF.c.idempotency_key == idempotency_key,
                    )
                )
            ).one_or_none()
            if existing is not None:
                if existing.encounter_id != handoff.encounter_id:
                    raise IdempotencyConflict("the idempotency key was used for another request")
                return handoff_from_row(existing)
            await check_cap(conn, handoff.requested_by, daily_cap, handoff.created_at)
            # `failure`, `draft`, `generation`, `claimed_at` and `sent_at` stay out of the insert:
            # a None written to a JSONB column would be JSON null, which the table refuses.
            row = (
                await conn.execute(
                    insert(_HANDOFF)
                    .values(
                        id=handoff.id,
                        encounter_id=handoff.encounter_id,
                        requested_by=handoff.requested_by,
                        idempotency_key=idempotency_key,
                        mode=handoff.mode.value,
                        status=handoff.status.value,
                        created_at=handoff.created_at,
                        updated_at=handoff.created_at,
                        **shift_columns(handoff.shift),
                    )
                    .returning(*_HANDOFF.c)
                )
            ).one()
            return handoff_from_row(row)

    async def get(self, handoff_id: UUID) -> Handoff:
        async with self._engine.begin() as conn:
            row = (
                await conn.execute(select(_HANDOFF).where(_HANDOFF.c.id == handoff_id))
            ).one_or_none()
        if row is None:
            raise NotFound("no such handoff")
        return handoff_from_row(row)

    async def requested_by_persona(self, handoff_id: UUID) -> bool:
        """Whether a demo persona asked for the handoff. Raises NotFound without the handoff."""
        async with self._engine.begin() as conn:
            persona = (
                await conn.execute(
                    select(_USER.c.persona)
                    .join(_HANDOFF, _HANDOFF.c.requested_by == _USER.c.id)
                    .where(_HANDOFF.c.id == handoff_id)
                )
            ).scalar_one_or_none()
        if persona is None:
            raise NotFound("no such handoff")
        return persona

    async def latest(self, encounter_id: UUID, *, persona: bool) -> Handoff | None:
        """The newest handoff, whatever its status, that a demo persona (or an invited person)
        asked for."""
        async with self._engine.begin() as conn:
            row = (
                await conn.execute(
                    select(_HANDOFF)
                    .join(_USER, _USER.c.id == _HANDOFF.c.requested_by)
                    .where(_HANDOFF.c.encounter_id == encounter_id, _USER.c.persona == persona)
                    .order_by(_HANDOFF.c.created_at.desc(), _HANDOFF.c.id.desc())
                    .limit(1)
                )
            ).one_or_none()
        return None if row is None else handoff_from_row(row)

    async def claim(self, handoff_id: UUID) -> Handoff | None:
        """Claims a queued handoff, or a running one whose lease ran out, and adds an attempt.

        The claim that would be the fourth fails it (`provider_error`) and returns None.
        """
        now = self._clock.now()
        async with self._engine.begin() as conn:
            claimed = (
                await conn.execute(
                    update(_HANDOFF)
                    .where(
                        _HANDOFF.c.id == handoff_id,
                        or_(
                            _HANDOFF.c.status == JobStatus.QUEUED.value,
                            and_(
                                _HANDOFF.c.status == JobStatus.RUNNING.value,
                                or_(
                                    _HANDOFF.c.claimed_at.is_(None),
                                    _HANDOFF.c.claimed_at < now - JOB_LEASE,
                                ),
                            ),
                        ),
                    )
                    .values(
                        status=JobStatus.RUNNING.value,
                        claimed_at=now,
                        attempts=_HANDOFF.c.attempts + 1,
                        updated_at=now,
                    )
                    .returning(*_HANDOFF.c)
                )
            ).one_or_none()
            if claimed is None:
                return None
            if claimed.attempts > MAX_JOB_ATTEMPTS:
                await conn.execute(
                    update(_HANDOFF)
                    .where(_HANDOFF.c.id == handoff_id)
                    .values(
                        status=JobStatus.FAILED.value,
                        failure=JobFailure.PROVIDER_ERROR.value,
                        updated_at=now,
                    )
                )
                return None
            return handoff_from_row(claimed)

    async def complete(
        self,
        handoff_id: UUID,
        draft: HandoffDraft,
        generation: GenerationInfo,
        *,
        steps: int | None = None,
        tool_calls: int | None = None,
    ) -> None:
        """Stores the draft on the running handoff and records that it was drafted, in one
        transaction: the draft and its audit row are saved together or not at all. The worker
        has nobody signed in, so the event's source is `system` and its actor the requester.
        Raises NotFound when the handoff is no longer open."""
        now = self._clock.now()
        async with self._engine.begin() as conn:
            done = (
                await conn.execute(
                    update(_HANDOFF)
                    .where(
                        _HANDOFF.c.id == handoff_id,
                        _HANDOFF.c.status == JobStatus.RUNNING.value,
                    )
                    .values(
                        status=JobStatus.SUCCEEDED.value,
                        draft=draft.model_dump(mode="json"),
                        generation=generation.model_dump(mode="json"),
                        updated_at=now,
                    )
                    .returning(_HANDOFF.c.requested_by, _HANDOFF.c.encounter_id, _HANDOFF.c.mode)
                )
            ).one_or_none()
            if done is None:
                raise NotFound("no running handoff")
            # Only ids, counts and the model's own names: never a note's words.
            details: dict[str, str | int | bool] = {
                "mode": done.mode,
                "model": generation.model,
                "prompt_version": generation.prompt_version,
            }
            if steps is not None:
                details["steps"] = steps
            if tool_calls is not None:
                details["tool_calls"] = tool_calls
            event = NewAuditEvent(
                kind=AuditKind.HANDOFF_DRAFTED,
                source=AuditSource.SYSTEM,
                actor_id=done.requested_by,
                encounter_id=done.encounter_id,
                subject_id=handoff_id,
                details=details,
            )
            await append_event(conn, event, now)  # last: it holds the chain's lock

    async def fail(
        self, handoff_id: UUID, failure: JobFailure, generation: GenerationInfo | None = None
    ) -> None:
        """Marks a queued or running handoff failed, keeping the generation of a billed run.
        Raises NotFound if there is no such open handoff."""
        values: dict[str, Any] = {
            "status": JobStatus.FAILED.value,
            "failure": failure.value,
            "updated_at": self._clock.now(),
        }
        if generation is not None:  # left out otherwise: the column stays SQL NULL
            values["generation"] = generation.model_dump(mode="json")
        async with self._engine.begin() as conn:
            failed = await conn.scalar(
                update(_HANDOFF)
                .where(
                    _HANDOFF.c.id == handoff_id,
                    _HANDOFF.c.status.in_([JobStatus.QUEUED.value, JobStatus.RUNNING.value]),
                )
                .values(**values)
                .returning(_HANDOFF.c.id)
            )
        if failed is None:
            raise NotFound("no open handoff")

    async def resend_due(self, handoff_ids: list[UUID], *, limit: int) -> list[UUID]:
        """The handoffs, among `handoff_ids`, whose message should be sent again, marked as sent
        now: at most `limit`, those whose last send is oldest first. One conditional UPDATE both
        picks and marks, so two polls at once get a handoff between them only once."""
        if not handoff_ids:
            return []
        now = self._clock.now()
        # Picked from a second copy of the table, so the subquery stands alone instead of being
        # tied to the row the UPDATE is looking at.
        picked = _HANDOFF.alias("picked")
        longest_waiting = (
            select(picked.c.id)
            .where(picked.c.id.in_(handoff_ids), _due(picked, now))
            .order_by(_last_sent(picked), picked.c.id)
            .limit(limit)
        )
        async with self._engine.begin() as conn:
            result = await conn.execute(
                update(_HANDOFF)
                .where(_HANDOFF.c.id.in_(longest_waiting), _due(_HANDOFF, now))
                .values(sent_at=now)
                .returning(_HANDOFF.c.id)
            )
            return [row.id for row in result]

    async def queued_ids(self) -> list[UUID]:
        """Every queued handoff, oldest first: the worker takes them up at startup."""
        async with self._engine.begin() as conn:
            rows = await conn.scalars(
                select(_HANDOFF.c.id)
                .where(_HANDOFF.c.status == JobStatus.QUEUED.value)
                .order_by(_HANDOFF.c.created_at, _HANDOFF.c.id)
            )
            return list(rows)

    async def fail_running(self, failure: JobFailure) -> int:
        """Fails every running handoff (a crash left it) and returns how many there were."""
        async with self._engine.begin() as conn:
            rows = await conn.scalars(
                update(_HANDOFF)
                .where(_HANDOFF.c.status == JobStatus.RUNNING.value)
                .values(
                    status=JobStatus.FAILED.value,
                    failure=failure.value,
                    updated_at=self._clock.now(),
                )
                .returning(_HANDOFF.c.id)
            )
            return len(rows.all())

    async def count_since(self, requested_by: UUID, since: datetime) -> int:
        """How many handoffs this person asked for at or after `since`."""
        async with self._engine.begin() as conn:
            return (
                await conn.execute(
                    select(func.count()).where(
                        _HANDOFF.c.requested_by == requested_by, _HANDOFF.c.created_at >= since
                    )
                )
            ).scalar_one()
