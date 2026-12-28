"""Grants on a real database: the hash, the limits, the audit rows and who loses what."""

from datetime import timedelta
from uuid import uuid4

import pytest
from nursing_core.clock import FixedClock
from nursing_core.domain.audit import AuditKind, AuditSource
from nursing_core.domain.errors import NotFound
from nursing_core.domain.shifts import default_shift
from nursing_core.domain.users import Role
from nursing_core.storage import tables
from nursing_core.storage.accounts import PgUserRepository
from nursing_core.storage.grants import (
    GrantRefused,
    GrantState,
    PgGrantRepository,
    hash_token,
)
from sqlalchemy import insert, select, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from .world import NOW, add_patient, build_world

CLOCK = FixedClock(NOW)

pytestmark = pytest.mark.asyncio


async def _setup(engine: AsyncEngine):
    world = await build_world(engine)
    repo = PgGrantRepository(engine, CLOCK)
    shift = default_shift(NOW, world.profile)
    return world, repo, shift


async def _events(engine: AsyncEngine, kind: AuditKind):
    async with engine.begin() as conn:
        rows = (
            await conn.execute(
                select(tables.audit_event).where(tables.audit_event.c.kind == kind.value)
            )
        ).all()
    return rows


async def test_only_the_hash_is_stored(engine: AsyncEngine) -> None:
    world, repo, shift = await _setup(engine)
    issued = await repo.issue(world.nurse_id, world.encounter_id, shift, 12)
    async with engine.begin() as conn:
        rows = (await conn.execute(select(tables.mcp_grant))).all()
    assert [row.token_hash for row in rows] == [hash_token(issued.token)]
    assert issued.token not in repr(issued)
    assert issued.token not in " ".join(str(value) for value in rows[0])
    assert issued.grant.expires_at == NOW + timedelta(hours=12)
    assert issued.grant.created_at == NOW
    caller = issued.grant.caller
    assert (caller.role, caller.facility_key, caller.persona) == (Role.STAFF_NURSE, "ph-demo", True)
    assert caller.source is AuditSource.MCP
    assert caller.shift == shift
    assert await repo.find(issued.token) == issued.grant


@pytest.mark.parametrize("hours", [0, 13, -1])
async def test_hours_outside_one_to_twelve_are_refused(engine: AsyncEngine, hours: int) -> None:
    world, repo, shift = await _setup(engine)
    with pytest.raises(ValueError, match="hours"):
        await repo.issue(world.nurse_id, world.encounter_id, shift, hours)
    assert await repo.list_grants() == []


async def test_the_database_also_limits_the_length(engine: AsyncEngine) -> None:
    world, _, shift = await _setup(engine)
    from nursing_core.storage.rows import shift_columns
    from sqlalchemy import insert

    with pytest.raises(DBAPIError):
        async with engine.begin() as conn:
            await conn.execute(
                insert(tables.mcp_grant).values(
                    id=uuid4(),
                    token_hash="a" * 64,
                    user_id=world.nurse_id,
                    encounter_id=world.encounter_id,
                    **shift_columns(shift),
                    created_at=NOW,
                    expires_at=NOW + timedelta(hours=13),
                )
            )


async def test_an_expired_revoked_or_unknown_token_is_refused(engine: AsyncEngine) -> None:
    world, repo, shift = await _setup(engine)
    issued = await repo.issue(world.nurse_id, world.encounter_id, shift, 1)
    assert await repo.find("not-a-token") is None
    later = PgGrantRepository(engine, FixedClock(NOW + timedelta(hours=1)))
    assert await later.find(issued.token) is None  # the end itself is already over
    just_before = PgGrantRepository(engine, FixedClock(NOW + timedelta(minutes=59)))
    assert await just_before.find(issued.token) is not None
    await repo.revoke(issued.grant.id)
    assert await repo.find(issued.token) is None


