"""One person's daily cap counts every kind of draft that can cost money: notes and handoffs."""

from datetime import datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from nursing_core.clock import FixedClock
from nursing_core.domain.errors import DailyCapReached
from nursing_core.domain.jobs import JobFailure, JobStatus
from nursing_core.storage import tables
from nursing_core.storage.daily_cap import check_cap
from nursing_core.storage.notes import PgNoteRepository
from nursing_core.storage.rows import shift_columns
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncEngine

from .world import NOW, World, build_world, rough_note

CLOCK = FixedClock(NOW)
HASH_A = "a" * 64


async def _handoff(engine: AsyncEngine, world: World, by: UUID, at: datetime, **more: Any) -> None:
    values = {
        "id": uuid4(),
        "encounter_id": world.encounter_id,
        "requested_by": by,
        "idempotency_key": str(uuid4()),
        "mode": "packed",
        "status": JobStatus.QUEUED,
        "created_at": at,
        "updated_at": at,
        **shift_columns(rough_note(world).shift),
        **more,
    }
    async with engine.begin() as conn:
        await conn.execute(insert(tables.handoff).values(values))


@pytest.mark.asyncio
async def test_handoffs_and_notes_count_toward_the_same_daily_cap(engine: AsyncEngine) -> None:
    world = await build_world(engine)
    repo = PgNoteRepository(engine, CLOCK)
    await repo.add_rough_note(rough_note(world), "k1", HASH_A)
    failed = {"status": JobStatus.FAILED, "failure": JobFailure.PROVIDER_ERROR}
    await _handoff(engine, world, world.nurse_id, NOW - timedelta(hours=1), **failed)

    async with engine.begin() as conn:
        await check_cap(conn, world.nurse_id, 3, NOW)  # one note and one handoff: a third fits
        with pytest.raises(DailyCapReached):
            await check_cap(conn, world.nurse_id, 2, NOW)
    with pytest.raises(DailyCapReached):
        await repo.add_rough_note(rough_note(world), "k2", HASH_A, daily_cap=2)


@pytest.mark.asyncio
async def test_yesterdays_handoffs_and_other_peoples_do_not_count(engine: AsyncEngine) -> None:
    world = await build_world(engine)
    await _handoff(engine, world, world.nurse_id, NOW - timedelta(hours=24, seconds=1))
    await _handoff(engine, world, world.admin_id, NOW)

    async with engine.begin() as conn:
        await check_cap(conn, world.nurse_id, 1, NOW)
        await check_cap(conn, world.nurse_id, None, NOW)
