"""The ops tasks: migrate, seed-demo and the smoke check. No test here reaches AWS or the net."""

import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import structlog.testing
from botocore.stub import Stubber
from nursing_api.aws.clients import dual_stack_client
from nursing_api.logging import configure_logging
from nursing_api.ops import Ops
from nursing_api.settings import Settings
from nursing_core.clock import FixedClock
from nursing_core.domain.audit import AuditKind, AuditSource, NewAuditEvent
from nursing_core.glossary import EMBEDDING_MODEL
from nursing_core.glossary.fake_embedder import FakeEmbedder
from nursing_core.glossary.local_embedder import LocalEmbedder
from nursing_core.glossary.seed import load_glossary
from nursing_core.storage.audit import PgAuditLog
from nursing_core.storage.glossary import PgGlossaryRepository
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from types_boto3_sqs import SQSClient
from types_boto3_ssm import SSMClient

from .helpers import NOW
from .test_aws_ssm import fake_aws as fake_aws  # the autouse fixture

UNUSED = "postgresql+asyncpg://unused@db.example.com/unused"
QUEUE_URL = "https://sqs.ap-southeast-2.api.aws/123456789012/jobs"
SITE_PARAMETER = "/app/site"


class FakeNetwork:
    """Resolves and connects over IPv6 unless told otherwise; records what it was asked."""

    def __init__(self, *, no_ipv6: set[str] | None = None, ipv4_peer: set[str] | None = None):
        self.no_ipv6 = no_ipv6 or set()
        self.ipv4_peer = ipv4_peer or set()
        self.fetched: list[str] = []

    def resolve_ipv6(self, host: str) -> list[str]:
        if host in self.no_ipv6:
            raise OSError("no AAAA record")
        return ["2001:db8::1"]

    def tls_handshake(self, host: str) -> str:
        self.resolve_ipv6(host)
        return "203.0.113.7" if host in self.ipv4_peer else "2001:db8::1"

    def get_status(self, url: str) -> int:
        self.fetched.append(url)
        return 200


def stubbed_clients() -> tuple[SSMClient, SQSClient, Stubber, Stubber]:
    ssm = dual_stack_client("ssm")
    sqs = dual_stack_client("sqs")
    ssm_stub, sqs_stub = Stubber(ssm), Stubber(sqs)
    ssm_stub.add_response(
        "get_parameter",
        {"Parameter": {"Name": SITE_PARAMETER, "Value": "https://site.example.com"}},
        {"Name": SITE_PARAMETER, "WithDecryption": True},
    )
    sqs_stub.add_response(
        "get_queue_attributes",
        {"Attributes": {"QueueArn": "arn:aws:sqs:ap-southeast-2:123456789012:jobs"}},
        {"QueueUrl": QUEUE_URL, "AttributeNames": ["QueueArn"]},
    )
    ssm_stub.activate()
    sqs_stub.activate()
    return ssm, sqs, ssm_stub, sqs_stub


def make_ops(
    network: FakeNetwork,
    *,
    app_env: str = "demo",
    environ: dict[str, str] | None = None,
    queue_url: str | None = QUEUE_URL,
    **fakes: Any,
) -> tuple[Ops, Stubber, Stubber]:
    ssm, sqs, ssm_stub, sqs_stub = stubbed_clients()
    settings = Settings.model_validate(
        {
            "database_url": UNUSED,
            "app_role": "ops",
            "app_env": app_env,
            "draft_queue_url": queue_url,
        }
    )
    ops = Ops(
        settings,
        create_async_engine(UNUSED),
        FixedClock(NOW),
        network=network,
        ssm=ssm,
        sqs=sqs,
        environ={"SITE_URL_SSM_PARAMETER": SITE_PARAMETER} if environ is None else environ,
        check_database=fakes.pop("check_database", AsyncMock()),
        **fakes,
    )
    return ops, ssm_stub, sqs_stub


