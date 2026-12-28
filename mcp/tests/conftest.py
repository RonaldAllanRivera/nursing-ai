"""Fixtures for the MCP tests: a migrated and seeded template database, a fresh copy per test."""

import asyncio
import importlib
import sys
from collections.abc import AsyncIterator
from datetime import UTC, datetime

import pytest
import pytest_asyncio
from nursing_core.clock import FixedClock
from nursing_core.db import create_engine
from nursing_core.storage.seed import seed
from nursing_core.storage.testdb import create_template, fresh_database
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine

# This folder is named `mcp`, like the SDK. Importing the tests by path (importlib mode) registers
# it as a namespace package called `mcp`, which would hide the SDK from every test. Swap it for
# the real SDK before any test module imports it.
if getattr(sys.modules.get("mcp"), "__file__", True) is None:
    del sys.modules["mcp"]
    importlib.import_module("mcp")

# The demo night: 08:00 in Manila (the 6-2 shift) and 16:00 the day before in Los Angeles (7a-7p).
NOW = datetime(2026, 11, 12, 0, 0, tzinfo=UTC)


async def _migrated_and_seeded(server_url: str) -> str:
    name = await create_template(server_url)
    url = make_url(server_url).set(database=name).render_as_string(hide_password=False)
    engine = create_engine(url)
    try:
        await seed(engine, FixedClock(NOW))
    finally:
        # Postgres refuses CREATE DATABASE ... TEMPLATE while the template has connections.
        await engine.dispose()
    return name


@pytest.fixture(scope="session")
def template_database(postgres_url: str) -> str:
    """A database migrated to head and seeded with the demo data, once for the whole session."""
    return asyncio.run(_migrated_and_seeded(postgres_url))


@pytest_asyncio.fixture
async def database_url(postgres_url: str, template_database: str) -> AsyncIterator[str]:
    """A private copy of the seeded template, dropped after the test."""
    async with fresh_database(postgres_url, template_database) as url:
        yield url


@pytest_asyncio.fixture
async def engine(database_url: str) -> AsyncIterator[AsyncEngine]:
    engine = create_engine(database_url)
    try:
        yield engine
    finally:
        await engine.dispose()


@pytest.fixture
def clock() -> FixedClock:
    return FixedClock(NOW)


@pytest.fixture(autouse=True)
def token_file(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch):
    """Every test writes its token under a temporary folder, never the real home."""
    path = tmp_path_factory.mktemp("mcp") / "config" / "token"
    monkeypatch.setenv("NURSING_MCP_TOKEN_FILE", str(path))
    return path
