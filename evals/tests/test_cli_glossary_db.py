"""The retrieved glossary arm's search over a real local Postgres (a throwaway database from the
test container): the command line imports the packaged seed and searches it, with the fake
embedder in place of the model. No key, no client, nothing sent."""

import asyncio
from pathlib import Path
from typing import Any

import nursing_evals.__main__ as cli
import pytest
from nursing_core.db import create_engine
from nursing_core.domain.facility import Locale
from nursing_core.domain.glossary import GlossaryMatch
from nursing_core.glossary.fake_embedder import FakeEmbedder
from nursing_core.glossary.retrieval import HybridRetriever
from nursing_core.glossary.seed import load_glossary
from nursing_core.ports import EmbeddingProvider
from nursing_core.storage import tables
from nursing_core.storage.testdb import fresh_database
from sqlalchemy import Engine, event, func, select
from sqlalchemy.ext.asyncio import AsyncEngine

NAMES = ("AI_MODE", "AI_MONTHLY_CAP_USD", "DATABASE_URL", "ANTHROPIC_API_KEY")


def _dry_run() -> list[str]:
    arm = ["--prompt", "fdar-v2", "--glossary", "retrieved", "--cases", "GC-02"]
    plan = ["--dry-run", "--cap-left", "5"]
    return ["run", "--provider", "anthropic", *arm, *plan]


class _Engines:
    """Watches every engine the command line makes, and which of them it disposed."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.made: list[Engine] = []
        self.disposed: list[Engine] = []
        real = create_engine

        def watched(url: str, **kwargs: Any) -> AsyncEngine:
            engine = real(url, **kwargs)
            self.made.append(engine.sync_engine)
            event.listen(engine.sync_engine, "engine_disposed", self.disposed.append)
            return engine

        monkeypatch.setattr(cli, "create_engine", watched)


def _fake_model(cache_dir: Path) -> EmbeddingProvider:
    return FakeEmbedder()


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(cli, "_embedder", _fake_model)


async def _glossary_rows(database_url: str) -> int:
    engine = create_engine(database_url)
    try:
        async with engine.connect() as conn:
            count = await conn.scalar(select(func.count()).select_from(tables.glossary_entry))
    finally:
        await engine.dispose()
    return int(count or 0)


@pytest.mark.asyncio
async def test_a_retrieved_dry_run_searches_the_imported_seed_and_prints_the_estimate(
    database_url: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    engines = _Engines(monkeypatch)
    found: list[list[GlossaryMatch]] = []
    real_retrieve = HybridRetriever.retrieve

    async def retrieve(
        self: HybridRetriever, redacted_text: str, locale: Locale
    ) -> list[GlossaryMatch]:
        matches = await real_retrieve(self, redacted_text, locale)
        found.append(matches)
        return matches

    monkeypatch.setattr(HybridRetriever, "retrieve", retrieve)
    assert await _glossary_rows(database_url) == 0
    monkeypatch.setenv("EVAL_GLOSSARY_DATABASE_URL", database_url)
    code = await asyncio.to_thread(cli.main, _dry_run())
    out = capsys.readouterr().out
    assert code == 0
    assert "calls: 3" in out
    assert "to approve this run: --approve-usd" in out
    assert len(found) == 3  # one search for each note
    assert any("exact" in match.legs for matches in found for match in matches)
    assert await _glossary_rows(database_url) == len(load_glossary().terms)
    assert len(engines.made) == 1
    assert engines.disposed == engines.made


@pytest.mark.asyncio
async def test_a_retrieved_dry_run_on_an_unmigrated_database_names_only_the_error_class(
    postgres_url: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    engines = _Engines(monkeypatch)
    # Its own empty database: another test may have used the server's default one.
    async with fresh_database(postgres_url, "template1") as empty:
        monkeypatch.setenv("EVAL_GLOSSARY_DATABASE_URL", empty)
        code = await asyncio.to_thread(cli.main, _dry_run())  # no tables in it
    captured = capsys.readouterr()
    assert code == 2
    assert captured.err.startswith("error: ")
    assert captured.err.count("\n") == 1
    assert "ProgrammingError" in captured.err
    assert empty not in captured.err
    assert "calls:" not in captured.out
    assert len(engines.made) == 1
    assert engines.disposed == engines.made
