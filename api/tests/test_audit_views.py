"""Opening a patient or a note is logged once per 15 minutes; no log row, no answer."""

from collections.abc import Iterator
from datetime import timedelta
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI
from nursing_api.deps import get_audit
from nursing_core.demo import load_demo_cases
from nursing_core.domain.audit import AuditEvent, AuditKind, NewAuditEvent
from nursing_core.storage import tables
from nursing_core.storage.audit import event_from_row
from sqlalchemy import select

from .helpers import PH_STAFF, US_STAFF, MutableClock, drain, keep_open, post_note, sign_in
from .test_notes import make_draft

PH_CASE = next(c for c in load_demo_cases() if c.facility_key == "ph-demo")


async def rows(app: FastAPI, kind: AuditKind, actor: UUID | None = None) -> list[AuditEvent]:
    """The stored rows of one kind (and actor); the log also holds the write rows."""
    async with app.state.engine.connect() as conn:
        found = (
            await conn.execute(
                select(tables.audit_event)
                .where(tables.audit_event.c.kind == kind.value)
                .order_by(tables.audit_event.c.seq)
            )
        ).all()
    events = [event_from_row(row) for row in found]
    assert all(isinstance(e, AuditEvent) for e in events)
    return [e for e in events if actor is None or e.actor_id == actor]


@pytest.mark.asyncio
async def test_polling_a_patient_page_adds_one_view(
    app: FastAPI, client: httpx.AsyncClient, clock: MutableClock
) -> None:
    await sign_in(client, PH_STAFF)
    path = f"/api/v1/patients/{PH_CASE.patient_id}"
    for _ in range(29):  # polling every 30 seconds for 14.5 minutes
        assert (await client.get(path)).status_code == 200
        clock.advance(timedelta(seconds=30))
        await keep_open(client)
    views = await rows(app, AuditKind.PATIENT_VIEWED, PH_STAFF)
    assert [(v.subject_id, v.encounter_id) for v in views] == [
        (
            PH_CASE.patient_id,
            (await app.state.patients.get_patient(PH_CASE.patient_id)).encounter_id,
        )
    ]
    clock.advance(timedelta(seconds=29))  # 14 minutes 59 seconds after the first view
    await keep_open(client)
    assert (await client.get(path)).status_code == 200
    assert len(await rows(app, AuditKind.PATIENT_VIEWED, PH_STAFF)) == 1
    clock.advance(timedelta(seconds=2))  # just past 15 minutes
    await keep_open(client)
    assert (await client.get(path)).status_code == 200
    assert len(await rows(app, AuditKind.PATIENT_VIEWED, PH_STAFF)) == 2


@pytest.mark.asyncio
async def test_a_refused_view_adds_no_row(app: FastAPI, client: httpx.AsyncClient) -> None:
    await sign_in(client, US_STAFF)
    assert (await client.get(f"/api/v1/patients/{PH_CASE.patient_id}")).status_code == 404
    assert await rows(app, AuditKind.PATIENT_VIEWED) == []


@pytest.mark.asyncio
async def test_the_list_logs_its_own_kind_once(app: FastAPI, client: httpx.AsyncClient) -> None:
    await sign_in(client, PH_STAFF)
    for _ in range(3):
        assert (await client.get("/api/v1/patients")).status_code == 200
    (view,) = await rows(app, AuditKind.PATIENT_LIST_VIEWED)
    assert (view.actor_id, view.encounter_id, view.subject_id) == (PH_STAFF, None, None)


@pytest.mark.asyncio
async def test_the_note_page_logs_its_own_kind_once(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await sign_in(client, PH_STAFF)
    note_id = await make_draft(app, client)
    for _ in range(3):
        assert (await client.get(f"/api/v1/notes/{note_id}")).status_code == 200
    (view,) = await rows(app, AuditKind.NOTE_VIEWED)
    note = await app.state.notes.get_note(note_id)
    assert (view.actor_id, view.subject_id, view.encounter_id) == (
        PH_STAFF,
        note_id,
        note.encounter_id,
    )


@pytest.mark.asyncio
async def test_a_line_action_that_changes_nothing_is_logged_as_a_view(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    """It answers with the whole note, as opening it does."""
    await sign_in(client, PH_STAFF)
    note_id = await make_draft(app, client)
    note = await app.state.notes.get_note(note_id)
    line_id = note.draft.entries[0].data[0].id
    path = f"/api/v1/notes/{note_id}/lines/{line_id}"
    changed = await client.patch(path, json={"action": "remove"}, headers={"If-Match": '"v1"'})
    assert (changed.status_code, changed.json()["version"]) == (200, 2)
    assert await rows(app, AuditKind.NOTE_VIEWED) == []  # a change is logged as a change
    again = await client.patch(path, json={"action": "remove"}, headers={"If-Match": '"v2"'})
    assert (again.status_code, again.json()["version"]) == (200, 2)
    (view,) = await rows(app, AuditKind.NOTE_VIEWED)
    assert (view.actor_id, view.subject_id, view.encounter_id) == (
        PH_STAFF,
        note_id,
        note.encounter_id,
    )


@pytest.mark.asyncio
async def test_job_polls_are_not_views(app: FastAPI, client: httpx.AsyncClient) -> None:
    await sign_in(client, PH_STAFF)
    posted = await post_note(client, PH_CASE.patient_id, PH_CASE.rough_note.text, key="key-1")
    assert posted.status_code == 202, posted.text
    await drain(app)
    for _ in range(4):
        job = await client.get(f"/api/v1/draft-jobs/{posted.json()['id']}")
        assert job.json()["status"] == "succeeded"
    for kind in (AuditKind.PATIENT_VIEWED, AuditKind.NOTE_VIEWED, AuditKind.PATIENT_LIST_VIEWED):
        assert await rows(app, kind) == []


class FailingLog:
    async def record(self, event: NewAuditEvent) -> AuditEvent:
        raise RuntimeError("the log is down")

    async def record_view(self, event: NewAuditEvent) -> AuditEvent | None:
        raise RuntimeError("the log is down")


@pytest.fixture
def failing_log(app: FastAPI) -> Iterator[None]:
    app.dependency_overrides[get_audit] = FailingLog
    yield
    app.dependency_overrides.pop(get_audit, None)


@pytest.mark.asyncio
@pytest.mark.usefixtures("failing_log")
async def test_no_answer_when_the_log_cannot_be_written(
    client: httpx.AsyncClient,
) -> None:
    await sign_in(client, PH_STAFF)
    response = await client.get(f"/api/v1/patients/{PH_CASE.patient_id}")
    assert response.status_code == 500
    assert PH_CASE.display_name not in response.text
    assert str(PH_CASE.patient_id) not in response.text
