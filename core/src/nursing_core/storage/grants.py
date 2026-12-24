"""Grants: a short-lived, revocable permission for one person to read one patient's chart.

A grant names one person, one open encounter and one shift. Its token is shown once, when it is
issued; only the token's SHA-256 is kept, so the database cannot give a token back. Every change
is saved together with its audit row (`append_event` last), and a person who is revoked loses
every grant they hold at the next lookup.
"""

import hashlib
import secrets
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any, Final
from uuid import UUID, uuid4

from pydantic import Field
from sqlalchemy import ColumnElement, Select, func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from nursing_core.domain import DomainModel
from nursing_core.domain.audit import AuditKind, AuditSource, NewAuditEvent
from nursing_core.domain.errors import DomainError, NotFound
from nursing_core.domain.facility import FacilityProfile
from nursing_core.domain.grants import Caller, Grant
from nursing_core.domain.shifts import ShiftRef
from nursing_core.domain.users import Role, UserStatus
from nursing_core.ports import Clock
from nursing_core.storage import tables
from nursing_core.storage.accounts import PgUserRepository, StoredUser
from nursing_core.storage.audit import append_event
from nursing_core.storage.facilities import load_facilities
from nursing_core.storage.rows import AnyRow, shift_columns, shift_from_row

MAX_GRANT_HOURS: Final = 12  # the database checks the same limit

_GRANT = tables.mcp_grant
_USER = tables.app_user
_FACILITY = tables.facility


class GrantRefused(DomainError):
    """No grant can be made for this request, or the token names no live grant. The message is
    one plain line and never holds a token."""


class GrantState(StrEnum):
    ACTIVE = "active"
    EXPIRED = "expired"
    REVOKED = "revoked"


class IssuedGrant(DomainModel):
    grant: Grant
    token: str = Field(repr=False)  # shown once: only its hash is kept


def _state_of(grant: Grant, person_revoked: bool, now: datetime) -> GrantState:
    """The one liveness rule: a grant is active until it, or its person, is revoked, or it ends."""
    if grant.revoked_at is not None or person_revoked:
        return GrantState.REVOKED
    if now >= grant.expires_at:
        return GrantState.EXPIRED
    return GrantState.ACTIVE


class GrantSummary(DomainModel):
    """A grant with what a list shows of its person and patient."""

    grant: Grant
    initials: str
    record_number: str
    person_revoked: bool = False

    def state(self, now: datetime) -> GrantState:
        return _state_of(self.grant, self.person_revoked, now)


class Target(DomainModel):
    """Who a grant is for and what it opens, as the command line named them."""

    user: StoredUser
    encounter_id: UUID
    facility: FacilityProfile  # the patient's facility: its shifts decide the grant's shift


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _query() -> Select[*tuple[Any, ...]]:
    return (
        select(
            _GRANT.c.id,
            _GRANT.c.user_id,
            _GRANT.c.encounter_id,
            _GRANT.c.shift_code,
            _GRANT.c.shift_label,
            _GRANT.c.shift_starts_at,
            _GRANT.c.shift_ends_at,
            _GRANT.c.shift_date,
            _GRANT.c.shift_timezone,
            _GRANT.c.created_at,
            _GRANT.c.expires_at,
            _GRANT.c.revoked_at,
            _USER.c.role,
            _USER.c.persona,
            _USER.c.initials,
            _USER.c.revoked_at.label("user_revoked_at"),
            _FACILITY.c.key.label("facility_key"),
            tables.patient.c.record_number,
        )
        .select_from(
            _GRANT.join(_USER, _USER.c.id == _GRANT.c.user_id)
            .outerjoin(_FACILITY, _FACILITY.c.id == _USER.c.facility_id)
            .join(tables.encounter, tables.encounter.c.id == _GRANT.c.encounter_id)
            .join(tables.patient, tables.patient.c.id == tables.encounter.c.patient_id)
        )
        .order_by(_GRANT.c.created_at.desc(), _GRANT.c.id)
    )


def _grant_from_row(row: AnyRow) -> Grant:
    return Grant(
        id=row.id,
        caller=Caller(
            user_id=row.user_id,
            role=Role(row.role),
            facility_key=row.facility_key,
            persona=row.persona,
            encounter_id=row.encounter_id,
            shift=shift_from_row(row),
            source=AuditSource.MCP,
        ),
        created_at=row.created_at,
        expires_at=row.expires_at,
        revoked_at=row.revoked_at,
    )


async def _load(conn: AsyncConnection, *conditions: ColumnElement[bool]) -> list[AnyRow]:
    return list((await conn.execute(_query().where(*conditions))).all())


