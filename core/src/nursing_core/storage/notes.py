"""The note repository: rough notes, draft jobs, notes and the signed record.

Every method is one transaction. Domain errors carry fixed messages: a database error's text
echoes row values (note text, keys), so none is ever passed on.
"""

from datetime import datetime, timedelta
from typing import NoReturn
from uuid import UUID, uuid4

from sqlalchemy import ColumnElement, FromClause, and_, func, insert, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from nursing_core.domain.audit import AuditKind, AuditSource, NewAuditEvent
from nursing_core.domain.errors import (
    AlreadyDrafted,
    Forbidden,
    IdempotencyConflict,
    NoteLocked,
    NotFound,
    NotRetryable,
    StaleVersion,
)
from nursing_core.domain.hashing import SignedNote
from nursing_core.domain.jobs import DraftJob, JobFailure, JobStatus, ShiftEntry, is_retryable
from nursing_core.domain.notes import (
    Discard,
    FdarDraft,
    GenerationInfo,
    Note,
    NoteStatus,
    RoughNote,
    Signature,
)
from nursing_core.domain.shifts import ShiftRef
from nursing_core.ports import Clock
from nursing_core.storage import tables
from nursing_core.storage.audit import append_event
from nursing_core.storage.daily_cap import check_cap, lock_author
from nursing_core.storage.rows import AnyRow, shift_columns, shift_from_row

_ROUGH = tables.rough_note
_JOB = tables.draft_job
_NOTE = tables.note

# A claim is a lease: the worker's 120 s timeout plus 30 s. A job `running` for longer is taken
# to have died (SQS delivers at least once) and can be claimed again, up to MAX_JOB_ATTEMPTS.
JOB_LEASE = timedelta(seconds=150)
MAX_JOB_ATTEMPTS = 3
# A job's message is sent again at most this often (see `resend_due`).
RESEND_AFTER = timedelta(seconds=60)


async def _newest_job(conn: AsyncConnection, rough_note_id: UUID) -> AnyRow:
    query = (
        select(_JOB)
        .where(_JOB.c.rough_note_id == rough_note_id)
        .order_by(_JOB.c.created_at.desc(), _JOB.c.id.desc())
        .limit(1)
    )
    return (await conn.execute(query)).one()


async def _new_job(conn: AsyncConnection, rough_note_id: UUID, now: datetime) -> DraftJob:
    row = (
        await conn.execute(
            insert(_JOB)
            .values(
                id=uuid4(),
                rough_note_id=rough_note_id,
                status=JobStatus.QUEUED.value,
                created_at=now,
                updated_at=now,
            )
            .returning(*_JOB.c)
        )
    ).one()
    return _job(row)


def _last_sent(jobs: FromClause) -> ColumnElement[datetime]:
    """When a job's message last went out: its last re-send, else its creation."""
    return func.coalesce(jobs.c.sent_at, jobs.c.created_at)


def _due(jobs: FromClause, now: datetime) -> ColumnElement[bool]:
    """A job whose message should go again: `queued`, or `running` with its lease over, and last
    sent longer than `RESEND_AFTER` ago."""
    return and_(
        _last_sent(jobs) < now - RESEND_AFTER,
        or_(
            jobs.c.status == JobStatus.QUEUED.value,
            and_(
                jobs.c.status == JobStatus.RUNNING.value,
                or_(jobs.c.claimed_at.is_(None), jobs.c.claimed_at < now - JOB_LEASE),
            ),
        ),
    )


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


