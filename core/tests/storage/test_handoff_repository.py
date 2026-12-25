"""The handoff repository against a real migrated database: add, claim, complete, fail, resend."""

from datetime import datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from nursing_core.domain.errors import DailyCapReached, IdempotencyConflict, NotFound
from nursing_core.domain.handoff import Handoff, HandoffDraft, HandoffMode
from nursing_core.domain.jobs import JobFailure, JobStatus
from nursing_core.ports import HandoffRepository
from nursing_core.storage import tables
from nursing_core.storage.handoffs import PgHandoffRepository
from nursing_core.storage.notes import JOB_LEASE, MAX_JOB_ATTEMPTS, RESEND_AFTER
from nursing_core.storage.repositories import PgNoteRepository
from sqlalchemy import func, insert, select
from sqlalchemy.ext.asyncio import AsyncEngine

from .world import NOW, World, build_world, generation, rough_note

NOTE = "mas hinihingal, RR 26"
HASH_A = "a" * 64
DRAFT = HandoffDraft.model_validate(
    {
        "lines": [
            {
                "id": "S1",
                "section": "S",
                "text": "More breathless.",
                "status": "source_found",
                "source_quotes": [{"text": "mas hinihingal", "span": {"start": 0, "end": 14}}],
                "number_mismatches": [],
                "ambiguous_terms": [],
            }
        ],
        "empty_sections": ["B", "A", "R"],
        "source_text": NOTE,
        "sources": [{"id": "n1", "kind": "note", "title": "1800", "start": 0, "end": len(NOTE)}],
    }
)


class _MovingClock:
    def __init__(self, at: datetime) -> None:
        self.at = at

    def now(self) -> datetime:
        return self.at


def _handoff(world: World, **changes: Any) -> Handoff:
    return Handoff(
        id=uuid4(),
        encounter_id=world.encounter_id,
        requested_by=world.nurse_id,
        shift=rough_note(world).shift,
        mode=HandoffMode.PACKED,
        status=JobStatus.QUEUED,
        failure=None,
        draft=None,
        generation=None,
        created_at=NOW,
    ).model_copy(update=changes)


async def _setup(engine: AsyncEngine) -> tuple[World, PgHandoffRepository, _MovingClock]:
    world = await build_world(engine)
    clock = _MovingClock(NOW)
    return world, PgHandoffRepository(engine, clock), clock


async def _row(engine: AsyncEngine, handoff_id: UUID) -> Any:
    async with engine.connect() as conn:
        return (
            await conn.execute(select(tables.handoff).where(tables.handoff.c.id == handoff_id))
        ).one()


async def _audit_rows(engine: AsyncEngine) -> list[Any]:
    async with engine.connect() as conn:
        result = await conn.execute(
            select(tables.audit_event)
            .where(tables.audit_event.c.kind == "handoff_drafted")
            .order_by(tables.audit_event.c.seq)
        )
        return list(result)


async def _invited_person(engine: AsyncEngine, world: World) -> UUID:
    """A nurse who signs in with Google (not a demo persona)."""
    person = uuid4()
    async with engine.begin() as conn:
        await conn.execute(
            insert(tables.app_user).values(
                id=person,
                display_name="Invited Nurse",
                initials="IN",
                role="staff_nurse",
                persona=False,
                email="invited.nurse@example.test",
                facility_id=world.facility_id,
            )
        )
    return person


def test_the_class_satisfies_the_port() -> None:
    def accepts(repo: HandoffRepository) -> HandoffRepository:
        return repo

    assert accepts(PgHandoffRepository.__new__(PgHandoffRepository))


@pytest.mark.asyncio
async def test_add_stores_a_queued_handoff_and_get_reads_it_back(engine: AsyncEngine) -> None:
    world, repo, _ = await _setup(engine)
    made = _handoff(world)

    assert await repo.add(made, "k1") == made
    assert await repo.get(made.id) == made
    row = await _row(engine, made.id)
    assert (row.status, row.attempts, row.updated_at) == ("queued", 0, NOW)
    assert [row.failure, row.draft, row.generation] == [None, None, None]
    assert [row.claimed_at, row.sent_at] == [None, None]


