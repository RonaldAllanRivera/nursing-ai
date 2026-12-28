"""POST /events: the worker's SQS records. A bad record is dropped; a failed job is still 200."""

import json
import logging
from datetime import timedelta
from typing import Any, Literal
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI
from nursing_api.app import create_app
from nursing_api.ops import OpsResult
from nursing_api.routes import events
from nursing_api.settings import Settings
from nursing_core.demo import load_demo_cases
from nursing_core.domain.audit import AuditKind, AuditSource, NewAuditEvent
from nursing_core.domain.errors import DatabaseWaking
from nursing_core.domain.jobs import JobFailure, JobStatus
from nursing_core.storage import tables
from sqlalchemy import func, select

from .helpers import PH_STAFF, MutableClock, client_for, running_app

UNUSED = "postgresql+asyncpg://unused@localhost/unused"
PH_CASE = next(case for case in load_demo_cases() if case.facility_key == "ph-demo")


def records(*bodies: str) -> dict[str, Any]:
    return {"Records": [{"messageId": str(uuid4()), "body": body} for body in bodies]}


def message(job_id: UUID) -> str:
    return json.dumps({"job_id": str(job_id)})


async def add_job(app: FastAPI, key: str = "key-1") -> UUID:
    record = await app.state.patients.get_patient(PH_CASE.patient_id)
    rough = PH_CASE.rough_note.model_copy(
        update={"id": uuid4(), "author_id": PH_STAFF, "encounter_id": record.encounter_id}
    )
    _, job = await app.state.notes.add_rough_note(rough, key, "a" * 64)
    return job.id


def kinded(job_id: UUID, kind: str) -> str:
    return json.dumps({"job_id": str(job_id), "kind": kind})


async def count(app: FastAPI, table: Any) -> int:
    async with app.state.engine.connect() as conn:
        return await conn.scalar(select(func.count()).select_from(table)) or 0


@pytest.mark.asyncio
@pytest.mark.parametrize(("role", "present"), [("api", False), ("worker", True), ("ops", True)])
async def test_events_route_exists_only_for_worker_and_ops(
    role: Literal["api", "worker", "ops"], present: bool
) -> None:
    app = create_app(Settings(database_url=UNUSED, app_role=role))
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        status = (await client.post("/events", json={})).status_code
    assert (status != 404) is present


@pytest.mark.asyncio
async def test_redelivered_message_after_success_is_a_no_op(
    database_url: str, clock: MutableClock
) -> None:
    async with running_app(database_url, clock, app_role="worker") as app:
        job_id = await add_job(app)
        async with client_for(app) as client:
            first = await client.post("/events", json=records(message(job_id)))
            second = await client.post("/events", json=records(message(job_id)))
        job = await app.state.notes.get_job(job_id)
        assert (first.status_code, second.status_code) == (200, 200)
        assert job.status is JobStatus.SUCCEEDED
        assert await count(app, tables.note) == 1
        assert (await app.state.usage.month_total(clock.now()))[1] == 1


@pytest.mark.asyncio
async def test_malformed_record_is_dropped_not_retried(
    database_url: str, clock: MutableClock
) -> None:
    async with running_app(database_url, clock, app_role="worker") as app:
        job_id = await add_job(app)
        batch = records("not json", json.dumps({"job_id": "nope"}), "[]", message(job_id))
        async with client_for(app) as client:
            response = await client.post("/events", json=batch)
        assert response.status_code == 200
        assert (await app.state.notes.get_job(job_id)).status is JobStatus.SUCCEEDED


@pytest.mark.asyncio
async def test_an_old_queue_message_is_a_note_job(database_url: str, clock: MutableClock) -> None:
    # A message sent before handoffs existed has no kind: it must run the note worker.
    async with running_app(database_url, clock, app_role="worker") as app:
        app.state.worker.run = AsyncMock()
        app.state.handoff_worker.run = AsyncMock()
        job_id = uuid4()
        async with client_for(app) as client:
            response = await client.post("/events", json=records(message(job_id)))
    assert response.status_code == 200
    app.state.worker.run.assert_awaited_once_with(job_id)
    app.state.handoff_worker.run.assert_not_awaited()


@pytest.mark.asyncio
async def test_each_kind_goes_to_its_own_worker(database_url: str, clock: MutableClock) -> None:
    async with running_app(database_url, clock, app_role="worker") as app:
        app.state.worker.run = AsyncMock()
        app.state.handoff_worker.run = AsyncMock()
        note_id, handoff_id = uuid4(), uuid4()
        batch = records(kinded(note_id, "note"), kinded(handoff_id, "handoff"))
        async with client_for(app) as client:
            response = await client.post("/events", json=batch)
    assert response.status_code == 200
    app.state.worker.run.assert_awaited_once_with(note_id)
    app.state.handoff_worker.run.assert_awaited_once_with(handoff_id)


