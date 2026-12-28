"""Writing the audit log: one chain for the whole database, and the same chain in memory.

A change and its event are saved together: the repository that makes the change calls
`append_event` as the **last** statement of its own transaction. The append takes one lock for the
whole log and keeps it until that transaction ends, so nothing may wait on a row after it.
"""

import argparse
import asyncio
import os
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final

from pydantic import ValidationError
from sqlalchemy import exists, func, insert, select
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from nursing_core.db import create_engine
from nursing_core.domain.audit import (
    GENESIS,
    VIEW_KINDS,
    AuditEvent,
    NewAuditEvent,
    UnreadableRow,
    first_break,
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


@dataclass(frozen=True)
class ChainReport:
    rows: int  # rows read
    last_seq: int  # the last row read; 0 for an empty log
    last_hash: str  # the last row read's hash; GENESIS for an empty log
    broken_at: int | None  # the first row that doesn't follow, or None


async def check_chain(
    engine: AsyncEngine, *, expect: tuple[int, str] | None = None, batch: int = 1000
) -> ChainReport:
    """Reads the whole log in number order and names the first row that doesn't follow.

    Rows cut from the end leave no break, so `expect=(seq, hash)` is a row noted elsewhere: the log
    must reach that row and its hash must match. A log that ends before it breaks at its first
    missing row; a different hash breaks at that row. A real break earlier wins. `batch` is the
    page size and must be at least 1; one connection serves every page.
    """
    if batch < 1:
        raise ValueError("batch must be at least 1")
    if expect is not None and expect[0] < 0:
        raise ValueError("a row number is never below 0")
    rows, last, broken_at = 0, None, None
    expected_seen: str | None = None
    async with engine.connect() as conn:
        while broken_at is None:
            after = 0 if last is None else last.seq
            stored = (
                await conn.execute(
                    select(_EVENT).where(_EVENT.c.seq > after).order_by(_EVENT.c.seq).limit(batch)
                )
            ).all()
            if not stored:
                break
            events = [read_row(row) for row in stored]
            rows += len(events)
            broken_at = first_break(events, last)
            for event in events:
                if isinstance(event, UnreadableRow) or (
                    broken_at is not None and event.seq >= broken_at
                ):
                    break
                last = event
                if expect is not None and event.seq == expect[0]:
                    expected_seen = event.hash
    last_seq = 0 if last is None else last.seq
    last_hash = GENESIS if last is None else last.hash
    if expect is not None:
        if broken_at is None and expect[0] == 0:
            broken_at = None if expect[1] == GENESIS else 1
        elif broken_at is None and last_seq < expect[0]:
            broken_at = last_seq + 1
        elif (
            expect[0] > 0
            and (broken_at is None or expect[0] < broken_at)
            and expected_seen != expect[1]
        ):
            broken_at = expect[0]
    return ChainReport(rows, last_seq, last_hash, broken_at)


def parse_expect(value: str) -> tuple[int, str]:
    """`SEQ:HASH`: a row number (0 only for the empty log) and the 64 lowercase hex of its hash."""
    match = re.fullmatch(r"(\d+):([0-9a-f]{64})", value)
    if match is None or (int(match[1]) == 0 and match[2] != GENESIS):
        raise ValueError("expected SEQ:HASH, the row number and its 64-digit hash")
    return int(match[1]), match[2]


def _expect_argument(value: str) -> tuple[int, str]:
    try:
        return parse_expect(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError(str(error)) from None


def main(argv: Sequence[str] | None = None) -> int:
    """`python -m nursing_core.storage.audit verify [--expect SEQ:HASH]` on `DATABASE_URL`."""
    parser = argparse.ArgumentParser(prog="nursing_core.storage.audit")
    commands = parser.add_subparsers(dest="command", required=True)
    verify = commands.add_parser("verify", help="find the first changed row in the audit log")
    verify.add_argument(
        "--expect", type=_expect_argument, metavar="SEQ:HASH", help="a row noted elsewhere"
    )
    args = parser.parse_args(argv)
    url = os.environ.get("DATABASE_URL")
    if not url:
        sys.exit("DATABASE_URL is not set")

    async def run() -> ChainReport:
        engine = create_engine(url)
        try:
            return await check_chain(engine, expect=args.expect)
        finally:
            await engine.dispose()

    report = asyncio.run(run())
    if report.broken_at is not None:
        print(f"broken at row {report.broken_at}")
        return 1
    print(f"ok: {report.rows} rows, last {report.last_seq}:{report.last_hash}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