async def test_a_revoked_user_loses_every_grant(engine: AsyncEngine) -> None:
    world, repo, shift = await _setup(engine)
    first = await repo.issue(world.nurse_id, world.encounter_id, shift, 12)
    second = await repo.issue(world.nurse_id, world.encounter_id, shift, 2)
    await PgUserRepository(engine).revoke(world.nurse_id, NOW, by=None)
    assert await repo.find(first.token) is None
    assert await repo.find(second.token) is None
    with pytest.raises(GrantRefused):
        await repo.issue(world.nurse_id, world.encounter_id, shift, 2)
    assert len(await repo.list_grants()) == 2  # the record stays


async def test_issue_for_an_unknown_user_is_not_found(engine: AsyncEngine) -> None:
    world, repo, shift = await _setup(engine)
    with pytest.raises(NotFound):
        await repo.issue(world.patient_id, world.encounter_id, shift, 2)


async def test_one_created_row_and_one_revoked_row(engine: AsyncEngine) -> None:
    world, repo, shift = await _setup(engine)
    issued = await repo.issue(world.nurse_id, world.encounter_id, shift, 5)
    created = await _events(engine, AuditKind.GRANT_CREATED)
    assert len(created) == 1
    row = created[0]
    assert (row.source, row.actor_id, row.encounter_id, row.subject_id) == (
        "system",
        None,
        world.encounter_id,
        issued.grant.id,
    )
    assert row.details == {"hours": 5}
    ended = await repo.revoke(issued.grant.id)
    again = await repo.revoke(issued.grant.id)
    assert ended.revoked_at == NOW
    assert again == ended
    revoked = await _events(engine, AuditKind.GRANT_REVOKED)
    assert len(revoked) == 1
    assert (revoked[0].source, revoked[0].actor_id, revoked[0].subject_id) == (
        "system",
        None,
        issued.grant.id,
    )
    assert revoked[0].details == {}


async def test_revoking_an_unknown_grant_is_not_found(engine: AsyncEngine) -> None:
    world, repo, _ = await _setup(engine)
    with pytest.raises(NotFound):
        await repo.revoke(world.patient_id)


async def test_a_revoked_person_s_grant_is_listed_as_not_active(engine: AsyncEngine) -> None:
    world, repo, shift = await _setup(engine)
    await repo.issue(world.nurse_id, world.encounter_id, shift, 4)
    before = await repo.summaries()
    assert [s.state(NOW) for s in before] == [GrantState.ACTIVE]
    await PgUserRepository(engine).revoke(world.nurse_id, NOW, by=None)
    after = await repo.summaries()
    assert [s.state(NOW) for s in after] == [GrantState.REVOKED]


async def test_the_list_is_newest_first_with_ended_ones(engine: AsyncEngine) -> None:
    world, repo, shift = await _setup(engine)
    old = await repo.issue(world.nurse_id, world.encounter_id, shift, 1)
    newer_repo = PgGrantRepository(engine, FixedClock(NOW + timedelta(minutes=5)))
    new = await newer_repo.issue(world.nurse_id, world.encounter_id, shift, 12)
    await newer_repo.revoke(old.grant.id)
    assert [g.id for g in await repo.list_grants()] == [new.grant.id, old.grant.id]
    summaries = await newer_repo.summaries()
    assert [s.state(NOW + timedelta(minutes=5)) for s in summaries] == [
        GrantState.ACTIVE,
        GrantState.REVOKED,
    ]
    assert summaries[0].record_number == world.identity.record_number
    assert summaries[0].initials == "SN"
    expired = summaries[0].state(NOW + timedelta(hours=13))
    assert expired is GrantState.EXPIRED


async def test_prepare_names_a_person_and_an_open_encounter(engine: AsyncEngine) -> None:
    world, repo, _ = await _setup(engine)
    record = world.identity.record_number
    by_initials = await repo.prepare("sn", record)
    by_admin = await repo.prepare("VL", record)
    assert by_initials.user.id == world.nurse_id
    assert by_initials.encounter_id == world.encounter_id
    assert by_initials.facility.key == "ph-demo"
    assert by_admin.user.role is Role.ADMIN
    assert by_admin.encounter_id == world.encounter_id
    with pytest.raises(GrantRefused, match="record number"):
        await repo.prepare("SN", "NOPE-1")
    with pytest.raises(GrantRefused, match="no such person"):
        await repo.prepare("ZZ", record)
    with pytest.raises(GrantRefused, match="no such person"):
        await repo.prepare("nobody@example.test", record)


