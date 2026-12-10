"""Importing the reviewed glossary: idempotent, and it re-embeds only what changed. The database
is a real migrated Postgres; the embedder is the fake one, wrapped to count what it is asked."""

import re
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import pytest
import yaml
from nursing_core.domain.glossary import normal_form
from nursing_core.glossary import EMBEDDING_DIM
from nursing_core.glossary.fake_embedder import FakeEmbedder
from nursing_core.glossary.seed import SEED_PATH, load_glossary
from nursing_core.storage import tables
from nursing_core.storage.glossary import (
    ImportReport,
    PgGlossaryRepository,
    import_glossary,
    passage_text,
)
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncEngine

T0 = datetime(2026, 11, 20, 9, 0, tzinfo=UTC)
T1 = T0 + timedelta(hours=1)


class CountingEmbedder(FakeEmbedder):
    """The fake embedder that remembers each call's texts."""

    def __init__(self, model_name: str = FakeEmbedder.model_name) -> None:
        super().__init__()
        self.model_name = model_name
        self.calls: list[tuple[list[str], str]] = []

    async def embed(
        self, texts: Sequence[str], *, kind: Literal["query", "passage"]
    ) -> list[list[float]]:
        self.calls.append((list(texts), kind))
        return await super().embed(texts, kind=kind)


def write_seed(path: Path, edit: Any = None) -> Path:
    """The packaged seed, optionally edited as plain data, written to `path`."""
    data: dict[str, Any] = load_glossary(SEED_PATH).model_dump(mode="json")
    if edit is not None:
        edit(data)
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    return path


def seed_count() -> int:
    return len(load_glossary(SEED_PATH).terms)


async def stored_rows(engine: AsyncEngine) -> dict[str, Any]:
    async with engine.connect() as conn:
        result = await conn.execute(select(tables.glossary_entry))
        return {row.id: row for row in result}


@pytest.mark.asyncio
async def test_first_import_adds_every_entry_with_its_passage_embedding(
    engine: AsyncEngine,
) -> None:
    embedder = CountingEmbedder()
    report = await import_glossary(SEED_PATH, embedder, PgGlossaryRepository(engine), T0)
    count = seed_count()
    assert report == ImportReport(added=count, updated=0, unchanged=0, removed=0, re_embedded=count)
    assert len(embedder.calls) == 1  # one batch, not one call per entry
    texts, kind = embedder.calls[0]
    assert kind == "passage"
    assert len(texts) == count
    rows = await stored_rows(engine)
    first = load_glossary(SEED_PATH).terms[0]
    row = rows[first.id]
    assert row.embedding_model == embedder.model_name
    assert len(row.embedding) == EMBEDDING_DIM
    assert row.imported_at == T0
    assert row.search_text == " ".join(normal_form(f) for f in first.forms)


@pytest.mark.asyncio
async def test_the_stored_entries_read_back_as_the_seed_entries(
    engine: AsyncEngine, tmp_path: Path
) -> None:
    def regional(data: dict[str, Any]) -> None:  # the seed has no region tags yet
        data["terms"][0]["meanings"][0]["regions"] = ["en-US"]

    path = write_seed(tmp_path / "g.yaml", regional)
    repo = PgGlossaryRepository(engine)
    await import_glossary(path, CountingEmbedder(), repo, T0)
    seed = {entry.id: entry for entry in load_glossary(path).terms}
    back = {entry.id: entry for entry in await repo.entries()}
    assert back.keys() == seed.keys()
    for entry_id, entry in seed.items():
        # `flag` has no column (the table is frozen); everything else round-trips.
        assert back[entry_id] == entry.model_copy(update={"flag": "always"})
    assert await repo.count() == len(seed)
    first = next(iter(seed.values()))
    assert back[first.id].meanings[0].regions == ("en-US",)


@pytest.mark.asyncio
async def test_reading_the_entries_for_a_search_reads_no_stored_vector(
    engine: AsyncEngine,
) -> None:
    """A search never uses the 384-float embedding column, so reading entries must not select it."""
    await import_glossary(SEED_PATH, CountingEmbedder(), PgGlossaryRepository(engine), T0)
    statements: list[str] = []

    def record(conn: Any, cursor: Any, statement: str, *rest: Any) -> None:
        statements.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        entries = await PgGlossaryRepository(engine).entries()
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", record)
    assert len(entries) == seed_count()
    selects = [s for s in statements if "FROM glossary_entry" in s]
    assert selects, "the read ran no query on glossary_entry"
    assert not any(re.search(r"glossary_entry\.embedding(?!_)", s) for s in selects)


@pytest.mark.asyncio
async def test_import_twice_changes_nothing(engine: AsyncEngine) -> None:
    repo = PgGlossaryRepository(engine)
    await import_glossary(SEED_PATH, CountingEmbedder(), repo, T0)
    before = await stored_rows(engine)
    embedder = CountingEmbedder()
    report = await import_glossary(SEED_PATH, embedder, repo, T1)
    assert report == ImportReport(
        added=0, updated=0, unchanged=seed_count(), removed=0, re_embedded=0
    )
    assert embedder.calls == []  # nothing to embed, so no call at all
    assert await stored_rows(engine) == before  # imported_at included


