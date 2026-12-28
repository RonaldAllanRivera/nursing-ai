import json
from typing import Any
from uuid import UUID

import structlog
from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse
from nursing_core.domain.jobs import JobKind
from nursing_core.storage.audit import parse_expect

from nursing_api.ops import TASKS, Ops
from nursing_api.problems import not_built
from nursing_api.worker import DraftWorker, HandoffWorker

log = structlog.get_logger("nursing_api.events")

# Registered only when APP_ROLE is worker (SQS records) or ops (one of TASKS), and
# never in openapi.json: the Lambda Web Adapter posts each event here.
router = APIRouter(include_in_schema=False)


def _jobs(payload: object) -> list[tuple[UUID, JobKind]]:
    """The jobs in an SQS batch. A record is `{"job_id": <uuid>, "kind": "note" | "handoff"}`; one
    with no kind was sent before handoffs existed, so it is a note job. A record that is anything
    else (an unknown kind too) is logged (its class only, never its body) and left out: SQS must
    not deliver it again."""
    batch: Any = payload
    jobs: list[tuple[UUID, JobKind]] = []
    try:
        records: list[Any] = list(batch["Records"])
    except (KeyError, TypeError, ValueError) as error:
        log.warning("queue batch dropped", error_class=type(error).__name__)
        return jobs
    for record in records:
        try:
            body: Any = json.loads(record["body"])
            jobs.append((UUID(body["job_id"]), JobKind(body.get("kind", JobKind.NOTE.value))))
        except (KeyError, TypeError, ValueError, AttributeError) as error:
            log.warning("queue record dropped", error_class=type(error).__name__)
    return jobs


async def _ops_answer(request: Request) -> Response:
    """Run the ops task in the body: 200 when it worked, 500 when it didn't, 400 for any other.

    `verify-audit-chain` also takes `"expect": "SEQ:HASH"`, a row noted outside the database; one
    that doesn't read as that is a 400, never a check that quietly leaves it out."""
    body: Any = None
    try:
        body = await request.json()
        task = body["task"]
    except (ValueError, KeyError, TypeError):
        task = None
    if not isinstance(task, str) or task not in TASKS:
        log.warning("ops task unknown")
        return JSONResponse({"task": "unknown", "ok": False, "failed": []}, status_code=400)
    ops: Ops = request.app.state.ops
    expect: tuple[int, str] | None = None
    if task == "verify-audit-chain" and "expect" in body:
        try:
            expect = parse_expect(body["expect"])
        except (ValueError, TypeError):  # not text, or not SEQ:HASH: never logged as it came
            log.warning("ops task refused", task=task)
            return JSONResponse({"task": task, "ok": False, "failed": ["expect"]}, status_code=400)
    result = await ops.run(task, expect=expect)
    status = 400 if result.refused else 200 if result.ok else 500
    answer: dict[str, Any] = {"task": result.task, "ok": result.ok, "failed": result.failed}
    if task == "smoke":
        # What the smoke read, so the deploy can print it: other tasks' answers stay as they were.
        answer["extensions"] = result.extensions
        answer["glossary_rows"] = result.glossary_rows
    if task == "verify-audit-chain":
        # The last row is worth a copy outside the database: the next check can expect it.
        answer["audit_rows"] = result.audit_rows
        answer["audit_last"] = result.audit_last
        answer["audit_broken_at"] = result.audit_broken_at
    return JSONResponse(answer, status_code=status)


async def _worker_answer(request: Request) -> Response:
    try:
        payload: object = await request.json()
    except ValueError as error:
        log.warning("queue batch dropped", error_class=type(error).__name__)
        return Response(status_code=200)
    worker: DraftWorker = request.app.state.worker
    handoff_worker: HandoffWorker = request.app.state.handoff_worker
    for job_id, kind in _jobs(payload):
        # `run` fails a job it can't finish. What escapes (the database still asleep after the
        # worker's attempts) answers 5xx, so SQS delivers the message again later.
        match kind:
            case JobKind.NOTE:
                await worker.run(job_id)
            case JobKind.HANDOFF:
                await handoff_worker.run(job_id)
    return Response(status_code=200)


@router.post("/events")
async def handle_events(request: Request) -> Response:
    # Each role is routed by name; any other answers 501 and runs nothing.
    match request.app.state.settings.app_role:
        case "ops":
            return await _ops_answer(request)
        case "worker":
            return await _worker_answer(request)
        case _:
            return not_built()
