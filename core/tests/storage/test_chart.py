"""The chart reader on a real database: the patient, one side's shift notes, the newest draft."""

from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from nursing_core.clock import FixedClock
from nursing_core.domain.errors import NotFound
from nursing_core.domain.handoff import HandoffDraft, HandoffMode
from nursing_core.domain.jobs import JobStatus
from nursing_core.domain.notes import RoughNote
from nursing_core.domain.shifts import ShiftRef
from nursing_core.ports import ChartReader
from nursing_core.storage import tables
from nursing_core.storage.chart import PgChartReader
from nursing_core.storage.patients import PgPatientRepository
from nursing_core.storage.rows import shift_columns
from sqlalchemy import insert, text
from sqlalchemy.ext.asyncio import AsyncEngine

from .world import NOW, World, build_world, generation, rough_note

CLOCK = FixedClock(NOW)
HASH = "a" * 64


def draft(text: str) -> HandoffDraft:
    return HandoffDraft.model_validate(
        {
            "lines": [
                {
                    "id": "S1",
                    "section": "S",
                    "text": text,
                    "status": "source_found",
                    "source_quotes": [],
                    "number_mismatches": [],
                    "ambiguous_terms": [],
                }
            ],
            "empty_sections": ["B", "A", "R"],
            "source_text": "x",
            "sources": [],
        }
    )


async def add_user(engine: AsyncEngine, world: World, *, persona: bool) -> UUID:
    user_id = uuid4()
    async with engine.begin() as conn:
        await conn.execute(
            insert(tables.app_user).values(
                id=user_id,
                display_name="Invited Nurse",
                initials="IN",
                role="staff_nurse",
                facility_id=world.facility_id,
                email=None if persona else f"{user_id}@example.com",
                persona=persona,
            )
        )
    return user_id


async def add_note(
    engine: AsyncEngine, world: World, author: UUID, text: str, minutes: int, shift: ShiftRef
) -> RoughNote:
    note = rough_note(
        world,
        author_id=author,
        text=text,
        written_at=NOW + timedelta(minutes=minutes),
        shift=shift,
    )
    async with engine.begin() as conn:
        await conn.execute(
            insert(tables.rough_note).values(
                id=note.id,
                encounter_id=note.encounter_id,
                author_id=author,
                text=note.text,
                written_at=note.written_at,
                note_format=note.note_format.value,
                idempotency_key=str(uuid4()),
                body_hash=HASH,
                **shift_columns(shift),
            )
        )
    return note


async def add_handoff(
    engine: AsyncEngine,
    world: World,
    author: UUID,
    *,
    minutes: int,
    text: str | None,
    id_: UUID | None = None,
) -> UUID:
    handoff_id = id_ or uuid4()
    documents = (
        {
            "draft": draft(text).model_dump(mode="json"),
            "generation": generation().model_dump(mode="json"),
        }
        if text
        else {}
    )
    async with engine.begin() as conn:
        await conn.execute(
            insert(tables.handoff).values(
                id=handoff_id,
                encounter_id=world.encounter_id,
                requested_by=author,
                idempotency_key=str(uuid4()),
                mode=HandoffMode.AGENT.value,
                status=(JobStatus.SUCCEEDED if text else JobStatus.QUEUED).value,
                created_at=NOW + timedelta(minutes=minutes),
                updated_at=NOW + timedelta(minutes=minutes),
                **documents,
                **shift_columns(rough_note(world).shift),
            )
        )
    return handoff_id


@pytest.mark.asyncio
async def test_the_patient_is_the_one_the_patient_repository_gives(engine: AsyncEngine) -> None:
    world = await build_world(engine)
    reader: ChartReader = PgChartReader(engine, CLOCK)
    expected = await PgPatientRepository(engine, CLOCK).get_patient_by_encounter(world.encounter_id)
    assert await reader.patient(world.encounter_id) == expected
    with pytest.raises(NotFound):
        await reader.patient(uuid4())


