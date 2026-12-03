"""Glossary test setup: the `local_model` mark and the cached embedding model it needs."""

import asyncio
import os
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio
from nursing_core.db import create_engine
from nursing_core.glossary import EMBEDDING_MODEL, EMBEDDING_REVISION
from nursing_core.storage.testdb import create_template, fresh_database
from sqlalchemy.ext.asyncio import AsyncEngine

DEFAULT_CACHE_DIR = (
    Path.home() / ".cache" / "nursing-ai-models" / EMBEDDING_MODEL.replace("/", "--")
)


def model_cache_dir() -> Path:
    """Where the model is cached: `EMBEDDING_CACHE_DIR` if set, else the contract's default."""
    return Path(os.environ.get("EMBEDDING_CACHE_DIR") or DEFAULT_CACHE_DIR)


def model_snapshot(cache_dir: Path) -> Path:
    """The pinned revision's directory inside fastembed's cache layout."""
    return (
        cache_dir
        / f"models--{EMBEDDING_MODEL.replace('/', '--')}"
        / "snapshots"
        / EMBEDDING_REVISION
    )


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers", "local_model: runs the real embedding model; skipped unless it is cached"
    )


@pytest.fixture(autouse=True)
def _skip_local_model_without_the_model(request: pytest.FixtureRequest) -> None:  # pyright: ignore[reportUnusedFunction]
    if request.node.get_closest_marker("local_model") is None:
        return
    snapshot = model_snapshot(model_cache_dir())
    if not (snapshot / "onnx" / "model.onnx").exists():
        pytest.skip(f"embedding model not cached at {snapshot}")


@pytest.fixture
def cache_dir() -> Path:
    return model_cache_dir()


@pytest.fixture
def snapshot_dir(cache_dir: Path) -> Path:
    return model_snapshot(cache_dir)


# A migrated Postgres for the retrieval tests (the storage tests' conftest isn't visible here).
@pytest.fixture(scope="session")
def template_database(postgres_url: str) -> str:
    """The name of a database migrated to head once for the whole session."""
    return asyncio.run(create_template(postgres_url))


@pytest_asyncio.fixture
async def database_url(postgres_url: str, template_database: str) -> AsyncIterator[str]:
    async with fresh_database(postgres_url, template_database) as url:
        yield url


@pytest_asyncio.fixture
async def engine(database_url: str) -> AsyncIterator[AsyncEngine]:
    engine = create_engine(database_url)
    try:
        yield engine
    finally:
        await engine.dispose()
