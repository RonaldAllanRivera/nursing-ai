"""The ops function's tasks: migrate, seed the demo, and smoke-check every outbound dependency.

The ops Lambda sits in the VPC, which has IPv6 egress only. `smoke` therefore resolves each host's
AAAA records alone and fails a dependency that has none or that connects over IPv4. The network
parts live behind `Network` and the database check is a function, so tests inject fakes.

Logs carry the task, the dependency and an error class, never a value or a driver's message.
"""

from __future__ import annotations

import asyncio
import http.client
import ipaddress
import os
import socket
import ssl
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Protocol
from urllib.parse import urlsplit

import structlog
from nursing_core.glossary.local_embedder import local_embedder_if_present
from nursing_core.glossary.seed import SEED_PATH
from nursing_core.ports import Clock, EmbeddingProvider
from nursing_core.storage.audit import check_chain
from nursing_core.storage.glossary import PgGlossaryRepository, import_glossary
from nursing_core.storage.migrate import upgrade
from nursing_core.storage.seed import seed
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from nursing_api.aws.clients import dual_stack_client
from nursing_api.settings import Settings

if TYPE_CHECKING:  # the stubs are a dev dependency: never imported at run time
    from types_boto3_sqs import SQSClient
    from types_boto3_ssm import SSMClient

log = structlog.get_logger("nursing_api.ops")

TASKS = ("migrate", "seed-demo", "smoke", "verify-audit-chain")
GOOGLE_HOST = "accounts.google.com"
GOOGLE_DISCOVERY = f"https://{GOOGLE_HOST}/.well-known/openid-configuration"
ANTHROPIC_HOST = "api.anthropic.com"
TIMEOUT_S = 10.0
REQUIRED_EXTENSIONS = ("vector", "pg_trgm")


@dataclass(frozen=True)
class OpsResult:
    """What the route answers: the task, whether it worked, and the names of what failed."""

    task: str
    ok: bool
    failed: list[str] = field(default_factory=list[str])
    refused: bool = False
    # What `smoke` read from the database: each required extension's version, and the glossary's
    # row count. Empty and None for the other tasks, and when the database check was replaced.
    extensions: dict[str, str] = field(default_factory=dict[str, str])
    glossary_rows: int | None = None
    # What `verify-audit-chain` read: the rows checked, the last row read as "SEQ:HASH" (past
    # `audit_broken_at` when only a known head didn't match) and the first row that doesn't
    # follow. None for the other tasks.
    audit_rows: int | None = None
    audit_last: str | None = None
    audit_broken_at: int | None = None


class Network(Protocol):
    """The outbound network, IPv6 only. Tests replace it."""

    def resolve_ipv6(self, host: str) -> list[str]:
        """The host's AAAA addresses; raises OSError when it has none."""
        ...

    def tls_handshake(self, host: str) -> str:
        """Connect to `host:443` over IPv6, complete a TLS handshake, return the peer address."""
        ...

    def get_status(self, url: str) -> int:
        """GET `url` over IPv6 and return the HTTP status."""
        ...


class Ipv6Network:
    def resolve_ipv6(self, host: str) -> list[str]:
        infos = socket.getaddrinfo(host, 443, socket.AF_INET6, socket.SOCK_STREAM)
        addresses = [str(info[4][0]) for info in infos]
        if not addresses:
            raise OSError("no IPv6 address")
        return addresses

    def tls_handshake(self, host: str) -> str:
        address = self.resolve_ipv6(host)[0]
        context = ssl.create_default_context()
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as raw:
            raw.settimeout(TIMEOUT_S)
            raw.connect((address, 443))
            with context.wrap_socket(raw, server_hostname=host) as tls:
                return str(tls.getpeername()[0])

    def get_status(self, url: str) -> int:
        parts = urlsplit(url)
        connection = _Ipv6HttpsConnection(parts.hostname or "", timeout=TIMEOUT_S)
        try:
            connection.request("GET", parts.path or "/")
            return connection.getresponse().status
        finally:
            connection.close()


