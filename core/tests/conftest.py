"""Fixtures every core test folder shares: an engine on the test's own migrated database."""

from collections.abc import AsyncIterator

import pytest_asyncio
from nursing_core.db import create_engine
from sqlalchemy.ext.asyncio import AsyncEngine


@pytest_asyncio.fixture
async def engine(database_url: str) -> AsyncIterator[AsyncEngine]:
    engine = create_engine(database_url)
    try:
        yield engine
    finally:
        await engine.dispose()
