"""Fixtures for the API tests: the seeded demo data, a fresh copy per test."""

from collections.abc import AsyncIterator

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from .helpers import NOW, MutableClock, client_for, running_app


@pytest.fixture(scope="session")
def template_database(seeded_template: str) -> str:
    """These tests start from the seeded demo data."""
    return seeded_template


@pytest.fixture
def clock() -> MutableClock:
    return MutableClock(NOW)


@pytest_asyncio.fixture
async def app(database_url: str, clock: MutableClock) -> AsyncIterator[FastAPI]:
    async with running_app(database_url, clock) as running:
        yield running


@pytest_asyncio.fixture
async def client(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    async with client_for(app) as http:
        yield http