@pytest.mark.asyncio
async def test_each_side_reads_only_its_own_notes_of_this_shift_oldest_first(
    engine: AsyncEngine,
) -> None:
    world = await build_world(engine)
    persona = world.nurse_id
    invited = await add_user(engine, world, persona=False)
    shift = rough_note(world).shift
    elsewhere = shift.model_copy(
        update={
            "starts_at": shift.starts_at + timedelta(days=1),
            "ends_at": shift.ends_at + timedelta(days=1),
        }
    )
    late = await add_note(engine, world, persona, "persona, later", 30, shift)
    early = await add_note(engine, world, persona, "persona, earlier", 10, shift)
    mine = await add_note(engine, world, invited, "invited nurse", 20, shift)
    await add_note(engine, world, persona, "persona, another shift", 15, elsewhere)
    reader = PgChartReader(engine, CLOCK)
    got = await reader.shift_notes(world.encounter_id, shift, persona=True)
    assert [n.id for n in got] == [early.id, late.id]
    assert got == [early, late]
    assert [n.id for n in await reader.shift_notes(world.encounter_id, shift, persona=False)] == [
        mine.id
    ]
    assert (
        await reader.shift_notes(
            world.encounter_id, elsewhere.model_copy(update={"code": "x"}), persona=False
        )
        == []
    )
    assert [
        n.text for n in await reader.shift_notes(world.encounter_id, elsewhere, persona=True)
    ] == ["persona, another shift"]


@pytest.mark.asyncio
async def test_the_newest_handoff_with_a_draft_of_that_side_is_the_latest(
    engine: AsyncEngine,
) -> None:
    world = await build_world(engine)
    reader = PgChartReader(engine, CLOCK)
    invited = await add_user(engine, world, persona=False)
    assert await reader.latest_handoff(world.encounter_id, persona=True) is None
    await add_handoff(engine, world, world.nurse_id, minutes=1, text="old")
    newest = await add_handoff(engine, world, world.nurse_id, minutes=5, text="newest")
    await add_handoff(engine, world, world.nurse_id, minutes=9, text=None)  # queued: no draft
    theirs = await add_handoff(engine, world, invited, minutes=3, text="invited draft")
    latest = await reader.latest_handoff(world.encounter_id, persona=True)
    assert latest is not None
    assert latest.id == newest
    assert latest.draft is not None
    assert latest.draft.lines[0].text == "newest"
    other = await reader.latest_handoff(world.encounter_id, persona=False)
    assert other is not None
    assert other.id == theirs
    assert await reader.latest_handoff(uuid4(), persona=True) is None


@pytest.mark.asyncio
async def test_two_drafts_at_one_instant_go_by_the_higher_id(engine: AsyncEngine) -> None:
    world = await build_world(engine)
    low, high = UUID(int=1), UUID(int=2)
    await add_handoff(engine, world, world.nurse_id, minutes=4, text="low", id_=low)
    await add_handoff(engine, world, world.nurse_id, minutes=4, text="high", id_=high)
    latest = await PgChartReader(engine, CLOCK).latest_handoff(world.encounter_id, persona=True)
    assert latest is not None
    assert latest.id == high


@pytest.mark.asyncio
async def test_a_json_null_draft_is_not_a_draft(engine: AsyncEngine) -> None:
    world = await build_world(engine)
    real = await add_handoff(engine, world, world.nurse_id, minutes=1, text="the real draft")
    async with engine.begin() as conn:  # the table allows a JSON null where a draft goes
        await conn.execute(
            insert(tables.handoff).values(
                id=uuid4(),
                encounter_id=world.encounter_id,
                requested_by=world.nurse_id,
                idempotency_key=str(uuid4()),
                mode=HandoffMode.AGENT.value,
                status=JobStatus.SUCCEEDED.value,
                created_at=NOW + timedelta(minutes=9),
                updated_at=NOW + timedelta(minutes=9),
                draft=text("'null'::jsonb"),
                **shift_columns(rough_note(world).shift),
            )
        )
    latest = await PgChartReader(engine, CLOCK).latest_handoff(world.encounter_id, persona=True)
    assert latest is not None
    assert latest.id == real