def _job(row: AnyRow) -> DraftJob:
    return DraftJob(
        id=row.id,
        rough_note_id=row.rough_note_id,
        status=JobStatus(row.status),
        failure=JobFailure(row.failure) if row.failure else None,
        note_id=row.note_id,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _note(row: AnyRow) -> Note:
    return Note(
        id=row.id,
        rough_note_id=row.rough_note_id,
        encounter_id=row.encounter_id,
        status=NoteStatus(row.status),
        version=row.version,
        draft=FdarDraft.model_validate(row.draft),
        checklist=row.checklist,
        generation=GenerationInfo.model_validate(row.generation),
        signature=(
            Signature(
                signed_by=row.signed_by, signed_at=row.signed_at, content_hash=row.content_hash
            )
            if row.status == NoteStatus.SIGNED
            else None
        ),
        discard=(
            Discard(discarded_by=row.discarded_by, discarded_at=row.discarded_at)
            if row.status == NoteStatus.DISCARDED
            else None
        ),
    )


def _lines_changed(before: FdarDraft, after: FdarDraft) -> int:
    """How many line ids differ between two drafts; a line on one side only counts once."""
    old = {line.id: line for line in before.lines()}
    new = {line.id: line for line in after.lines()}
    return sum(1 for id_ in old.keys() | new.keys() if old.get(id_) != new.get(id_))


async def _refuse_change(conn: AsyncConnection, note_id: UUID, expected_version: int) -> NoReturn:
    """Explains why a conditional update touched no row: the lock is checked before the version."""
    row = (
        await conn.execute(select(_NOTE.c.status, _NOTE.c.version).where(_NOTE.c.id == note_id))
    ).one_or_none()
    if row is None:
        raise NotFound("no such note")
    if row.status != NoteStatus.DRAFT:
        raise NoteLocked("the note is signed or discarded")
    raise StaleVersion("the note was changed by someone else")


class PgNoteRepository:
    def __init__(self, engine: AsyncEngine, clock: Clock) -> None:
        self._engine = engine
        self._clock = clock

    async def add_rough_note(
        self,
        note: RoughNote,
        idempotency_key: str,
        body_hash: str,
        daily_cap: int | None = None,
    ) -> tuple[RoughNote, DraftJob]:
        """Saves the rough note and queues its first job; a repeat of the key returns the newest.

        With a `daily_cap`, the author's count and the insert share one lock, so two requests at
        once can't both pass the cap. A replayed key is answered first, at the cap or not.
        """
        now = self._clock.now()
        async with self._engine.begin() as conn:
            if daily_cap is not None:
                await lock_author(conn, note.author_id)
            inserted = await conn.execute(
                pg_insert(_ROUGH)
                .values(
                    id=note.id,
                    encounter_id=note.encounter_id,
                    author_id=note.author_id,
                    text=note.text,
                    written_at=note.written_at,
                    note_format=note.note_format.value,
                    idempotency_key=idempotency_key,
                    body_hash=body_hash,
                    **shift_columns(note.shift),
                )
                .on_conflict_do_nothing(index_elements=["author_id", "idempotency_key"])
                .returning(*_ROUGH.c)
            )
            stored = inserted.one_or_none()
            if stored is not None:
                await check_cap(conn, note.author_id, daily_cap, now)
                job = await _new_job(conn, note.id, now)
                await append_event(
                    conn,
                    NewAuditEvent(
                        kind=AuditKind.ROUGH_NOTE_ADDED,
                        source=AuditSource.API,
                        actor_id=note.author_id,
                        encounter_id=note.encounter_id,
                        subject_id=note.id,
                        details={"job_id": str(job.id)},
                    ),
                    now,
                )
                return _rough_note(stored), job
            # The key was used before (maybe a moment ago, by a request still committing).
            existing = (
                await conn.execute(
                    select(_ROUGH).where(
                        _ROUGH.c.author_id == note.author_id,
                        _ROUGH.c.idempotency_key == idempotency_key,
                    )
                )
            ).one()
            if existing.body_hash != body_hash:
                raise IdempotencyConflict("the idempotency key was used for another request")
            return _rough_note(existing), _job(await _newest_job(conn, existing.id))

    async def redraft(
        self, rough_note_id: UUID, author_id: UUID, now: datetime, daily_cap: int | None = None
    ) -> tuple[DraftJob, bool]:
        """ "Try drafting again": the open job as it is, or a new job after a retryable failure.

        Returns the job and whether it is new. Raises NotFound, Forbidden (not the author),
        AlreadyDrafted, NotRetryable, or DailyCapReached when a new job would pass the cap. The
        author's lock comes first, then the rough note's row, so two taps at once make one job.
        """
        async with self._engine.begin() as conn:
            if daily_cap is not None:
                await lock_author(conn, author_id)
            rough = (
                await conn.execute(
                    select(_ROUGH).where(_ROUGH.c.id == rough_note_id).with_for_update()
                )
            ).one_or_none()
            if rough is None:
                raise NotFound("no such rough note")
            if rough.author_id != author_id:
                raise Forbidden("only the author can draft again")
            newest = await _newest_job(conn, rough_note_id)
            if newest.status in (JobStatus.QUEUED.value, JobStatus.RUNNING.value):
                return _job(newest), False
            if newest.status == JobStatus.SUCCEEDED.value:
                raise AlreadyDrafted("the rough note already has a draft")
            if not is_retryable(JobFailure(newest.failure)):
                raise NotRetryable("drafting again would fail the same way")
            await check_cap(conn, author_id, daily_cap, now)
            return await _new_job(conn, rough_note_id, now), True

    async def get_rough_note(self, rough_note_id: UUID) -> RoughNote:
        async with self._engine.begin() as conn:
            row = (
                await conn.execute(select(_ROUGH).where(_ROUGH.c.id == rough_note_id))
            ).one_or_none()
        if row is None:
            raise NotFound("no such rough note")
        return _rough_note(row)

    async def written_by_persona(self, rough_note_id: UUID) -> bool:
        """Whether the rough note's author is a demo persona. Raises NotFound without the note."""
        async with self._engine.begin() as conn:
            persona = (
                await conn.execute(
                    select(tables.app_user.c.persona)
                    .join(_ROUGH, _ROUGH.c.author_id == tables.app_user.c.id)
                    .where(_ROUGH.c.id == rough_note_id)
                )
            ).scalar_one_or_none()
        if persona is None:
            raise NotFound("no such rough note")
        return persona

    async def jobs_since(self, author_id: UUID, since: datetime) -> int:
        """How many draft jobs were created at or after `since` for this author's rough notes."""
        async with self._engine.begin() as conn:
            return (
                await conn.execute(
                    select(func.count())
                    .select_from(_JOB.join(_ROUGH, _JOB.c.rough_note_id == _ROUGH.c.id))
                    .where(_ROUGH.c.author_id == author_id, _JOB.c.created_at >= since)
                )
            ).scalar_one()

    async def get_job(self, job_id: UUID) -> DraftJob:
        async with self._engine.begin() as conn:
            row = (await conn.execute(select(_JOB).where(_JOB.c.id == job_id))).one_or_none()
        if row is None:
            raise NotFound("no such job")
        return _job(row)

    async def resend_due(self, job_ids: list[UUID], *, limit: int) -> list[UUID]:
        """The jobs, among `job_ids`, whose message should be sent again, marked as sent now: at
        most `limit` of them, those whose last send is oldest first.

        A job is due when it is `queued`, or `running` with its lease over, and its last send
        (`sent_at`, else its creation) is older than `RESEND_AFTER`. One conditional UPDATE both
        picks and marks, so two polls at once get a job between them only once (the UPDATE checks
        the row again once the other poll's mark is committed); the caller then enqueues the ids
        it got. A duplicate message is harmless (the claim lets one run win). A due job left out
        by the limit stays due for the next poll.
        """
        if not job_ids:
            return []
        now = self._clock.now()
        # The jobs are picked from a second copy of the table, so the subquery stands alone
        # instead of being tied to the row the UPDATE is looking at.
        picked = _JOB.alias("picked")
        longest_waiting = (
            select(picked.c.id)
            .where(picked.c.id.in_(job_ids), _due(picked, now))
            .order_by(_last_sent(picked), picked.c.id)
            .limit(limit)
        )
        async with self._engine.begin() as conn:
            result = await conn.execute(
                update(_JOB)
                .where(_JOB.c.id.in_(longest_waiting), _due(_JOB, now))
                .values(sent_at=now)
                .returning(_JOB.c.id)
            )
            return [row.id for row in result]

    async def claim_job(self, job_id: UUID) -> RoughNote | None:
        """Claims a queued job, or a running one whose lease ran out, and adds an attempt.

        The claim that would be the fourth fails the job (`provider_error`) and returns None.
        """
        now = self._clock.now()
        async with self._engine.begin() as conn:
            claimed = (
                await conn.execute(
                    update(_JOB)
                    .where(
                        _JOB.c.id == job_id,
                        or_(
                            _JOB.c.status == JobStatus.QUEUED.value,
                            and_(
                                _JOB.c.status == JobStatus.RUNNING.value,
                                or_(
                                    _JOB.c.claimed_at.is_(None),
                                    _JOB.c.claimed_at < now - JOB_LEASE,
                                ),
                            ),
                        ),
                    )
                    .values(
                        status=JobStatus.RUNNING.value,
                        claimed_at=now,
                        attempts=_JOB.c.attempts + 1,
                        updated_at=now,
                    )
                    .returning(_JOB.c.rough_note_id, _JOB.c.attempts)
                )
            ).one_or_none()
            if claimed is None:
                return None
            if claimed.attempts > MAX_JOB_ATTEMPTS:
                await conn.execute(
                    update(_JOB)
                    .where(_JOB.c.id == job_id)
                    .values(
                        status=JobStatus.FAILED.value,
                        failure=JobFailure.PROVIDER_ERROR.value,
                        updated_at=now,
                    )
                )
                return None
            row = (
                await conn.execute(select(_ROUGH).where(_ROUGH.c.id == claimed.rough_note_id))
            ).one()
            return _rough_note(row)

    async def complete_job(self, job_id: UUID, note: Note) -> None:
        """Stores the note and marks the running job succeeded. Raises NotFound otherwise."""
        now = self._clock.now()
        async with self._engine.begin() as conn:
            job = (
                await conn.execute(select(_JOB).where(_JOB.c.id == job_id).with_for_update())
            ).one_or_none()
            if job is None or job.status != JobStatus.RUNNING.value:
                raise NotFound("no running job")
            if job.rough_note_id != note.rough_note_id:
                raise ValueError("the note is not this job's own")
            await conn.execute(
                insert(_NOTE).values(
                    id=note.id,
                    rough_note_id=note.rough_note_id,
                    encounter_id=note.encounter_id,
                    status=note.status.value,
                    version=note.version,
                    draft=note.draft.model_dump(mode="json"),
                    checklist=[item.model_dump(mode="json") for item in note.checklist],
                    generation=note.generation.model_dump(mode="json"),
                    created_at=now,
                    updated_at=now,
                )
            )
            await conn.execute(
                update(_JOB)
                .where(_JOB.c.id == job_id)
                .values(status=JobStatus.SUCCEEDED.value, note_id=note.id, updated_at=now)
            )
            await append_event(
                conn,
                NewAuditEvent(
                    kind=AuditKind.NOTE_DRAFTED,
                    source=AuditSource.SYSTEM,
                    actor_id=None,
                    encounter_id=note.encounter_id,
                    subject_id=note.id,
                    details={
                        "job_id": str(job_id),
                        "version": note.version,
                        "model": note.generation.model,
                        "prompt_version": note.generation.prompt_version,
                    },
                ),
                now,
            )

    async def fail_job(self, job_id: UUID, failure: JobFailure) -> None:
        """Marks a queued or running job failed. Raises NotFound if there is no such open job."""
        async with self._engine.begin() as conn:
            failed = await conn.scalar(
                update(_JOB)
                .where(
                    _JOB.c.id == job_id,
                    _JOB.c.status.in_([JobStatus.QUEUED.value, JobStatus.RUNNING.value]),
                )
                .values(
                    status=JobStatus.FAILED.value,
                    failure=failure.value,
                    updated_at=self._clock.now(),
                )
                .returning(_JOB.c.id)
            )
        if failed is None:
            raise NotFound("no open job")

    async def queued_job_ids(self) -> list[UUID]:
        """Every queued job, oldest first: the worker re-enqueues them at startup."""
        async with self._engine.begin() as conn:
            rows = await conn.scalars(
                select(_JOB.c.id)
                .where(_JOB.c.status == JobStatus.QUEUED.value)
                .order_by(_JOB.c.created_at, _JOB.c.id)
            )
            return list(rows)

    async def fail_running_jobs(self, failure: JobFailure) -> int:
        """Fails every running job (a crash left it) and returns how many there were."""
        async with self._engine.begin() as conn:
            rows = await conn.scalars(
                update(_JOB)
                .where(_JOB.c.status == JobStatus.RUNNING.value)
                .values(
                    status=JobStatus.FAILED.value,
                    failure=failure.value,
                    updated_at=self._clock.now(),
                )
                .returning(_JOB.c.id)
            )
            return len(rows.all())

    async def shift_rough_notes(
        self, encounter_id: UUID, shift: ShiftRef, *, persona: bool | None = None
    ) -> list[RoughNote]:
        """The shift's rough notes, oldest first; with `persona`, only one side's (a demo
        persona's, or invited people's), as a draft's checklist must read them."""
        async with self._engine.begin() as conn:
            rows = await self._shift_rows(conn, encounter_id, shift, persona)
            return [_rough_note(row) for row in rows]

    async def shift_entries(
        self, encounter_id: UUID, shift: ShiftRef, *, persona: bool | None = None
    ) -> list[ShiftEntry]:
        async with self._engine.begin() as conn:
            rough_rows = await self._shift_rows(conn, encounter_id, shift, persona)
            ids = [row.id for row in rough_rows]
            # Oldest first, so the newest job of each rough note is the one that stays.
            jobs = {
                row.rough_note_id: _job(row)
                for row in await conn.execute(
                    select(_JOB)
                    .where(_JOB.c.rough_note_id.in_(ids))
                    .order_by(_JOB.c.created_at, _JOB.c.id)
                )
            }
            statuses = {
                row.rough_note_id: NoteStatus(row.status)
                for row in await conn.execute(
                    select(_NOTE.c.rough_note_id, _NOTE.c.status).where(
                        _NOTE.c.rough_note_id.in_(ids)
                    )
                )
            }
        return [
            ShiftEntry(
                rough_note=_rough_note(row), job=jobs[row.id], note_status=statuses.get(row.id)
            )
            for row in rough_rows
        ]

    @staticmethod
    async def _shift_rows(
        conn: AsyncConnection, encounter_id: UUID, shift: ShiftRef, persona: bool | None = None
    ) -> list[AnyRow]:
        query = select(_ROUGH).where(
            _ROUGH.c.encounter_id == encounter_id,
            _ROUGH.c.shift_code == shift.code,
            _ROUGH.c.shift_starts_at == shift.starts_at,
        )
        if persona is not None:  # only the notes written by a persona (or by no persona)
            query = query.join(tables.app_user, tables.app_user.c.id == _ROUGH.c.author_id).where(
                tables.app_user.c.persona.is_(persona)
            )
        result = await conn.execute(query.order_by(_ROUGH.c.written_at, _ROUGH.c.id))
        return list(result.all())

    async def get_note(self, note_id: UUID) -> Note:
        async with self._engine.begin() as conn:
            row = (await conn.execute(select(_NOTE).where(_NOTE.c.id == note_id))).one_or_none()
        if row is None:
            raise NotFound("no such note")
        return _note(row)

    async def _change_draft(
        self,
        conn: AsyncConnection,
        note_id: UUID,
        expected_version: int,
        now: datetime,
        **values: object,
    ) -> AnyRow:
        """The one conditional update behind save, sign and discard: a draft at this version."""
        row = (
            await conn.execute(
                update(_NOTE)
                .where(
                    _NOTE.c.id == note_id,
                    _NOTE.c.version == expected_version,
                    _NOTE.c.status == NoteStatus.DRAFT.value,
                )
                .values(version=expected_version + 1, updated_at=now, **values)
                .returning(*_NOTE.c)
            )
        ).one_or_none()
        if row is None:
            await _refuse_change(conn, note_id, expected_version)
        return row

    async def save_draft(self, note: Note, expected_version: int, *, edited_by: UUID) -> Note:
        now = self._clock.now()
        async with self._engine.begin() as conn:
            stored = (
                await conn.execute(
                    select(_NOTE.c.draft).where(_NOTE.c.id == note.id).with_for_update()
                )
            ).scalar_one_or_none()
            if stored is None:
                await _refuse_change(conn, note.id, expected_version)  # raises NotFound
            row = await self._change_draft(
                conn,
                note.id,
                expected_version,
                now,
                draft=note.draft.model_dump(mode="json"),
                checklist=[item.model_dump(mode="json") for item in note.checklist],
            )
            await append_event(
                conn,
                NewAuditEvent(
                    kind=AuditKind.NOTE_EDITED,
                    source=AuditSource.API,
                    actor_id=edited_by,
                    encounter_id=row.encounter_id,
                    subject_id=note.id,
                    details={
                        "version": row.version,
                        "lines_changed": _lines_changed(
                            FdarDraft.model_validate(stored), note.draft
                        ),
                    },
                ),
                now,
            )
            return _note(row)

    async def sign(self, note_id: UUID, expected_version: int, record: SignedNote) -> Note:
        """Locks the note as signed and writes its record in one step, the only way to make one."""
        if record.note_id != note_id:
            raise ValueError("the record is for another note")
        signature = record.signature
        now = self._clock.now()
        async with self._engine.begin() as conn:
            row = await self._change_draft(
                conn,
                note_id,
                expected_version,
                now,
                status=NoteStatus.SIGNED.value,
                signed_by=signature.signed_by,
                signed_at=signature.signed_at,
                content_hash=signature.content_hash,
            )
            await conn.execute(
                insert(tables.note_version).values(
                    id=uuid4(),
                    note_id=note_id,
                    version=row.version,
                    content=record.content.model_dump(mode="json"),
                    content_hash=signature.content_hash,
                    signed_by=signature.signed_by,
                    signed_at=signature.signed_at,
                )
            )
            await append_event(
                conn,
                NewAuditEvent(
                    kind=AuditKind.NOTE_SIGNED,
                    source=AuditSource.API,
                    actor_id=signature.signed_by,
                    encounter_id=row.encounter_id,
                    subject_id=note_id,
                    details={"version": row.version, "content_hash": signature.content_hash},
                ),
                now,
            )
            return _note(row)

    async def discard(self, note_id: UUID, expected_version: int, discard: Discard) -> Note:
        now = self._clock.now()
        async with self._engine.begin() as conn:
            row = await self._change_draft(
                conn,
                note_id,
                expected_version,
                now,
                status=NoteStatus.DISCARDED.value,
                discarded_by=discard.discarded_by,
                discarded_at=discard.discarded_at,
            )
            await append_event(
                conn,
                NewAuditEvent(
                    kind=AuditKind.NOTE_DISCARDED,
                    source=AuditSource.API,
                    actor_id=discard.discarded_by,
                    encounter_id=row.encounter_id,
                    subject_id=note_id,
                    details={"version": row.version},
                ),
                now,
            )
            return _note(row)
