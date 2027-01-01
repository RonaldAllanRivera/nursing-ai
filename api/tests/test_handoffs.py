"""The handoff endpoints: asking for a handoff, reading it, and who may do either."""

import logging
from datetime import timedelta
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI
from nursing_core.demo import load_demo_cases
from nursing_core.domain.handoff import HandoffMode
from nursing_core.domain.jobs import JobKind, JobStatus
from nursing_core.storage import tables
from sqlalchemy import func, select

from .helpers import (
    ADMIN,
    PH_STAFF,
    US_STAFF,
    MutableClock,
    add_invited_nurse,
    client_for,
    drain,
    post_note,
    sign_in,
)
from .test_handoff_worker import (
    NOTE_TEXT,
    ModelSpy,
    ToolboxSpy,
    answer_turn,
    handoff_app,
)

PH_CASE = next(case for case in load_demo_cases() if case.facility_key == "ph-demo")
ASK = f"/api/v1/patients/{PH_CASE.patient_id}/handoffs"
LATEST = f"{ASK}/latest"
ONE = f"/api/v1/handoffs/{uuid4()}"
KEY = {"Idempotency-Key": "k-1"}
ROUTES: list[tuple[str, str, dict[str, str]]] = [
    ("POST", ASK, KEY),
    ("GET", LATEST, {}),
    ("GET", ONE, {}),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "path", "headers"), ROUTES)
async def test_only_a_signed_in_nurse_may_ask(
    app: FastAPI, method: str, path: str, headers: dict[str, str]
) -> None:
    async with client_for(app) as visitor, client_for(app) as admin:
        signed_out = await visitor.request(method, path, headers=headers)
        assert (signed_out.status_code, signed_out.json()["code"]) == (401, "not_signed_in")
        await sign_in(admin, ADMIN)
        refused = await admin.request(method, path, headers=headers)
        assert (refused.status_code, refused.json()["code"]) == (403, "forbidden")


@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "path", "headers"), ROUTES[:2])
async def test_another_facilitys_patient_is_404(
    client: httpx.AsyncClient, method: str, path: str, headers: dict[str, str]
) -> None:
    await sign_in(client, US_STAFF)
    response = await client.request(method, path, headers=headers)
    assert (response.status_code, response.json()["code"]) == (404, "not_found")


@pytest.mark.asyncio
async def test_asking_needs_an_idempotency_key_and_the_csrf_token(
    client: httpx.AsyncClient,
) -> None:
    await sign_in(client, PH_STAFF)
    without = await client.post(ASK)
    assert (without.status_code, without.json()["code"]) == (428, "precondition_required")
    long = await client.post(ASK, headers={"Idempotency-Key": "k" * 201})
    assert long.status_code == 422
    assert long.json()["errors"] == [{"field": "header.Idempotency-Key", "message": "too long"}]
    del client.headers["X-CSRF-Token"]
    forged = await client.post(ASK, headers=KEY)
    assert (forged.status_code, forged.json()["code"]) == (403, "csrf_failed")


async def seed_note(client: httpx.AsyncClient, key: str = "note-1") -> None:
    """The shift's rough note, so a handoff has something to be written from."""
    response = await post_note(client, PH_CASE.patient_id, NOTE_TEXT, key)
    assert response.status_code == 202, response.text


async def audit_rows(app: FastAPI, kind: str, subject: UUID) -> int:
    async with app.state.engine.connect() as conn:
        count = await conn.scalar(
            select(func.count())
            .select_from(tables.audit_event)
            .where(tables.audit_event.c.kind == kind, tables.audit_event.c.subject_id == subject)
        )
    return count or 0


async def handoff_rows(app: FastAPI) -> int:
    async with app.state.engine.connect() as conn:
        count = await conn.scalar(select(func.count()).select_from(tables.handoff))
    return count or 0


@pytest.mark.asyncio
async def test_a_shift_with_no_notes_is_409(client: httpx.AsyncClient, app: FastAPI) -> None:
    await sign_in(client, PH_STAFF)
    response = await client.post(ASK, headers=KEY)
    assert (response.status_code, response.json()["code"]) == (409, "no_shift_notes")
    assert await handoff_rows(app) == 0


@pytest.mark.asyncio
async def test_the_other_sides_notes_do_not_count_toward_a_handoff(
    client: httpx.AsyncClient, app: FastAPI
) -> None:
    invited = await add_invited_nurse(app, "ph-demo")
    async with client_for(app) as other:
        await sign_in(other, invited)
        await seed_note(other)  # a note of the invited side on the same encounter and shift
    await sign_in(client, PH_STAFF)
    response = await client.post(ASK, headers=KEY)
    assert (response.status_code, response.json()["code"]) == (409, "no_shift_notes")
    assert await handoff_rows(app) == 0