@pytest.mark.asyncio
async def test_smoke_passes_when_every_dependency_answers_over_ipv6() -> None:
    network = FakeNetwork()
    ops, ssm_stub, sqs_stub = make_ops(network)
    result = await ops.run("smoke")
    assert (result.ok, result.failed) == (True, [])
    ssm_stub.assert_no_pending_responses()
    sqs_stub.assert_no_pending_responses()
    assert network.fetched == ["https://accounts.google.com/.well-known/openid-configuration"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("dependency", "network"),
    [
        ("google", FakeNetwork(no_ipv6={"accounts.google.com"})),
        ("anthropic", FakeNetwork(no_ipv6={"api.anthropic.com"})),
        ("anthropic", FakeNetwork(ipv4_peer={"api.anthropic.com"})),
        ("ssm", FakeNetwork(no_ipv6={"ssm.ap-southeast-2.api.aws"})),
        ("sqs", FakeNetwork(no_ipv6={"sqs.ap-southeast-2.api.aws"})),
    ],
)
async def test_smoke_names_each_dependency_and_fails_on_ipv4(
    dependency: str, network: FakeNetwork
) -> None:
    ops, _, _ = make_ops(network)
    result = await ops.run("smoke")
    assert (result.ok, result.failed) == (False, [dependency])


@pytest.mark.asyncio
async def test_smoke_names_the_database_when_it_fails_and_the_rest_still_run() -> None:
    ops, _, _ = make_ops(FakeNetwork(), check_database=AsyncMock(side_effect=OSError("secret")))
    result = await ops.run("smoke")
    assert (result.ok, result.failed) == (False, ["database"])


@pytest.mark.asyncio
async def test_smoke_names_a_dependency_whose_setting_is_missing() -> None:
    ops, _, _ = make_ops(FakeNetwork(), environ={}, queue_url=None)
    result = await ops.run("smoke")
    assert result.failed == ["ssm", "sqs"]


@pytest.mark.asyncio
async def test_migrate_runs_the_upgrade_and_names_itself_on_failure() -> None:
    upgrade = AsyncMock()
    ops, _, _ = make_ops(FakeNetwork(), upgrade=upgrade)
    assert (await ops.run("migrate")).ok is True
    upgrade.assert_awaited_once_with(UNUSED)
    failing, _, _ = make_ops(FakeNetwork(), upgrade=AsyncMock(side_effect=RuntimeError("x")))
    result = await failing.run("migrate")
    assert (result.ok, result.failed) == (False, ["migrate"])


@pytest.mark.asyncio
async def test_seed_demo_runs_in_demo() -> None:
    seed = AsyncMock()
    ops, _, _ = make_ops(FakeNetwork(), seed=seed)
    assert (await ops.run("seed-demo")).ok is True
    seed.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("app_env", ["dev", "test", "prod"])
async def test_seed_demo_refused_outside_demo(app_env: str) -> None:
    seed = AsyncMock()
    ops, _, _ = make_ops(FakeNetwork(), app_env=app_env, seed=seed)
    result = await ops.run("seed-demo")
    assert (result.ok, result.failed, result.refused) == (False, ["seed-demo"], True)
    seed.assert_not_awaited()


@pytest.mark.asyncio
async def test_database_check_needs_no_ipv6_and_names_the_database_when_the_engine_fails(
    database_url: str,
) -> None:
    """Aurora is inside the VPC and IPv4: only the outbound dependencies must have IPv6."""
    network = FakeNetwork(no_ipv6={"localhost", "127.0.0.1", "db.example.com"})
    settings = Settings.model_validate(
        {"database_url": database_url, "app_role": "ops", "draft_queue_url": QUEUE_URL}
    )
    environ = {"SITE_URL_SSM_PARAMETER": SITE_PARAMETER}
    answers: dict[str, list[str]] = {}
    for name, url in (("up", database_url), ("down", "postgresql+asyncpg://u@127.0.0.1:1/x")):
        engine = create_async_engine(url, connect_args={"timeout": 2})
        ssm, sqs, _, _ = stubbed_clients()
        ops = Ops(
            settings, engine, FixedClock(NOW), network=network, ssm=ssm, sqs=sqs, environ=environ
        )
        answers[name] = (await ops.run("smoke")).failed
        await engine.dispose()
    assert answers == {"up": [], "down": ["database"]}


def real_database_ops(database_url: str, **fakes: Any) -> tuple[Ops, Any]:
    settings = Settings.model_validate(
        {
            "database_url": database_url,
            "app_role": "ops",
            "app_env": "demo",
            "draft_queue_url": QUEUE_URL,
        }
    )
    engine = create_async_engine(database_url)
    ssm, sqs, _, _ = stubbed_clients()
    ops = Ops(
        settings,
        engine,
        FixedClock(NOW),
        network=FakeNetwork(),
        ssm=ssm,
        sqs=sqs,
        environ={"SITE_URL_SSM_PARAMETER": SITE_PARAMETER},
        **fakes,
    )
    return ops, engine


