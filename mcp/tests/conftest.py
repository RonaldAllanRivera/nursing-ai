"""Fixtures for the MCP tests: the seeded demo data, a fresh copy per test."""

import importlib
import sys
from collections.abc import AsyncIterator
from datetime import UTC, datetime

import pytest
import pytest_asyncio
from nursing_core.clock import FixedClock
from nursing_core.db import create_engine
from sqlalchemy.ext.asyncio import AsyncEngine

# This folder is named `mcp`, like the SDK. Importing the tests by path (importlib mode) registers
# it as a namespace package called `mcp`, which would hide the SDK from every test. Swap it for
# the real SDK before any test module imports it.
if getattr(sys.modules.get("mcp"), "__file__", True) is None:
    del sys.modules["mcp"]
    importlib.import_module("mcp")

# The demo night: 08:00 in Manila (the 6-2 shift) and 16:00 the day before in Los Angeles (7a-7p).
NOW = datetime(2026, 11, 12, 0, 0, tzinfo=UTC)


@pytest.fixture(scope="session")
def template_database(seeded_template: str) -> str:
    """These tests start from the seeded demo data."""
    return seeded_template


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