@pytest.mark.asyncio
async def test_get_of_a_missing_handoff_is_not_found(engine: AsyncEngine) -> None:
    _, repo, _ = await _setup(engine)
    with pytest.raises(NotFound):
        await repo.get(uuid4())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changes",
    [
        pytest.param({"status": JobStatus.RUNNING}, id="running"),
        pytest.param({"status": JobStatus.SUCCEEDED, "draft": DRAFT}, id="draft"),
        pytest.param(
            {"status": JobStatus.FAILED, "failure": JobFailure.PROVIDER_ERROR}, id="failed"
        ),
        pytest.param({"generation": generation()}, id="generation"),
    ],
)
async def test_only_a_plain_queued_handoff_may_be_added(
    engine: AsyncEngine, changes: dict[str, Any]
) -> None:
    world, repo, _ = await _setup(engine)
    with pytest.raises(ValueError, match="queued handoff"):
        await repo.add(_handoff(world).model_copy(update=changes), "k1")


@pytest.mark.asyncio
async def test_the_same_key_twice_returns_the_first_handoff(engine: AsyncEngine) -> None:
    world, repo, _ = await _setup(engine)
    other_encounter = uuid4()
    first = await repo.add(_handoff(world), "k1")

    again = await repo.add(_handoff(world), "k1")
    assert again == first
    with pytest.raises(IdempotencyConflict):
        await repo.add(_handoff(world, encounter_id=other_encounter), "k1")
    # Another person's same key is a new handoff.
    other = await repo.add(_handoff(world, requested_by=world.admin_id), "k1")
    assert other.id != first.id

    async with engine.connect() as conn:
        count = (await conn.execute(select(func.count()).select_from(tables.handoff))).scalar_one()
    assert count == 2


@pytest.mark.asyncio
async def test_notes_and_handoffs_share_one_daily_cap(engine: AsyncEngine) -> None:
    world, repo, clock = await _setup(engine)
    notes = PgNoteRepository(engine, clock)
    await notes.add_rough_note(rough_note(world), "n1", HASH_A, daily_cap=2)
    first = await repo.add(_handoff(world), "h1", daily_cap=2)

    with pytest.raises(DailyCapReached):
        await repo.add(_handoff(world), "h2", daily_cap=2)
    with pytest.raises(DailyCapReached):
        await notes.add_rough_note(rough_note(world), "n2", HASH_A, daily_cap=2)
    # A repeat of a used key is answered even at the cap; no cap never refuses.
    assert await repo.add(_handoff(world), "h1", daily_cap=2) == first
    await repo.add(_handoff(world), "h3", daily_cap=None)


@pytest.mark.asyncio
async def test_the_cap_counts_from_the_request_time_not_the_clock_alone(
    engine: AsyncEngine,
) -> None:
    world, repo, clock = await _setup(engine)
    await repo.add(_handoff(world, created_at=NOW), "first", daily_cap=1)
    # The server's clock has moved on a day, but the request was made a minute after the first:
    # a check timed from the clock would no longer see the first one and let this through.
    clock.at = NOW + timedelta(hours=25)
    with pytest.raises(DailyCapReached):
        await repo.add(
            _handoff(world, created_at=NOW + timedelta(minutes=1)), "second", daily_cap=1
        )