@pytest.mark.asyncio
async def test_seed_demo_imports_the_glossary(database_url: str) -> None:
    ops, engine = real_database_ops(database_url, seed=AsyncMock(), embedder=FakeEmbedder())
    try:
        assert (await ops.run("seed-demo")).ok is True
        assert await PgGlossaryRepository(engine).count() == len(load_glossary().terms)
    finally:
        await engine.dispose()


NOT_IMPORTED = {
    "event": "glossary not imported: no embedding model in the image",
    "log_level": "warning",
    "task": "seed-demo",
}


@pytest.mark.asyncio
async def test_seed_demo_skips_the_import_without_a_model_and_says_so(database_url: str) -> None:
    """No embedder and no EMBEDDING_CACHE_DIR: the demo still seeds, the glossary is left alone
    (never the fake embedder in a real database, never a download)."""
    seed = AsyncMock()
    ops, engine = real_database_ops(database_url, seed=seed)
    try:
        with structlog.testing.capture_logs() as logs:
            assert (await ops.run("seed-demo")).ok is True
        seed.assert_awaited_once()
        assert await PgGlossaryRepository(engine).count() == 0
        assert NOT_IMPORTED in logs
    finally:
        await engine.dispose()


def demo_ops_reading(database_url: str, cache_dir: Path, seed: AsyncMock) -> tuple[Ops, Any]:
    settings = Settings.model_validate(
        {
            "database_url": database_url,
            "app_role": "ops",
            "app_env": "demo",
            "embedding_cache_dir": str(cache_dir),
        }
    )
    engine = create_async_engine(database_url)
    return Ops(settings, engine, FixedClock(NOW), seed=seed), engine