@pytest.mark.asyncio
async def test_a_record_of_an_unknown_kind_is_dropped_and_logged_by_class(
    database_url: str, clock: MutableClock, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    async with running_app(database_url, clock, app_role="worker") as app:
        app.state.worker.run = AsyncMock()
        app.state.handoff_worker.run = AsyncMock()
        kept = uuid4()
        batch = records(kinded(uuid4(), "zebracanary-kind"), kinded(kept, "note"))
        async with client_for(app) as client:
            response = await client.post("/events", json=batch)
    assert response.status_code == 200
    app.state.worker.run.assert_awaited_once_with(kept)
    app.state.handoff_worker.run.assert_not_awaited()
    assert "queue record dropped" in caplog.text
    assert "zebracanary-kind" not in caplog.text


@pytest.mark.asyncio
async def test_a_failed_job_still_answers_200(database_url: str, clock: MutableClock) -> None:
    async with running_app(database_url, clock, app_role="worker") as app:
        job_id = await add_job(app)
        async with app.state.engine.begin() as conn:
            await conn.execute(
                tables.draft_job.update()
                .where(tables.draft_job.c.id == job_id)
                .values(attempts=3, status="running", claimed_at=clock.now() - timedelta(hours=1))
            )
        async with client_for(app) as client:
            response = await client.post("/events", json=records(message(job_id)))
        job = await app.state.notes.get_job(job_id)
    assert response.status_code == 200
    assert (job.status, job.failure) == (JobStatus.FAILED, JobFailure.PROVIDER_ERROR)


@pytest.mark.asyncio
async def test_a_database_that_stays_asleep_answers_503_so_sqs_redelivers(
    database_url: str, clock: MutableClock
) -> None:
    async with running_app(database_url, clock, app_role="worker") as app:
        app.state.worker.run = AsyncMock(side_effect=DatabaseWaking("waking"))
        async with client_for(app) as client:
            response = await client.post("/events", json=records(message(uuid4())))
    assert response.status_code == 503


@pytest.mark.asyncio
async def test_a_job_whose_outcome_cannot_be_recorded_answers_5xx(
    database_url: str, clock: MutableClock
) -> None:
    async with running_app(database_url, clock, app_role="worker") as app:
        job_id = await add_job(app)
        app.state.notes.complete_job = AsyncMock(side_effect=OSError("db down"))
        app.state.notes.fail_job = AsyncMock(side_effect=OSError("db down"))
        async with client_for(app) as client:
            response = await client.post("/events", json=records(message(job_id)))
    assert response.status_code >= 500


class FakeOps:
    def __init__(self) -> None:
        self.tasks: list[str] = []
        self.expected: list[tuple[int, str] | None] = []

    async def run(self, task: str, *, expect: tuple[int, str] | None = None) -> OpsResult:
        self.tasks.append(task)
        self.expected.append(expect)
        failed = ["sqs"] if task == "smoke" else []
        return OpsResult(task=task, ok=not failed, failed=failed)


@pytest.mark.asyncio
async def test_unknown_ops_task_is_400() -> None:
    settings = Settings(database_url=UNUSED, app_role="ops")
    app = create_app(settings)
    app.state.settings = settings  # no lifespan runs here
    app.state.ops = FakeOps()
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        unknown = await client.post("/events", json={"task": "drop-everything"})
        garbage = await client.post("/events", content=b"not json")
        missing = await client.post("/events", json={})
    assert [r.status_code for r in (unknown, garbage, missing)] == [400, 400, 400]
    assert unknown.json() == {"task": "unknown", "ok": False, "failed": []}
    assert app.state.ops.tasks == []


@pytest.mark.asyncio
async def test_ops_answer_is_the_task_ok_and_failed_names_with_500_when_not_ok() -> None:
    settings = Settings(database_url=UNUSED, app_role="ops")
    app = create_app(settings)
    app.state.settings = settings  # no lifespan runs here
    app.state.ops = FakeOps()
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        migrate = await client.post("/events", json={"task": "migrate"})
        smoke = await client.post("/events", json={"task": "smoke"})
    assert (migrate.status_code, migrate.json()) == (
        200,
        {"task": "migrate", "ok": True, "failed": []},
    )
    assert smoke.status_code == 500
    assert {k: smoke.json()[k] for k in ("task", "ok", "failed")} == {
        "task": "smoke",
        "ok": False,
        "failed": ["sqs"],
    }


@pytest.mark.asyncio
async def test_smoke_answer_also_carries_what_it_read_and_other_tasks_do_not() -> None:
    class ReadingOps(FakeOps):
        async def run(self, task: str, *, expect: tuple[int, str] | None = None) -> OpsResult:
            return OpsResult(
                task=task,
                ok=True,
                extensions={"vector": "0.8.0", "pg_trgm": "1.6"},
                glossary_rows=412,
            )

    settings = Settings(database_url=UNUSED, app_role="ops")
    app = create_app(settings)
    app.state.settings = settings  # no lifespan runs here
    app.state.ops = ReadingOps()
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        smoke = await client.post("/events", json={"task": "smoke"})
        seed = await client.post("/events", json={"task": "seed-demo"})
    assert smoke.status_code == 200
    assert smoke.json() == {
        "task": "smoke",
        "ok": True,
        "failed": [],
        "extensions": {"vector": "0.8.0", "pg_trgm": "1.6"},
        "glossary_rows": 412,
    }
    assert seed.json() == {"task": "seed-demo", "ok": True, "failed": []}


@pytest.mark.asyncio
async def test_a_failed_smoke_still_says_what_it_read_and_null_when_it_read_nothing() -> None:
    settings = Settings(database_url=UNUSED, app_role="ops")
    app = create_app(settings)
    app.state.settings = settings  # no lifespan runs here
    app.state.ops = FakeOps()  # its smoke fails with nothing read
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        smoke = await client.post("/events", json={"task": "smoke"})
    assert smoke.status_code == 500
    assert smoke.json() == {
        "task": "smoke",
        "ok": False,
        "failed": ["sqs"],
        "extensions": {},
        "glossary_rows": None,
    }


@pytest.mark.asyncio
async def test_the_chain_check_answers_what_it_read_and_takes_a_noted_row(
    database_url: str, clock: MutableClock
) -> None:
    ask = {"task": "verify-audit-chain"}
    async with running_app(database_url, clock, app_role="ops") as app:
        for _ in range(2):
            await app.state.audit.record(
                NewAuditEvent(
                    kind=AuditKind.HANDOFF_VIEWED, source=AuditSource.SYSTEM, actor_id=None
                )
            )
        async with client_for(app) as client:
            whole = await client.post("/events", json=ask)
            last = whole.json()["audit_last"]
            known = await client.post("/events", json={**ask, "expect": last})
            cut = await client.post("/events", json={**ask, "expect": f"3:{'a' * 64}"})
    assert whole.status_code == 200
    assert whole.json() == {
        "task": "verify-audit-chain",
        "ok": True,
        "failed": [],
        "audit_rows": 2,
        "audit_last": last,
        "audit_broken_at": None,
    }
    assert last.startswith("2:")
    assert (known.status_code, known.json()) == (200, whole.json())
    # Rows cut from the end leave no break: only the noted row shows that row 3 is missing.
    assert (cut.status_code, cut.json()["audit_broken_at"]) == (500, 3)
    assert cut.json()["failed"] == ["audit_chain"]


@pytest.mark.asyncio
@pytest.mark.parametrize("expect", ["3", "x:y", f"-1:{'a' * 64}", 7, ["1"], {}, "", None])
async def test_a_noted_row_that_is_not_seq_and_hash_is_400_and_runs_nothing(
    expect: object, caplog: pytest.LogCaptureFixture
) -> None:
    settings = Settings(database_url=UNUSED, app_role="ops")
    app = create_app(settings)
    app.state.settings = settings  # no lifespan runs here
    app.state.ops = FakeOps()
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        bad = await client.post("/events", json={"task": "verify-audit-chain", "expect": expect})
        other = await client.post("/events", json={"task": "migrate", "expect": expect})
    assert (bad.status_code, bad.json()) == (
        400,
        {"task": "verify-audit-chain", "ok": False, "failed": ["expect"]},
    )
    assert "ops task refused" in caplog.text
    # Only the chain check has a noted row: another task never looks at the word.
    assert other.status_code == 200
    assert (app.state.ops.tasks, app.state.ops.expected) == (["migrate"], [None])


@pytest.mark.asyncio
async def test_events_route_is_closed_for_any_role_but_worker_and_ops() -> None:
    """Even if the router were registered on an API app, nothing runs a job or a task."""
    settings = Settings(database_url=UNUSED, app_role="api")
    app = create_app(settings)
    app.include_router(events.router)
    app.state.settings = settings
    app.state.worker = AsyncMock()
    app.state.ops = AsyncMock()
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        answers = [
            await client.post("/events", json=records(message(uuid4()))),
            await client.post("/events", json={"task": "migrate"}),
        ]
    assert [a.status_code for a in answers] == [501, 501]
    app.state.worker.run.assert_not_called()
    app.state.ops.run.assert_not_called()