async def test_prepare_by_email_and_refusals(engine: AsyncEngine) -> None:
    world, repo, _ = await _setup(engine)
    record = world.identity.record_number
    users = PgUserRepository(engine)
    invited = await users.invite(
        "Pat.Nurse@Example.test", Role.STAFF_NURSE, "ph-demo", None, now=NOW
    )
    with pytest.raises(GrantRefused, match="not active"):
        await repo.prepare("pat.nurse@example.test", record)  # never signed in
    async with engine.begin() as conn:
        await conn.execute(
            update(tables.app_user)
            .where(tables.app_user.c.id == invited.id)
            .values(google_sub="sub-1")
        )
    assert (await repo.prepare("PAT.NURSE@example.test", record)).user.id == invited.id
    await users.revoke(invited.id, NOW, by=None)
    with pytest.raises(GrantRefused, match="not active"):
        await repo.prepare("pat.nurse@example.test", record)


async def test_a_discharged_stay_and_a_name_in_two_facilities(engine: AsyncEngine) -> None:
    world, repo, _ = await _setup(engine)
    record = world.identity.record_number
    async with engine.begin() as conn:
        await conn.execute(
            update(tables.encounter)
            .where(tables.encounter.c.id == world.encounter_id)
            .values(discharged_at=NOW + timedelta(hours=1))
        )
    with pytest.raises(GrantRefused, match="record number"):
        await repo.prepare("SN", record)
    _, second = await add_patient(
        engine, world, display_name="Dup", ward="W2", bed_label="B9", record_number=record + "-X"
    )
    assert (await repo.prepare("SN", record + "-X")).encounter_id == second


async def test_the_admin_is_refused_an_ambiguous_record_number(engine: AsyncEngine) -> None:
    world, repo, _ = await _setup(engine)
    record = world.identity.record_number
    from nursing_core.demo import DEMO_FACILITIES
    from nursing_core.storage.rows import facility_columns, shift_rows
    from sqlalchemy import insert

    other = next(f for f in DEMO_FACILITIES if f.key == "us-demo")
    other_id, ward_id, bed_id, patient_id, encounter_id = (uuid4() for _ in range(5))
    identity = world.identity
    async with engine.begin() as conn:
        await conn.execute(
            insert(tables.facility).values(
                id=other_id,
                key=other.key,
                **facility_columns(other),
                version=1,
                updated_by=None,
                updated_at=NOW,
            )
        )
        await conn.execute(insert(tables.shift_definition), shift_rows(other_id, other.shifts))
        await conn.execute(insert(tables.ward).values(id=ward_id, facility_id=other_id, name="W"))
        await conn.execute(insert(tables.bed).values(id=bed_id, ward_id=ward_id, label="B"))
        await conn.execute(
            insert(tables.patient).values(
                id=patient_id,
                facility_id=other_id,
                display_name="Other",
                sex="F",
                birth_date=identity.birth_date,
                given_name="Ana",
                family_name="Other",
                record_number=record,
            )
        )
        await conn.execute(
            insert(tables.encounter).values(
                id=encounter_id, patient_id=patient_id, bed_id=bed_id, admitted_at=NOW
            )
        )
    with pytest.raises(GrantRefused, match="more than one"):
        await repo.prepare("VL", record)
    assert (await repo.prepare("SN", record)).encounter_id == world.encounter_id


async def test_initials_shared_by_two_people_are_refused(engine: AsyncEngine) -> None:
    world, repo, _ = await _setup(engine)
    async with engine.begin() as conn:
        await conn.execute(
            insert(tables.app_user).values(
                id=uuid4(),
                display_name="Sam Navarro, RN",
                initials="SN",
                role="staff_nurse",
                facility_id=world.facility_id,
                persona=True,
            )
        )
    with pytest.raises(GrantRefused, match="more than one person"):
        await repo.prepare("SN", world.identity.record_number)