@pytest.mark.asyncio
async def test_asking_answers_202_with_a_location_and_an_unsigned_draft(
    client: httpx.AsyncClient,
) -> None:
    await sign_in(client, PH_STAFF)
    await seed_note(client)
    response = await client.post(ASK, headers=KEY)
    body = response.json()
    assert response.status_code == 202, body
    assert response.headers["Location"] == f"/api/v1/handoffs/{body['id']}"
    assert (body["kind"], body["status"], body["draft"]) == ("unsigned_draft", "queued", None)
    assert body["patient"]["id"] == str(PH_CASE.patient_id)


@pytest.mark.asyncio
async def test_handoffs_count_toward_the_daily_cap(database_url: str, clock: MutableClock) -> None:
    async with handoff_app(database_url, clock, ai_daily_drafts_per_user=1) as app:
        nurse = await add_invited_nurse(app, "ph-demo")
        async with client_for(app) as http:
            await sign_in(http, nurse)
            await seed_note(http)  # the rough note is the one draft the cap allows
            response = await http.post(ASK, headers=KEY)
            assert (response.status_code, response.json()["code"]) == (429, "daily_draft_limit")
            assert await handoff_rows(app) == 0


@pytest.mark.asyncio
async def test_the_same_key_twice_is_one_handoff(
    client: httpx.AsyncClient, app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[UUID] = []

    async def enqueue(job_id: UUID, kind: object = None) -> None:
        del kind
        sent.append(job_id)

    monkeypatch.setattr(app.state.queue, "enqueue", enqueue)
    await sign_in(client, PH_STAFF)
    await seed_note(client)
    sent.clear()
    first = await client.post(ASK, headers=KEY)
    second = await client.post(ASK, headers=KEY)
    assert (first.status_code, second.status_code) == (202, 202)
    assert first.json()["id"] == second.json()["id"]
    assert await handoff_rows(app) == 1
    # Still queued, so a repeat sends the message again: harmless, one worker wins the claim.
    assert sent == [UUID(first.json()["id"])] * 2


@pytest.mark.asyncio
async def test_the_same_key_after_it_started_sends_nothing_more(
    client: httpx.AsyncClient, app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[UUID] = []

    async def enqueue(job_id: UUID, kind: object = None) -> None:
        del kind
        sent.append(job_id)

    monkeypatch.setattr(app.state.queue, "enqueue", enqueue)
    await sign_in(client, PH_STAFF)
    await seed_note(client)
    first = await client.post(ASK, headers=KEY)
    async with app.state.engine.begin() as conn:
        await conn.execute(tables.handoff.update().values(status=JobStatus.RUNNING.value))
    sent.clear()
    again = await client.post(ASK, headers=KEY)
    assert (again.status_code, again.json()["id"]) == (202, first.json()["id"])
    assert sent == []


@pytest.mark.asyncio
async def test_the_same_key_for_another_patient_is_422(
    client: httpx.AsyncClient, app: FastAPI
) -> None:
    await sign_in(client, PH_STAFF)
    await seed_note(client)
    assert (await client.post(ASK, headers=KEY)).status_code == 202
    other = next(
        p for p in await app.state.patients.list_patients("ph-demo") if p.id != PH_CASE.patient_id
    )
    await post_note(client, other.id, NOTE_TEXT, "note-2")
    response = await client.post(f"/api/v1/patients/{other.id}/handoffs", headers=KEY)
    assert (response.status_code, response.json()["code"]) == (422, "idempotency_key_reused")


@pytest.mark.asyncio
async def test_a_persona_is_always_packed_whatever_the_setting_says(
    database_url: str, clock: MutableClock
) -> None:
    async with handoff_app(database_url, clock, handoff_mode="agent") as app:
        async with client_for(app) as http:
            await sign_in(http, PH_STAFF)
            await seed_note(http)
            persona = await http.post(ASK, headers=KEY)
        invited = await add_invited_nurse(app, "ph-demo")
        async with client_for(app) as http:
            await sign_in(http, invited)
            await seed_note(http)
            other = await http.post(ASK, headers=KEY)
    assert persona.json()["mode"] == HandoffMode.PACKED.value
    assert other.json()["mode"] == HandoffMode.AGENT.value


@pytest.mark.asyncio
async def test_latest_is_404_before_any_handoff_and_of_the_other_side(
    database_url: str, clock: MutableClock
) -> None:
    async with handoff_app(database_url, clock) as app:
        async with client_for(app) as persona:
            await sign_in(persona, PH_STAFF)
            none_yet = await persona.get(LATEST)
            assert (none_yet.status_code, none_yet.json()["code"]) == (404, "not_found")
            await seed_note(persona)
            asked = await persona.post(ASK, headers=KEY)
            assert (await persona.get(LATEST)).json()["id"] == asked.json()["id"]
        invited = await add_invited_nurse(app, "ph-demo")
        async with client_for(app) as other:
            await sign_in(other, invited)
            assert (await other.get(LATEST)).status_code == 404  # not the persona's handoff


@pytest.mark.asyncio
async def test_another_facilitys_handoff_is_404(client: httpx.AsyncClient, app: FastAPI) -> None:
    await sign_in(client, PH_STAFF)
    await seed_note(client)
    asked = (await client.post(ASK, headers=KEY)).json()
    async with client_for(app) as american:
        await sign_in(american, US_STAFF)
        by_id = await american.get(f"/api/v1/handoffs/{asked['id']}")
        assert (by_id.status_code, by_id.json()["code"]) == (404, "not_found")
        latest = await american.get(LATEST)
        assert (latest.status_code, latest.json()["code"]) == (404, "not_found")
        assert (await american.get(f"/api/v1/handoffs/{uuid4()}")).status_code == 404


@pytest.mark.asyncio
async def test_the_answer_says_unsigned_draft(client: httpx.AsyncClient) -> None:
    await sign_in(client, PH_STAFF)
    await seed_note(client)
    posted = await client.post(ASK, headers=KEY)
    by_id = await client.get(f"/api/v1/handoffs/{posted.json()['id']}")
    latest = await client.get(LATEST)
    assert [r.status_code for r in (posted, by_id, latest)] == [202, 200, 200]
    assert [r.json()["kind"] for r in (posted, by_id, latest)] == ["unsigned_draft"] * 3


@pytest.mark.asyncio
async def test_a_stuck_queued_handoff_is_sent_again_by_a_poll(
    client: httpx.AsyncClient, app: FastAPI, clock: MutableClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[tuple[UUID, object]] = []

    async def enqueue(job_id: UUID, kind: object = None) -> None:
        sent.append((job_id, kind))

    monkeypatch.setattr(app.state.queue, "enqueue", enqueue)
    await sign_in(client, PH_STAFF)
    await seed_note(client)
    asked = (await client.post(ASK, headers=KEY)).json()
    sent.clear()
    clock.advance(timedelta(minutes=5))
    async with app.state.engine.begin() as conn:  # the session must not have idled out
        await conn.execute(tables.session.update().values(last_active_at=clock.now()))
    polled = await client.get(f"/api/v1/handoffs/{asked['id']}")
    assert polled.status_code == 200
    assert sent == [(UUID(asked["id"]), JobKind.HANDOFF)]
    await client.get(LATEST)  # marked sent a moment ago: not again this minute
    assert len(sent) == 1


@pytest.mark.asyncio
async def test_a_failed_resend_never_fails_the_poll(
    client: httpx.AsyncClient,
    app: FastAPI,
    clock: MutableClock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)

    broken = False

    async def enqueue(job_id: UUID, kind: object = None) -> None:
        del job_id, kind
        if broken:  # the first send is lost, so the handoff stays queued
            raise RuntimeError("zebracanary-queue-text")

    monkeypatch.setattr(app.state.queue, "enqueue", enqueue)
    await sign_in(client, PH_STAFF)
    await seed_note(client)
    asked = (await client.post(ASK, headers=KEY)).json()
    broken = True
    clock.advance(timedelta(minutes=5))
    async with app.state.engine.begin() as conn:
        await conn.execute(tables.session.update().values(last_active_at=clock.now()))
    polled = await client.get(f"/api/v1/handoffs/{asked['id']}")
    assert polled.status_code == 200
    assert "handoff resend failed" in caplog.text
    assert "RuntimeError" in caplog.text
    assert "zebracanary-queue-text" not in caplog.text
    assert f"'job_id': '{asked['id']}'" in caplog.text  # the id key the log allows


@pytest.mark.asyncio
async def test_viewing_and_drafting_a_handoff_are_logged(
    database_url: str, clock: MutableClock
) -> None:
    models = ModelSpy([answer_turn()])
    async with handoff_app(database_url, clock, models=models, toolboxes=ToolboxSpy()) as app:
        async with client_for(app) as http:
            await sign_in(http, PH_STAFF)
            await seed_note(http)
            asked = (await http.post(ASK, headers=KEY)).json()
            await drain(app)  # the in-process worker finishes the handoff
            first = await http.get(f"/api/v1/handoffs/{asked['id']}")
            second = await http.get(LATEST)
        handoff_id = UUID(asked["id"])
        assert first.json()["status"] == "succeeded", first.json()
        assert [line["id"] for line in first.json()["draft"]["lines"]] == ["S1"]
        assert second.json()["id"] == asked["id"]
        assert await audit_rows(app, "handoff_drafted", handoff_id) == 1
        assert await audit_rows(app, "handoff_viewed", handoff_id) == 1  # once per 15 minutes


@pytest.mark.asyncio
async def test_a_poll_with_no_draft_yet_is_no_view_and_the_first_read_of_the_draft_is(
    database_url: str, clock: MutableClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A poll logged as a view would start the 15 minutes, and the read that shows the draft
    would leave no row."""
    models = ModelSpy([answer_turn()])
    async with handoff_app(database_url, clock, models=models, toolboxes=ToolboxSpy()) as app:
        async with client_for(app) as http:
            await sign_in(http, PH_STAFF)
            await seed_note(http)
            await drain(app)

            async def hold(job_id: UUID, kind: object = None) -> None:
                del job_id, kind  # no worker takes it up yet

            with monkeypatch.context() as held:
                held.setattr(app.state.queue, "enqueue", hold)
                asked = (await http.post(ASK, headers=KEY)).json()
                handoff_id = UUID(asked["id"])
                for path in (f"/api/v1/handoffs/{handoff_id}", LATEST):
                    polled = await http.get(path)
                    assert (polled.status_code, polled.json()["draft"]) == (200, None)
                assert await audit_rows(app, "handoff_viewed", handoff_id) == 0
            await app.state.queue.enqueue(handoff_id, JobKind.HANDOFF)
            await drain(app)
            read = await http.get(f"/api/v1/handoffs/{handoff_id}")
        assert read.json()["draft"] is not None
        assert await audit_rows(app, "handoff_viewed", handoff_id) == 1


@pytest.mark.asyncio
async def test_asking_again_for_a_drafted_handoff_is_logged_as_a_view(
    database_url: str, clock: MutableClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The repeat answers with the draft, as reading it does."""
    models = ModelSpy([answer_turn()])
    async with handoff_app(database_url, clock, models=models, toolboxes=ToolboxSpy()) as app:
        async with client_for(app) as http:
            await sign_in(http, PH_STAFF)
            await seed_note(http)
            await drain(app)

            async def hold(job_id: UUID, kind: object = None) -> None:
                del job_id, kind  # no worker takes it up yet

            with monkeypatch.context() as held:
                held.setattr(app.state.queue, "enqueue", hold)
                asked = (await http.post(ASK, headers=KEY)).json()
                handoff_id = UUID(asked["id"])
                await http.post(ASK, headers=KEY)  # no draft yet: nothing of the chart to see
                assert await audit_rows(app, "handoff_viewed", handoff_id) == 0
            await app.state.queue.enqueue(handoff_id, JobKind.HANDOFF)
            await drain(app)
            again = await http.post(ASK, headers=KEY)
        assert (again.json()["id"], again.json()["status"]) == (asked["id"], "succeeded")
        assert again.json()["draft"] is not None
        assert await audit_rows(app, "handoff_viewed", handoff_id) == 1


@pytest.mark.asyncio
async def test_the_other_sides_handoff_is_404(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch, clock: MutableClock
) -> None:
    sent: list[UUID] = []

    async def enqueue(job_id: UUID, kind: object = None) -> None:
        del kind
        sent.append(job_id)

    monkeypatch.setattr(app.state.queue, "enqueue", enqueue)
    invited = await add_invited_nurse(app, "ph-demo")
    async with client_for(app) as persona, client_for(app) as other:
        await sign_in(persona, PH_STAFF)
        await sign_in(other, invited)
        await seed_note(persona)
        await seed_note(other, "note-2")
        theirs = (await persona.post(ASK, headers=KEY)).json()["id"]
        mine = (await other.post(ASK, headers=KEY)).json()["id"]
        sent.clear()
        clock.advance(timedelta(minutes=5))  # both are due to be sent again, if a poll may
        async with app.state.engine.begin() as conn:
            await conn.execute(tables.session.update().values(last_active_at=clock.now()))
        seen_by_invited = await other.get(f"/api/v1/handoffs/{theirs}")
        seen_by_persona = await persona.get(f"/api/v1/handoffs/{mine}")
        missing = await other.get(f"/api/v1/handoffs/{uuid4()}")
    for refused in (seen_by_invited, seen_by_persona):
        assert (refused.status_code, refused.json()["code"]) == (404, "not_found")
        assert refused.json() == missing.json()  # no different from a handoff that isn't there
    assert sent == []
    assert await audit_rows(app, "handoff_viewed", UUID(theirs)) == 0
    assert await audit_rows(app, "handoff_viewed", UUID(mine)) == 0
