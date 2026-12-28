import os
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from uuid import UUID

from fastapi import FastAPI
from nursing_core.clock import SystemClock
from nursing_core.db import create_engine
from nursing_core.domain.jobs import JobKind
from nursing_core.ports import Clock
from nursing_core.storage.audit import PgAuditLog
from nursing_core.storage.handoffs import PgHandoffRepository
from nursing_core.storage.repositories import (
    PgFacilityRepository,
    PgNoteRepository,
    PgPatientRepository,
    PgSessionRepository,
    PgUsageRepository,
    PgUserRepository,
)

from nursing_api.auth import build_google
from nursing_api.auth.oidc import GoogleOidc
from nursing_api.aws.metrics import emit_ai_spend
from nursing_api.aws.ssm import load_ssm_settings
from nursing_api.health import router as health_router
from nursing_api.logging import RequestLogMiddleware, configure_logging
from nursing_api.ops import Ops
from nursing_api.problems import install_problems
from nursing_api.providers import (
    AgentModelFor,
    ProviderFor,
    check_live_settings,
    handoff_model_factory,
    provider_factory,
)
from nursing_api.queue import build_queue
from nursing_api.routes import (
    auth,
    events,
    facility,
    handoffs,
    jobs,
    notes,
    options,
    patients,
    rough_notes,
    session,
    test_session,
    users,
)
from nursing_api.settings import Settings
from nursing_api.worker import (
    DraftWorker,
    HandoffWorker,
    ToolboxFactory,
    chart_toolboxes,
    glossary_setup,
)


async def _never_drafts(job_id: UUID) -> None:
    """The queue's `run` for a role that enqueues or idles but never drafts here."""
    raise RuntimeError("this role does not draft")


def create_app(
    settings: Settings | None = None,
    *,
    clock: Clock | None = None,
    provider_for: ProviderFor | None = None,
    google: GoogleOidc | None = None,
    agent_model_for: AgentModelFor | None = None,
    toolbox_for: ToolboxFactory | None = None,
) -> FastAPI:
    """Builds the app. Tests pass their own settings, a clock they can move, a function from a
    patient to an AI provider (and one to an agent model for handoffs), the chart tools a handoff
    reads with and a Google client (so nothing reaches the network).

    Without settings it reads them from the environment and SSM.

    Raises ValueError in live mode without a monthly cap or an API key.
    """
    if settings is None:
        # At cold start the secrets and the site address come from SSM, over the environment.
        from_ssm = {name.lower(): value for name, value in load_ssm_settings(os.environ).items()}
        settings = Settings(**from_ssm)  # pyright: ignore[reportCallIssue, reportArgumentType]
    resolved = settings
    the_clock: Clock = clock if clock is not None else SystemClock()
    configure_logging()
    # Only a role that drafts here (the worker, or an API on the in-process queue) calls the
    # model: the others never need the key, so live mode must not stop them starting.
    drafts = resolved.app_role == "worker" or (
        resolved.app_role == "api" and not resolved.draft_queue_url
    )
    if drafts:
        # Fails here, before serving, when live mode has no cap or key.
        check_live_settings(resolved)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
        engine = create_engine(
            resolved.database_url,
            null_pool=resolved.db_pool == "null",
            connect_timeout_s=resolved.db_connect_timeout_s,
        )
        app.state.settings = resolved
        app.state.clock = the_clock
        app.state.engine = engine
        app.state.audit = PgAuditLog(engine, the_clock)
        app.state.users = PgUserRepository(engine)
        app.state.sessions = PgSessionRepository(engine)
        app.state.usage = PgUsageRepository(engine)
        app.state.facilities = PgFacilityRepository(engine, the_clock)
        app.state.patients = PgPatientRepository(engine, the_clock)
        app.state.notes = PgNoteRepository(engine, the_clock)
        app.state.handoffs = PgHandoffRepository(engine, the_clock)
        runs: dict[JobKind, Callable[[UUID], Awaitable[None]]] = {
            JobKind.NOTE: _never_drafts,
            JobKind.HANDOFF: _never_drafts,
        }
        if drafts:
            worker = DraftWorker(
                app.state.notes,
                app.state.patients,
                app.state.usage,
                the_clock,
                provider_factory(resolved, app.state.usage, the_clock, provider_for),
                emit_ai_spend if resolved.app_role == "worker" else None,
                # None while GLOSSARY_MODE is off; retrieved mode without the model stops startup.
                glossary=glossary_setup(resolved, engine),
            )
            app.state.worker = worker
            runs[JobKind.NOTE] = worker.run
            handoff_worker = HandoffWorker(
                app.state.handoffs,
                app.state.patients,
                app.state.users,
                the_clock,
                handoff_model_factory(resolved, app.state.usage, the_clock, agent_model_for),
                toolbox_for or chart_toolboxes(engine, app.state.audit, the_clock),
                emit_ai_spend if resolved.app_role == "worker" else None,
            )
            app.state.handoff_worker = handoff_worker
            runs[JobKind.HANDOFF] = handoff_worker.run
        app.state.ops = Ops(resolved, engine, the_clock)
        queue = build_queue(resolved, runs, app.state.notes, app.state.handoffs)
        app.state.queue = queue
        try:
            await queue.start(resolved.db_ping_timeout_s)
            yield
        finally:
            await queue.close()
            await engine.dispose()

    app = FastAPI(
        title="Nursing Documentation AI API",
        version="0.4.0",
        lifespan=lifespan,
        separate_input_output_schemas=False,
    )
    app.state.google = google if google is not None else build_google(resolved)
    app.include_router(health_router)
    for module in (
        options,
        auth,
        facility,
        session,
        users,
        patients,
        rough_notes,
        jobs,
        notes,
        handoffs,
    ):
        app.include_router(module.router)
    # The e2e harness's sign-in exists only in tests; elsewhere it is a 404.
    if resolved.app_env == "test":
        app.include_router(test_session.router)
    # The worker's SQS records and the ops tasks arrive here; the API never has the route.
    if resolved.app_role in ("worker", "ops"):
        app.include_router(events.router)
    install_problems(app)
    app.add_middleware(RequestLogMiddleware)
    return app