class _Ipv6HttpsConnection(http.client.HTTPSConnection):
    """An HTTPS connection that connects over IPv6 only (httpx is a dev dependency)."""

    def connect(self) -> None:
        network = Ipv6Network()
        raw = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        raw.settimeout(self.timeout if isinstance(self.timeout, float) else TIMEOUT_S)
        raw.connect((network.resolve_ipv6(self.host)[0], self.port))
        self.sock = ssl.create_default_context().wrap_socket(raw, server_hostname=self.host)


def _require_ipv6_peer(address: str) -> None:
    if ipaddress.ip_address(address).version != 6:
        raise OSError("connected over IPv4")


class Ops:
    """Runs one ops task. The arguments after `clock` are test seams; each has a real default."""

    def __init__(
        self,
        settings: Settings,
        engine: AsyncEngine,
        clock: Clock,
        *,
        network: Network | None = None,
        ssm: SSMClient | None = None,
        sqs: SQSClient | None = None,
        environ: Mapping[str, str] | None = None,
        check_database: Callable[[], Awaitable[None]] | None = None,
        upgrade: Callable[[str], Awaitable[None]] = upgrade,
        seed: Callable[[AsyncEngine, Clock], Awaitable[None]] = seed,
        embedder: EmbeddingProvider | None = None,
    ) -> None:
        self._settings = settings
        self._engine = engine
        self._clock = clock
        self._network: Network = network if network is not None else Ipv6Network()
        self._ssm = ssm
        self._sqs = sqs
        self._environ = environ if environ is not None else os.environ
        self._check_database = check_database or self._ping_database
        self._upgrade = upgrade
        self._seed = seed
        self._embedder = embedder
        self._extensions: dict[str, str] = {}
        self._glossary_rows: int | None = None

    async def run(self, task: str, *, expect: tuple[int, str] | None = None) -> OpsResult:
        """Run `task` (one of TASKS) and say how it went.

        `expect` is `verify-audit-chain`'s row noted elsewhere, `(seq, hash)`; the other tasks
        ignore it.
        """
        if task == "smoke":
            return await self._smoke()
        if task == "seed-demo" and self._settings.app_env != "demo":
            log.warning("ops task refused", task=task)
            return OpsResult(task, ok=False, failed=[task], refused=True)
        if task == "migrate":
            return await self._guarded(task, self._upgrade(self._settings.database_url))
        if task == "seed-demo":
            return await self._guarded(task, self._seed_demo())
        if task == "verify-audit-chain":
            return await self._verify_audit_chain(expect)
        raise ValueError("unknown ops task")

    async def _seed_demo(self) -> None:
        await self._seed(self._engine, self._clock)
        embedder = (
            self._embedder
            if self._embedder is not None
            else local_embedder_if_present(self._settings.embedding_cache_dir)
        )
        if embedder is None:
            # Never the fake embedder in a real database and never a download: with no baked
            # model file (the image sets EMBEDDING_CACHE_DIR either way), the glossary is left as
            # it is and the demo still seeds.
            log.warning("glossary not imported: no embedding model in the image", task="seed-demo")
            return
        report = await import_glossary(
            SEED_PATH, embedder, PgGlossaryRepository(self._engine), self._clock.now()
        )
        log.info("glossary imported", task="seed-demo", **asdict(report))

    async def _guarded(self, task: str, work: Awaitable[None]) -> OpsResult:
        try:
            await work
        except Exception as error:  # answered as a failed task, class only logged
            log.error("ops task failed", task=task, error_class=type(error).__name__)
            return OpsResult(task, ok=False, failed=[task])
        log.info("ops task done", task=task)
        return OpsResult(task, ok=True)

    async def _verify_audit_chain(self, expect: tuple[int, str] | None) -> OpsResult:
        task = "verify-audit-chain"
        try:
            report = await check_chain(self._engine, expect=expect)
        except Exception as error:  # answered as a failed task, class only logged
            log.error("ops task failed", task=task, error_class=type(error).__name__)
            return OpsResult(task, ok=False, failed=[task])
        last = f"{report.last_seq}:{report.last_hash}"
        if report.broken_at is None:
            log.info("audit chain ok", task=task, rows=report.rows, last=last)
        else:
            log.error("audit chain broken", task=task, seq=report.broken_at)
        return OpsResult(
            task,
            ok=report.broken_at is None,
            failed=[] if report.broken_at is None else ["audit_chain"],
            audit_rows=report.rows,
            audit_last=last,
            audit_broken_at=report.broken_at,
        )

    async def _smoke(self) -> OpsResult:
        checks: list[tuple[str, Callable[[], Awaitable[None]]]] = [
            ("database", self._check_database),
            ("google", self._google),
            ("anthropic", self._anthropic),
            ("ssm", self._ssm_parameter),
            ("sqs", self._sqs_queue),
        ]
        failed: list[str] = []
        for dependency, check in checks:
            try:
                await check()
            except Exception as error:  # one failure must not hide the others
                log.error(
                    "smoke check failed",
                    task="smoke",
                    dependency=dependency,
                    error_class=type(error).__name__,
                )
                failed.append(dependency)
        if not failed:
            log.info(
                "smoke passed",
                task="smoke",
                glossary_rows=self._glossary_rows,
                **self._extensions,
            )
        return OpsResult(
            "smoke",
            ok=not failed,
            failed=failed,
            extensions=self._extensions,
            glossary_rows=self._glossary_rows,
        )

    async def _ping_database(self) -> None:
        # Aurora sits inside the VPC and is IPv4: only the outbound dependencies need IPv6.
        # The search needs both extensions and the glossary table: a database without them is not
        # ready, so the check fails by name ("database") rather than reporting around the gap.
        self._extensions, self._glossary_rows = {}, None
        async with self._engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
            found = await conn.execute(
                text("SELECT extname, extversion FROM pg_extension WHERE extname = ANY(:names)"),
                {"names": list(REQUIRED_EXTENSIONS)},
            )
            self._extensions = {str(name): str(version) for name, version in found}
        missing = [name for name in REQUIRED_EXTENSIONS if name not in self._extensions]
        if missing:
            log.error("database extension missing", task="smoke", extensions=missing)
            raise LookupError("a required extension is missing")
        self._glossary_rows = await PgGlossaryRepository(self._engine).count()

    async def _google(self) -> None:
        await asyncio.to_thread(self._network.resolve_ipv6, GOOGLE_HOST)
        status = await asyncio.to_thread(self._network.get_status, GOOGLE_DISCOVERY)
        if status != 200:
            raise OSError("unexpected answer")

    async def _anthropic(self) -> None:
        peer = await asyncio.to_thread(self._network.tls_handshake, ANTHROPIC_HOST)
        _require_ipv6_peer(peer)

    async def _ssm_parameter(self) -> None:
        name = self._environ.get("SITE_URL_SSM_PARAMETER")
        if not name:
            raise KeyError("SITE_URL_SSM_PARAMETER")
        if self._ssm is None:
            self._ssm = dual_stack_client("ssm")
        client = self._ssm
        await asyncio.to_thread(self._network.resolve_ipv6, _host(client.meta.endpoint_url))
        await asyncio.to_thread(client.get_parameter, Name=name, WithDecryption=True)

    async def _sqs_queue(self) -> None:
        url = self._settings.draft_queue_url
        if not url:
            raise KeyError("DRAFT_QUEUE_URL")
        if self._sqs is None:
            self._sqs = dual_stack_client("sqs")
        client = self._sqs
        await asyncio.to_thread(self._network.resolve_ipv6, _host(client.meta.endpoint_url))
        await asyncio.to_thread(
            client.get_queue_attributes, QueueUrl=url, AttributeNames=["QueueArn"]
        )


def _host(endpoint_url: str) -> str:
    host = urlsplit(endpoint_url).hostname
    if not host:
        raise ValueError("the client has no endpoint host")
    return host
