"""`python -m nursing_api.glossary_import`, with the fake embedder in place of the model."""

import asyncio
from pathlib import Path

import pytest
from nursing_api.glossary_import import main
from nursing_core.db import create_engine
from nursing_core.glossary.fake_embedder import FakeEmbedder
from nursing_core.glossary.local_embedder import LocalEmbedder
from nursing_core.glossary.seed import load_glossary
from nursing_core.storage.glossary import PgGlossaryRepository


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("DATABASE_URL", "EMBEDDING_CACHE_DIR", "APP_ENV"):
        monkeypatch.delenv(name, raising=False)


async def count(url: str) -> int:
    engine = create_engine(url)
    try:
        return await PgGlossaryRepository(engine).count()
    finally:
        await engine.dispose()


def test_refuses_without_a_cache_dir_and_prints_no_traceback(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://unused@127.0.0.1:1/unused")
    assert main() == 1
    out = capsys.readouterr()
    assert "EMBEDDING_CACHE_DIR is not set" in out.out
    assert "Traceback" not in out.out + out.err


def test_refuses_without_a_database_url(capsys: pytest.CaptureFixture[str]) -> None:
    assert main() == 1
    assert "DATABASE_URL is not set" in capsys.readouterr().out


def test_a_missing_model_is_a_plain_message_before_the_database_is_touched(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    # The image sets EMBEDDING_CACHE_DIR whether or not a model was baked into it. Nothing
    # listens on port 1: reaching the database would fail with another message.
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://unused@127.0.0.1:1/unused")
    monkeypatch.setenv("EMBEDDING_CACHE_DIR", str(tmp_path))
    assert main() == 1
    out = capsys.readouterr()
    assert "The embedding model is not in EMBEDDING_CACHE_DIR" in out.out
    assert "Traceback" not in out.out + out.err


def test_imports_with_the_baked_model_when_its_file_is_there(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    database_url: str,
) -> None:
    model = LocalEmbedder(cache_dir=tmp_path).model_file
    model.parent.mkdir(parents=True)
    model.write_bytes(b"")  # the file is all the check reads; the vectors come from the fake
    monkeypatch.setattr(LocalEmbedder, "embed", FakeEmbedder().embed)
    monkeypatch.setenv("DATABASE_URL", database_url)
    monkeypatch.setenv("EMBEDDING_CACHE_DIR", str(tmp_path))
    assert main() == 0
    total = len(load_glossary().terms)
    assert f"added {total}" in capsys.readouterr().out


def test_imports_and_prints_the_counts(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], database_url: str
) -> None:
    monkeypatch.setenv("DATABASE_URL", database_url)
    total = len(load_glossary().terms)
    assert main(embedder=FakeEmbedder()) == 0
    assert capsys.readouterr().out.strip() == (
        f"added {total}, updated 0, unchanged 0, removed 0, re-embedded {total}"
    )
    assert asyncio.run(count(database_url)) == total
    assert main(embedder=FakeEmbedder()) == 0
    assert f"unchanged {total}" in capsys.readouterr().out