@pytest.mark.asyncio
async def test_latest_keeps_personas_and_invited_people_apart(engine: AsyncEngine) -> None:
    world, repo, _ = await _setup(engine)
    invited = await _invited_person(engine, world)
    assert await repo.latest(world.encounter_id, persona=True) is None

    older = await repo.add(_handoff(world, created_at=NOW), "p1")
    newer = await repo.add(_handoff(world, created_at=NOW + timedelta(minutes=1)), "p2")
    theirs = await repo.add(
        _handoff(world, requested_by=invited, created_at=NOW + timedelta(minutes=2)), "i1"
    )
    assert older.id != newer.id

    assert await repo.latest(world.encounter_id, persona=True) == newer  # queued counts
    assert await repo.latest(world.encounter_id, persona=False) == theirs
    assert await repo.latest(uuid4(), persona=True) is None


@pytest.mark.asyncio
async def test_requested_by_persona_tells_the_two_sides_apart(engine: AsyncEngine) -> None:
    world, repo, _ = await _setup(engine)
    invited = await _invited_person(engine, world)
    theirs = await repo.add(_handoff(world), "p1")
    mine = await repo.add(_handoff(world, requested_by=invited), "i1")
    assert await repo.requested_by_persona(theirs.id) is True
    assert await repo.requested_by_persona(mine.id) is False
    with pytest.raises(NotFound):
        await repo.requested_by_persona(uuid4())


@pytest.mark.asyncio
async def test_latest_breaks_a_tie_on_the_newer_id(engine: AsyncEngine) -> None:
    world, repo, _ = await _setup(engine)
    high = await repo.add(_handoff(world, id=UUID(int=2)), "a")  # the higher id goes in first
    low = await repo.add(_handoff(world, id=UUID(int=1)), "b")
    assert low.id != high.id
    assert await repo.latest(world.encounter_id, persona=True) == high


@pytest.mark.asyncio
async def test_a_claim_moves_it_to_running_once(engine: AsyncEngine) -> None:
    world, repo, _ = await _setup(engine)
    made = await repo.add(_handoff(world), "k1")

    claimed = await repo.claim(made.id)
    assert claimed == made.model_copy(update={"status": JobStatus.RUNNING})
    row = await _row(engine, made.id)
    assert (row.attempts, row.claimed_at, row.updated_at) == (1, NOW, NOW)
    assert await repo.claim(made.id) is None
    assert await repo.claim(uuid4()) is None


@pytest.mark.asyncio
async def test_a_claim_is_a_lease_that_expires(engine: AsyncEngine) -> None:
    world, repo, clock = await _setup(engine)
    made = await repo.add(_handoff(world), "k1")
    assert await repo.claim(made.id) is not None

    clock.at = NOW + JOB_LEASE - timedelta(seconds=1)
    assert await repo.claim(made.id) is None
    clock.at = NOW + JOB_LEASE + timedelta(seconds=1)
    assert await repo.claim(made.id) is not None
    assert (await _row(engine, made.id)).attempts == 2


@pytest.mark.asyncio
async def test_the_fourth_claim_fails_it_instead_of_running_it(engine: AsyncEngine) -> None:
    world, repo, clock = await _setup(engine)
    made = await repo.add(_handoff(world), "k1")
    for attempt in range(MAX_JOB_ATTEMPTS):
        clock.at = NOW + (JOB_LEASE + timedelta(seconds=1)) * attempt
        assert await repo.claim(made.id) is not None
    clock.at = NOW + (JOB_LEASE + timedelta(seconds=1)) * MAX_JOB_ATTEMPTS

    assert await repo.claim(made.id) is None
    row = await _row(engine, made.id)
    assert (row.status, row.failure) == ("failed", "provider_error")
    assert await repo.claim(made.id) is None  # a failed one stays failed


@pytest.mark.asyncio
async def test_a_finished_handoff_is_never_claimed(engine: AsyncEngine) -> None:
    world, repo, _ = await _setup(engine)
    made = await repo.add(_handoff(world), "k1")
    await repo.claim(made.id)
    await repo.complete(made.id, DRAFT, generation())
    assert await repo.claim(made.id) is None


