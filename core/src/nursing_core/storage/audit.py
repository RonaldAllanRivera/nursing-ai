"""Writing the audit log: one chain for the whole database, and the same chain in memory.

A change and its event are saved together: the repository that makes the change calls
`append_event` as the **last** statement of its own transaction. The append takes one lock for the
whole log and keeps it until that transaction ends, so nothing may wait on a row after it.
"""

from datetime import datetime, timedelta
from typing import Final

from pydantic import ValidationError
from sqlalchemy import exists, func, insert, select
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from nursing_core.domain.audit import (
    VIEW_KINDS,
    AuditEvent,
    NewAuditEvent,
    UnreadableRow,
    link,
)
from nursing_core.ports import Clock
from nursing_core.storage import tables
from nursing_core.storage.rows import AnyRow

_EVENT = tables.audit_event

# A page that polls is one view: the same person, kind and subject add a row this often at most.
VIEW_WINDOW: Final = timedelta(minutes=15)

# One advisory lock for the chain. Outside the 32-bit range that the authors' locks use
# (`hashtext`), and not the spend holds' number.
_CHAIN_LOCK = 7_305_119_001


def read_row(row: AnyRow) -> AuditEvent | UnreadableRow:
    """A stored row as an event or, when it is no longer a valid one, as the break it is."""
    try:
        return event_from_row(row)
    except ValidationError:
        return UnreadableRow(seq=row.seq)


def event_from_row(row: AnyRow) -> AuditEvent:
    return AuditEvent(
        seq=row.seq,
        at=row.at,
        kind=row.kind,
        source=row.source,
        actor_id=row.actor_id,
        encounter_id=row.encounter_id,
        subject_id=row.subject_id,
        details=row.details,
        prev_hash=row.prev_hash,
        hash=row.hash,
    )


async def _lock_chain(conn: AsyncConnection) -> None:
    """One append at a time until the transaction ends; asking again in it does no harm."""
    await conn.execute(select(func.pg_advisory_xact_lock(_CHAIN_LOCK)))


async def append_event(conn: AsyncConnection, event: NewAuditEvent, at: datetime) -> AuditEvent:
    """Adds the event after the log's last row. Call it last in the transaction.

    The last row is read after the lock is held, in a statement of its own, so it is the newest
    committed one (the engine's transactions are READ COMMITTED). A writer that read the clock
    before another one but took the lock after it gets that row's time: times never run backwards.
    """
    await _lock_chain(conn)
    columns = (_EVENT.c.seq, _EVENT.c.hash, _EVENT.c.at)
    last = (await conn.execute(select(*columns).order_by(_EVENT.c.seq.desc()).limit(1))).first()
    if last is None:
        row = link(event, at)
    else:
        row = link(event, max(at, last.at), last_seq=last.seq, last_hash=last.hash)
    await conn.execute(
        insert(_EVENT).values(
            seq=row.seq,
            at=row.at,
            kind=row.kind.value,
            source=row.source.value,
            actor_id=row.actor_id,
            encounter_id=row.encounter_id,
            subject_id=row.subject_id,
            details=row.details,
            prev_hash=row.prev_hash,
            hash=row.hash,
        )
    )
    return row


def _check_view(event: NewAuditEvent) -> None:
    if event.kind not in VIEW_KINDS:
        raise ValueError("not a view: every other event is recorded each time")


async def _seen(conn: AsyncConnection, event: NewAuditEvent, now: datetime) -> bool:
    """Whether the log already holds this view from the last 15 minutes."""
    subject = _EVENT.c.subject_id
    same = exists().where(
        _EVENT.c.actor_id == event.actor_id,
        _EVENT.c.kind == event.kind.value,
        subject.is_(None) if event.subject_id is None else subject == event.subject_id,
        _EVENT.c.at > now - VIEW_WINDOW,
    )
    return bool(await conn.scalar(select(same)))


class PgAuditLog:
    """Core's `AuditLog` on Postgres. Each call is its own transaction; a change that must be saved
    together with its event uses `append_event` instead."""

    def __init__(self, engine: AsyncEngine, clock: Clock) -> None:
        self._engine = engine
        self._clock = clock

    async def record(self, event: NewAuditEvent) -> AuditEvent:
        async with self._engine.begin() as conn:
            return await append_event(conn, event, self._clock.now())

    async def record_view(self, event: NewAuditEvent) -> AuditEvent | None:
        """Adds a view unless the same one is in the log from the last 15 minutes (then None)."""
        _check_view(event)
        now = self._clock.now()
        async with self._engine.begin() as conn:
            # Most polls end here, without the chain's lock. Two first views at once both pass,
            # so the one that gets the lock second looks again.
            if await _seen(conn, event, now):
                return None
            await _lock_chain(conn)
            if await _seen(conn, event, now):
                return None
            return await append_event(conn, event, now)


class MemoryAuditLog:
    """The same log without a database, for tests and evals."""

    def __init__(self, clock: Clock) -> None:
        self._clock = clock
        self.events: list[AuditEvent] = []

    async def record(self, event: NewAuditEvent) -> AuditEvent:
        now = self._clock.now()
        last = self.events[-1] if self.events else None
        if last is None:
            row = link(event, now)
        else:
            row = link(event, max(now, last.at), last_seq=last.seq, last_hash=last.hash)
        self.events.append(row)
        return row

    async def record_view(self, event: NewAuditEvent) -> AuditEvent | None:
        _check_view(event)
        since = self._clock.now() - VIEW_WINDOW
        for seen in self.events:
            if seen.at > since and (seen.actor_id, seen.kind, seen.subject_id) == (
                event.actor_id,
                event.kind,
                event.subject_id,
            ):
                return None
        return await self.record(event)