@pytest.mark.asyncio
async def test_changed_model_name_re_embeds_every_entry(engine: AsyncEngine) -> None:
    repo = PgGlossaryRepository(engine)
    await import_glossary(SEED_PATH, CountingEmbedder("model-a"), repo, T0)
    embedder = CountingEmbedder("model-b")
    report = await import_glossary(SEED_PATH, embedder, repo, T1)
    count = seed_count()
    assert report == ImportReport(added=0, updated=count, unchanged=0, removed=0, re_embedded=count)
    assert len(embedder.calls) == 1
    rows = await stored_rows(engine)
    assert {row.embedding_model for row in rows.values()} == {"model-b"}
    assert {row.imported_at for row in rows.values()} == {T1}


@pytest.mark.asyncio
async def test_changed_meaning_re_embeds_only_that_entry(
    engine: AsyncEngine, tmp_path: Path
) -> None:
    repo = PgGlossaryRepository(engine)
    await import_glossary(SEED_PATH, CountingEmbedder(), repo, T0)
    before = await stored_rows(engine)
    target = load_glossary(SEED_PATH).terms[3]

    def edit(data: dict[str, Any]) -> None:  # a meaning edited, with no version bump
        data["terms"][3]["meanings"][0]["text"] += " (reworded)"

    embedder = CountingEmbedder()
    report = await import_glossary(write_seed(tmp_path / "g.yaml", edit), embedder, repo, T1)
    assert report == ImportReport(
        added=0, updated=1, unchanged=seed_count() - 1, removed=0, re_embedded=1
    )
    assert len(embedder.calls) == 1
    assert len(embedder.calls[0][0]) == 1
    assert "(reworded)" in embedder.calls[0][0][0]
    after = await stored_rows(engine)
    assert after[target.id].imported_at == T1
    assert after[target.id].embedding != before[target.id].embedding
    assert {k: v for k, v in after.items() if k != target.id} == {
        k: v for k, v in before.items() if k != target.id
    }


@pytest.mark.asyncio
async def test_a_version_bump_alone_re_embeds_that_entry(
    engine: AsyncEngine, tmp_path: Path
) -> None:
    repo = PgGlossaryRepository(engine)
    await import_glossary(SEED_PATH, CountingEmbedder(), repo, T0)

    def edit(data: dict[str, Any]) -> None:
        data["terms"][0]["version"] += 1

    report = await import_glossary(
        write_seed(tmp_path / "g.yaml", edit), CountingEmbedder(), repo, T1
    )
    assert (report.updated, report.re_embedded, report.unchanged) == (1, 1, seed_count() - 1)


@pytest.mark.asyncio
async def test_a_changed_variant_updates_the_row_without_re_embedding(
    engine: AsyncEngine, tmp_path: Path
) -> None:
    repo = PgGlossaryRepository(engine)
    await import_glossary(SEED_PATH, CountingEmbedder(), repo, T0)
    target = load_glossary(SEED_PATH).terms[0]

    def edit(data: dict[str, Any]) -> None:
        data["terms"][0]["variants"].append("Zq-Variant")

    embedder = CountingEmbedder()
    report = await import_glossary(write_seed(tmp_path / "g.yaml", edit), embedder, repo, T1)
    assert (report.updated, report.re_embedded) == (1, 0)
    assert embedder.calls == []
    row = (await stored_rows(engine))[target.id]
    assert row.search_text.endswith("zq-variant")
    assert row.imported_at == T1


@pytest.mark.asyncio
async def test_entry_removed_from_the_file_is_removed(engine: AsyncEngine, tmp_path: Path) -> None:
    repo = PgGlossaryRepository(engine)
    await import_glossary(SEED_PATH, CountingEmbedder(), repo, T0)
    gone = load_glossary(SEED_PATH).terms[-1].id

    def edit(data: dict[str, Any]) -> None:
        data["terms"].pop()

    report = await import_glossary(
        write_seed(tmp_path / "g.yaml", edit), CountingEmbedder(), repo, T1
    )
    assert report == ImportReport(
        added=0, updated=0, unchanged=seed_count() - 1, removed=1, re_embedded=0
    )
    assert gone not in await stored_rows(engine)
    assert await repo.count() == seed_count() - 1


@pytest.mark.asyncio
async def test_an_entry_added_to_the_file_is_added_and_embedded(
    engine: AsyncEngine, tmp_path: Path
) -> None:
    repo = PgGlossaryRepository(engine)

    def drop_last(data: dict[str, Any]) -> None:
        data["terms"].pop()

    await import_glossary(write_seed(tmp_path / "a.yaml", drop_last), CountingEmbedder(), repo, T0)
    embedder = CountingEmbedder()
    report = await import_glossary(SEED_PATH, embedder, repo, T1)
    assert report == ImportReport(
        added=1, updated=0, unchanged=seed_count() - 1, removed=0, re_embedded=1
    )
    assert len(embedder.calls[0][0]) == 1


def test_the_passage_is_the_term_every_meaning_and_the_example() -> None:
    entry = next(e for e in load_glossary(SEED_PATH).terms if len(e.meanings) > 1)
    text = passage_text(entry)
    assert entry.term in text
    assert entry.example in text
    assert all(m.text in text for m in entry.meanings)