class PgGrantRepository:
    def __init__(self, engine: AsyncEngine, clock: Clock) -> None:
        self._engine = engine
        self._clock = clock

    async def prepare(self, who: str, record_number: str) -> Target:
        """The person and the open encounter a command line names. Raises `GrantRefused`.

        `who` is an email (it holds an "@") or a demo persona's initials. Only an active person
        qualifies. The patient is looked up in the person's facility; the admin's search covers
        every facility, and an ambiguous record number is refused.
        """
        user = await self._person(who)
        async with self._engine.begin() as conn:
            conditions = [
                tables.patient.c.record_number == record_number,
                tables.encounter.c.discharged_at.is_(None),
            ]
            if user.facility_key is not None:
                conditions.append(_FACILITY.c.key == user.facility_key)
            rows = (
                await conn.execute(
                    select(tables.encounter.c.id, _FACILITY.c.key)
                    .select_from(
                        tables.encounter.join(
                            tables.patient, tables.patient.c.id == tables.encounter.c.patient_id
                        ).join(_FACILITY, _FACILITY.c.id == tables.patient.c.facility_id)
                    )
                    .where(*conditions)
                )
            ).all()
            if not rows:
                raise GrantRefused("no patient with that record number is admitted there")
            if len(rows) > 1:
                raise GrantRefused("that record number matches more than one patient")
            facility = (await load_facilities(conn, _FACILITY.c.key == rows[0].key))[0]
        return Target(user=user, encounter_id=rows[0].id, facility=facility.profile)

    async def _person(self, who: str) -> StoredUser:
        users = PgUserRepository(self._engine)
        if "@" in who:
            user = await users.get_user_by_email(who)
        else:
            async with self._engine.begin() as conn:
                found = (
                    (
                        await conn.execute(
                            select(_USER.c.id).where(
                                _USER.c.persona.is_(True),
                                func.upper(_USER.c.initials) == who.strip().upper(),
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
            if len(found) > 1:
                raise GrantRefused("those initials match more than one person")
            user = await users.get_user(found[0]) if found else None
        if user is None:
            raise GrantRefused("no such person")
        if user.status is not UserStatus.ACTIVE:
            raise GrantRefused("that person is not active")
        return user

    async def issue(
        self, user_id: UUID, encounter_id: UUID, shift: ShiftRef, hours: int
    ) -> IssuedGrant:
        if not 1 <= hours <= MAX_GRANT_HOURS:
            raise ValueError(f"hours must be from 1 to {MAX_GRANT_HOURS}")
        now = self._clock.now()
        token = secrets.token_urlsafe(32)
        grant_id = uuid4()
        async with self._engine.begin() as conn:
            user = (
                await conn.execute(select(_USER.c.revoked_at).where(_USER.c.id == user_id))
            ).one_or_none()
            if user is None:
                raise NotFound("no such user")
            if user.revoked_at is not None:
                raise GrantRefused("that person is not active")
            await conn.execute(
                insert(_GRANT).values(
                    id=grant_id,
                    token_hash=hash_token(token),
                    user_id=user_id,
                    encounter_id=encounter_id,
                    **shift_columns(shift),
                    created_at=now,
                    expires_at=now + timedelta(hours=hours),
                )
            )
            row = (await _load(conn, _GRANT.c.id == grant_id))[0]
            await append_event(
                conn,
                NewAuditEvent(
                    kind=AuditKind.GRANT_CREATED,
                    source=AuditSource.SYSTEM,
                    actor_id=None,
                    encounter_id=encounter_id,
                    subject_id=grant_id,
                    details={"hours": hours},
                ),
                now,
            )
        return IssuedGrant(grant=_grant_from_row(row), token=token)

    async def find(self, token: str) -> Grant | None:
        """The grant this token names while it is live; None for anything else."""
        now = self._clock.now()
        async with self._engine.begin() as conn:
            rows = await _load(conn, _GRANT.c.token_hash == hash_token(token))
        if not rows:
            return None
        row = rows[0]
        grant = _grant_from_row(row)
        if _state_of(grant, row.user_revoked_at is not None, now) is not GrantState.ACTIVE:
            return None
        return grant

    async def list_grants(self) -> list[Grant]:
        return [item.grant for item in await self.summaries()]

    async def summaries(self) -> list[GrantSummary]:
        """Every grant, newest first, ended ones too."""
        async with self._engine.begin() as conn:
            rows = await _load(conn)
        return [
            GrantSummary(
                grant=_grant_from_row(row),
                initials=row.initials,
                record_number=row.record_number,
                person_revoked=row.user_revoked_at is not None,
            )
            for row in rows
        ]

    async def revoke(self, grant_id: UUID) -> Grant:
        """Ends the grant. A second revoke changes nothing and adds no audit row."""
        now = self._clock.now()
        async with self._engine.begin() as conn:
            locked = (
                await conn.execute(
                    select(_GRANT.c.revoked_at, _GRANT.c.encounter_id)
                    .where(_GRANT.c.id == grant_id)
                    .with_for_update()
                )
            ).one_or_none()
            if locked is None:
                raise NotFound("no such grant")
            if locked.revoked_at is None:
                await conn.execute(
                    update(_GRANT).where(_GRANT.c.id == grant_id).values(revoked_at=now)
                )
                row = (await _load(conn, _GRANT.c.id == grant_id))[0]
                await append_event(
                    conn,
                    NewAuditEvent(
                        kind=AuditKind.GRANT_REVOKED,
                        source=AuditSource.SYSTEM,
                        actor_id=None,
                        encounter_id=locked.encounter_id,
                        subject_id=grant_id,
                    ),
                    now,
                )
                return _grant_from_row(row)
            return _grant_from_row((await _load(conn, _GRANT.c.id == grant_id))[0])


__all__ = [
    "MAX_GRANT_HOURS",
    "GrantRefused",
    "GrantState",
    "GrantSummary",
    "IssuedGrant",
    "PgGrantRepository",
    "Target",
    "hash_token",
]