@pytest.mark.asyncio
async def test_seed_demo_with_a_cache_dir_but_no_model_skips_the_import_and_says_so(
    database_url: str, tmp_path: Path
) -> None:
    """The image sets EMBEDDING_CACHE_DIR whether or not a model was baked into it: a folder
    without the model file is no model, and the demo still seeds."""
    seed = AsyncMock()
    ops, engine = demo_ops_reading(database_url, tmp_path / "no-model-here", seed)
    try:
        with structlog.testing.capture_logs() as logs:
            result = await ops.run("seed-demo")
        assert (result.ok, result.failed) == (True, [])
        seed.assert_awaited_once()
        assert await PgGlossaryRepository(engine).count() == 0
        assert NOT_IMPORTED in logs
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_seed_demo_imports_with_the_baked_model_when_its_file_is_there(
    database_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = LocalEmbedder(cache_dir=tmp_path).model_file
    model.parent.mkdir(parents=True)
    model.write_bytes(b"")  # the file is all the check reads; the vectors come from the fake
    monkeypatch.setattr(LocalEmbedder, "embed", FakeEmbedder().embed)
    ops, engine = demo_ops_reading(database_url, tmp_path, AsyncMock())
    try:
        assert (await ops.run("seed-demo")).ok is True
        stored = await PgGlossaryRepository(engine).stored()
        assert len(stored) == len(load_glossary().terms)
        assert {s.embedding_model for s in stored.values()} == {EMBEDDING_MODEL}
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_smoke_reports_extension_versions_and_glossary_rows(database_url: str) -> None:
    ops, engine = real_database_ops(database_url, embedder=FakeEmbedder())
    try:
        await PgGlossaryRepository(engine).upsert([], NOW)  # an empty glossary: zero rows
        empty = await ops.run("smoke")
        assert empty.ok is True
        assert set(empty.extensions) == {"vector", "pg_trgm"}
        assert all(version for version in empty.extensions.values())
        assert empty.glossary_rows == 0
        await ops.run("seed-demo")
        assert (await ops.run("smoke")).glossary_rows == len(load_glossary().terms)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_smoke_fails_the_database_when_an_extension_is_missing(database_url: str) -> None:
    ops, engine = real_database_ops(database_url)
    try:
        async with engine.begin() as conn:
            await conn.execute(text("DROP EXTENSION pg_trgm CASCADE"))
        result = await ops.run("smoke")
        assert (result.ok, result.failed) == (False, ["database"])
        assert result.extensions == {"vector": result.extensions["vector"]}
    finally:
        await engine.dispose()


def _audit_event(version: int) -> NewAuditEvent:
    return NewAuditEvent(
        kind=AuditKind.NOTE_EDITED,
        source=AuditSource.API,
        actor_id=uuid4(),
        encounter_id=uuid4(),
        subject_id=uuid4(),
        details={"version": version, "lines_changed": 1},
    )


def _rendered(capfd: pytest.CaptureFixture[str], event: str) -> list[dict[str, Any]]:
    """The log lines of one event as they are written, not as the call passed them."""
    lines = [json.loads(line) for line in capfd.readouterr().out.splitlines() if line[:1] == "{"]
    return [line for line in lines if line["event"] == event]


@pytest.mark.asyncio
async def test_the_ops_task_passes_a_clean_audit_chain(
    database_url: str, capfd: pytest.CaptureFixture[str]
) -> None:
    ops, engine = real_database_ops(database_url)
    try:
        log = PgAuditLog(engine, FixedClock(NOW))
        last = [await log.record(_audit_event(version)) for version in (1, 2, 3)][-1]
        configure_logging()
        capfd.readouterr()
        result = await ops.run("verify-audit-chain")
        (line,) = _rendered(capfd, "audit chain ok")
        assert set(line) == {"event", "level", "timestamp", "task"}
        assert (result.ok, result.failed, result.audit_rows) == (True, [], 3)
        assert result.audit_last == f"3:{last.hash}"
        assert result.audit_broken_at is None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_the_ops_task_reports_the_first_broken_row(
    database_url: str, capfd: pytest.CaptureFixture[str]
) -> None:
    ops, engine = real_database_ops(database_url)
    try:
        log = PgAuditLog(engine, FixedClock(NOW))
        for version in (1, 2, 3):
            await log.record(_audit_event(version))
        async with engine.begin() as conn:
            await conn.execute(
                text("ALTER TABLE audit_event DISABLE TRIGGER audit_event_append_only")
            )
            await conn.execute(text("UPDATE audit_event SET source = 'mcp' WHERE seq = 2"))
            await conn.execute(
                text("ALTER TABLE audit_event ENABLE TRIGGER audit_event_append_only")
            )
        configure_logging()
        capfd.readouterr()
        result = await ops.run("verify-audit-chain")
        # The answer names the row; the rendered log line, after the key allowlist, does not.
        assert (result.ok, result.failed, result.audit_broken_at) == (False, ["audit_chain"], 2)
        (line,) = _rendered(capfd, "audit chain broken")
        assert set(line) == {"event", "level", "timestamp", "task"}
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_the_ops_task_checks_a_known_head(database_url: str) -> None:
    ops, engine = real_database_ops(database_url)
    try:
        log = PgAuditLog(engine, FixedClock(NOW))
        written = [await log.record(_audit_event(version)) for version in (1, 2, 3, 4, 5)]
        head = (5, written[-1].hash)
        assert (await ops.run("verify-audit-chain", expect=head)).ok
        async with engine.begin() as conn:
            await conn.execute(
                text("ALTER TABLE audit_event DISABLE TRIGGER audit_event_append_only")
            )
            await conn.execute(text("DELETE FROM audit_event WHERE seq > 3"))
            await conn.execute(
                text("ALTER TABLE audit_event ENABLE TRIGGER audit_event_append_only")
            )
        assert (await ops.run("verify-audit-chain")).ok  # a shorter chain is still a chain
        result = await ops.run("verify-audit-chain", expect=head)
        assert (result.ok, result.failed, result.audit_broken_at) == (False, ["audit_chain"], 4)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_the_ops_task_that_cannot_reach_the_database_fails_by_its_own_name() -> None:
    ops, engine = real_database_ops("postgresql+asyncpg://u@127.0.0.1:1/x")
    try:
        with structlog.testing.capture_logs() as logs:
            result = await ops.run("verify-audit-chain")
        assert (result.ok, result.failed) == (False, ["verify-audit-chain"])
        assert result.audit_broken_at is None
        failed = [entry for entry in logs if entry["event"] == "ops task failed"]
        assert len(failed) == 1
        assert set(failed[0]) == {"event", "log_level", "task", "error_class"}
    finally:
        await engine.dispose()