@pytest.mark.asyncio
async def test_a_completed_handoff_reads_back_with_its_draft_and_one_audit_row(
    engine: AsyncEngine,
) -> None:
    world, repo, clock = await _setup(engine)
    made = await repo.add(_handoff(world), "k1")
    await repo.claim(made.id)
    clock.at = NOW + timedelta(seconds=5)

    await repo.complete(made.id, DRAFT, generation(), steps=3, tool_calls=2)

    done = await repo.get(made.id)
    assert done.status is JobStatus.SUCCEEDED
    assert done.draft == DRAFT
    assert done.generation == generation()
    assert (await _row(engine, made.id)).updated_at == clock.at
    (event,) = await _audit_rows(engine)
    assert event.source == "system"
    assert event.actor_id == world.nurse_id
    assert event.encounter_id == world.encounter_id
    assert event.subject_id == made.id
    assert event.details == {
        "mode": "packed",
        "model": "fake-model",
        "prompt_version": "fdar-test",
        "steps": 3,
        "tool_calls": 2,
    }


@pytest.mark.asyncio
async def test_the_audit_details_leave_out_steps_and_tool_calls_when_not_given(
    engine: AsyncEngine,
) -> None:
    world, repo, _ = await _setup(engine)
    made = await repo.add(_handoff(world), "k1")
    await repo.claim(made.id)
    await repo.complete(made.id, DRAFT, generation())
    (event,) = await _audit_rows(engine)
    assert set(event.details) == {"mode", "model", "prompt_version"}


@pytest.mark.asyncio
async def test_complete_and_fail_of_a_handoff_that_is_not_open_are_not_found(
    engine: AsyncEngine,
) -> None:
    world, repo, _ = await _setup(engine)
    queued = await repo.add(_handoff(world), "k1")
    with pytest.raises(NotFound):  # queued, never claimed: not running
        await repo.complete(queued.id, DRAFT, generation())
    with pytest.raises(NotFound):
        await repo.complete(uuid4(), DRAFT, generation())

    await repo.claim(queued.id)
    await repo.complete(queued.id, DRAFT, generation())
    with pytest.raises(NotFound):
        await repo.complete(queued.id, DRAFT, generation())
    with pytest.raises(NotFound):
        await repo.fail(queued.id, JobFailure.PROVIDER_ERROR)
    with pytest.raises(NotFound):
        await repo.fail(uuid4(), JobFailure.PROVIDER_ERROR)
    assert len(await _audit_rows(engine)) == 1  # only the first completion wrote one


@pytest.mark.asyncio
async def test_a_failed_handoff_has_no_audit_row_and_a_failure(engine: AsyncEngine) -> None:
    world, repo, clock = await _setup(engine)
    made = await repo.add(_handoff(world), "k1")
    clock.at = NOW + timedelta(seconds=9)
    await repo.fail(made.id, JobFailure.MODEL_REFUSED)  # a queued one may fail too

    failed = await repo.get(made.id)
    assert (failed.status, failed.failure) == (JobStatus.FAILED, JobFailure.MODEL_REFUSED)
    assert (await _row(engine, made.id)).updated_at == clock.at
    assert await _audit_rows(engine) == []


@pytest.mark.asyncio
async def test_fail_without_a_generation_stores_sql_null(engine: AsyncEngine) -> None:
    world, repo, _ = await _setup(engine)
    plain = await repo.add(_handoff(world), "k1")
    billed = await repo.add(_handoff(world), "k2")
    await repo.claim(billed.id)

    await repo.fail(plain.id, JobFailure.PROVIDER_ERROR)
    await repo.fail(billed.id, JobFailure.INVALID_OUTPUT, generation())

    async with engine.connect() as conn:
        nulls = (
            await conn.execute(
                select(tables.handoff.c.id).where(tables.handoff.c.generation.is_(None))
            )
        ).scalars()
        assert list(nulls) == [plain.id]
    assert (await repo.get(billed.id)).generation == generation()


