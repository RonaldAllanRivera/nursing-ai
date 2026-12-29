"""Root pytest fixtures shared by every package."""

import asyncio
import contextlib
import os
import socket
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
import pytest_asyncio
import yaml
from nursing_core.clock import FixedClock
from nursing_core.db import create_engine
from nursing_core.storage.seed import seed
from nursing_core.storage.testdb import create_template, fresh_database, url_for
from testcontainers.community.postgres import PostgresContainer

ROOT = Path(__file__).resolve().parent

# Docker Desktop for Linux refuses the reaper container's socket mount; the fixture below
# stops its container itself, so the reaper is not needed.
os.environ.setdefault("TESTCONTAINERS_RYUK_DISABLED", "true")

# The demo night: 08:00 in Manila (the 6-2 shift) and 16:00 the day before in Los Angeles (7a-7p).
SEEDED_AT = datetime(2026, 11, 12, 0, 0, tzinfo=UTC)


def compose_db_image() -> str:
    """Return the Postgres image pinned in docker-compose.yml."""
    data: object = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
    assert isinstance(data, dict)
    services: object = data["services"]  # pyright: ignore[reportUnknownVariableType]
    assert isinstance(services, dict)
    db: object = services["db"]  # pyright: ignore[reportUnknownVariableType]
    assert isinstance(db, dict)
    image: object = db["image"]  # pyright: ignore[reportUnknownVariableType]
    assert isinstance(image, str)
    return image


@pytest.fixture(scope="session")
def repo_root() -> Path:
    return ROOT


@pytest.fixture(scope="session")
def postgres_url() -> Iterator[str]:
    with PostgresContainer(compose_db_image(), driver="asyncpg") as pg:
        yield pg.get_connection_url()


@pytest.fixture(scope="session")
def migrated_template(postgres_url: str) -> str:
    """The name of a database migrated to head once for the whole session."""
    return asyncio.run(create_template(postgres_url))


async def _seeded_copy(server_url: str, template: str) -> str:
    name = await create_template(server_url, copy_of=template)
    engine = create_engine(url_for(server_url, name))
    try:
        await seed(engine, FixedClock(SEEDED_AT))
    finally:
        # Postgres refuses CREATE DATABASE ... TEMPLATE while the template has connections.
        await engine.dispose()
    return name


@pytest.fixture(scope="session")
def seeded_template(postgres_url: str, migrated_template: str) -> str:
    """The migrated database with the demo data in it, made once for the whole session."""
    return asyncio.run(_seeded_copy(postgres_url, migrated_template))


@pytest.fixture(scope="session")
def template_database(migrated_template: str) -> str:
    """What `database_url` copies: the migrated template, unless a package's conftest picks the
    seeded one."""
    return migrated_template


@pytest_asyncio.fixture
async def database_url(postgres_url: str, template_database: str) -> AsyncIterator[str]:
    """A private copy of the template, dropped after the test."""
    async with fresh_database(postgres_url, template_database) as url:
        yield url


@pytest.fixture
def free_port() -> int:
    """A local port that nothing listens on."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port: int = sock.getsockname()[1]
    return port


@pytest_asyncio.fixture
async def silent_port() -> AsyncIterator[int]:
    """A local port that accepts connections and never answers; each one is closed afterwards."""
    release = asyncio.Event()
    writers: list[asyncio.StreamWriter] = []

    async def silent(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writers.append(writer)
        await release.wait()

    server = await asyncio.start_server(silent, "127.0.0.1", 0)
    port: int = server.sockets[0].getsockname()[1]
    try:
        yield port
    finally:
        release.set()
        for writer in writers:
            writer.close()
            with contextlib.suppress(ConnectionError):
                await writer.wait_closed()
        server.close()
        await server.wait_closed()