@pytest.mark.asyncio
async def test_resend_due_picks_only_due_ones_up_to_the_limit(engine: AsyncEngine) -> None:
    world, repo, clock = await _setup(engine)
    first = await repo.add(_handoff(world, created_at=NOW), "a")
    second = await repo.add(_handoff(world, created_at=NOW + timedelta(seconds=1)), "b")
    third = await repo.add(_handoff(world, created_at=NOW + timedelta(seconds=2)), "c")
    done = await repo.add(_handoff(world, created_at=NOW), "d")
    await repo.claim(done.id)
    await repo.complete(done.id, DRAFT, generation())
    ids = [first.id, second.id, third.id, done.id]

    clock.at = NOW + RESEND_AFTER  # not yet older than RESEND_AFTER
    assert await repo.resend_due(ids, limit=5) == []
    assert await repo.resend_due([], limit=5) == []

    clock.at = NOW + RESEND_AFTER + timedelta(seconds=3)
    assert set(await repo.resend_due(ids, limit=2)) == {first.id, second.id}  # no order promised
    assert (await _row(engine, first.id)).sent_at == clock.at
    # The marked ones wait another RESEND_AFTER; the one left out by the limit is still due.
    assert await repo.resend_due(ids, limit=5) == [third.id]
    assert await repo.resend_due(ids, limit=5) == []


@pytest.mark.asyncio
async def test_resend_due_takes_a_running_one_only_after_its_lease(engine: AsyncEngine) -> None:
    world, repo, clock = await _setup(engine)
    made = await repo.add(_handoff(world), "a")
    await repo.claim(made.id)
    assert await repo.resend_due([made.id], limit=1) == []  # not due: the claim is fresh
    clock.at = NOW + RESEND_AFTER + timedelta(seconds=1)
    assert await repo.resend_due([made.id], limit=1) == []  # lease still running
    clock.at = NOW + JOB_LEASE + RESEND_AFTER + timedelta(seconds=1)
    assert await repo.resend_due([made.id], limit=1) == [made.id]


@pytest.mark.asyncio
async def test_queued_ids_are_oldest_first_and_only_queued(engine: AsyncEngine) -> None:
    world, repo, _ = await _setup(engine)
    late = await repo.add(_handoff(world, created_at=NOW + timedelta(minutes=2)), "a")
    early = await repo.add(_handoff(world, created_at=NOW), "b")
    running = await repo.add(_handoff(world, created_at=NOW + timedelta(minutes=1)), "c")
    await repo.claim(running.id)
    assert await repo.queued_ids() == [early.id, late.id]


@pytest.mark.asyncio
async def test_fail_running_fails_only_the_running_ones(engine: AsyncEngine) -> None:
    world, repo, _ = await _setup(engine)
    running = await repo.add(_handoff(world), "a")
    queued = await repo.add(_handoff(world), "b")
    await repo.claim(running.id)

    assert await repo.fail_running(JobFailure.PROVIDER_ERROR) == 1
    assert (await repo.get(running.id)).failure is JobFailure.PROVIDER_ERROR
    assert (await repo.get(queued.id)).status is JobStatus.QUEUED
    assert await repo.fail_running(JobFailure.PROVIDER_ERROR) == 0


@pytest.mark.asyncio
async def test_count_since_counts_this_persons_requests_at_or_after(engine: AsyncEngine) -> None:
    world, repo, _ = await _setup(engine)
    await repo.add(_handoff(world, created_at=NOW - timedelta(hours=1)), "a")
    await repo.add(_handoff(world, created_at=NOW), "b")
    await repo.add(_handoff(world, created_at=NOW + timedelta(hours=1)), "c")
    await repo.add(_handoff(world, requested_by=world.admin_id, created_at=NOW), "d")

    assert await repo.count_since(world.nurse_id, NOW) == 2
    assert await repo.count_since(world.nurse_id, NOW - timedelta(days=1)) == 3
    assert await repo.count_since(world.admin_id, NOW) == 1
    assert await repo.count_since(uuid4(), NOW) == 0
