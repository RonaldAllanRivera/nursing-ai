"""The glossary in Postgres: the reviewed seed, each entry stored with its embedding.

The import is idempotent and cheap to repeat. An entry is embedded again only when one of these
differs from what is stored: the embedder's `model_name` (the row's `embedding_model`), the entry's
`version`, or the text that is embedded (`passage_text`: term, every meaning, example). A meaning
edited without a version bump therefore still re-embeds. Variants, type, note and region tags are
stored but not embedded, so changing only those updates the row and keeps its vector.

The table has no column for an entry's `flag` rule (the schema is fixed), so entries read back
carry the default flag; whoever needs flags reads them from the seed file.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import bindparam, delete, func, select, text
from sqlalchemy.dialects.postgresql import ARRAY, insert
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.types import Text

from nursing_core.domain.glossary import GlossaryEntry, GlossaryMeaning, normal_form
from nursing_core.glossary.seed import load_glossary
from nursing_core.ports import EmbeddingProvider
from nursing_core.storage import tables


@dataclass(frozen=True)
class ImportReport:
    """What one import did to the table. Every entry in the file is in exactly one of `added`,
    `updated` and `unchanged`.

    - `added`: entries whose id was not in the table.
    - `updated`: entries already there whose stored row changed (any stored field, or a new
      embedding).
    - `unchanged`: entries already there and identical; their rows are not touched.
    - `removed`: rows whose id is no longer in the file (deleted; drafts keep their own snapshots).
    - `re_embedded`: entries given a fresh embedding this run, added ones included.
    """

    added: int
    updated: int
    unchanged: int
    removed: int
    re_embedded: int


@dataclass(frozen=True)
class StoredEntry:
    """A row as it is stored: the entry (without its flag) and the model that embedded it."""

    entry: GlossaryEntry
    embedding_model: str


@dataclass(frozen=True)
class GlossaryUpsert:
    """One entry to write. `embedding` is None to keep the stored vector (the entry must exist)."""

    entry: GlossaryEntry
    embedding: list[float] | None = None
    embedding_model: str | None = None  # required with an embedding


def passage_text(entry: GlossaryEntry) -> str:
    """What is embedded for an entry: its term, every meaning (all locales) and its example."""
    return "\n".join([entry.term, *(m.text for m in entry.meanings), entry.example])


def search_text(entry: GlossaryEntry) -> str:
    """The term and variants, case-folded, for the trigram index."""
    return " ".join(normal_form(form) for form in entry.forms)


def _fields(entry: GlossaryEntry) -> dict[str, Any]:
    """The stored columns an entry fills (everything but the embedding and its bookkeeping)."""
    return {
        "term": entry.term,
        "type": entry.type,
        "variants": list(entry.variants),
        "meanings": [m.model_dump(mode="json") for m in entry.meanings],
        "example": entry.example,
        "note": entry.note,
        "entry_version": entry.version,
        "search_text": search_text(entry),
    }


def _entry_from_row(row: Any) -> GlossaryEntry:
    meanings = tuple(GlossaryMeaning.model_validate(m) for m in row.meanings)
    entry = GlossaryEntry(
        id=row.id,
        term=row.term,
        type=row.type,
        variants=tuple(row.variants),
        meanings=meanings,
        example=row.example,
        note=row.note,
        version=row.entry_version,
        ambiguous=False,  # corrected below, once the meanings are in
    )
    return entry.model_copy(update={"ambiguous": entry.is_ambiguous_somewhere()})


class PgGlossaryRepository:
    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def stored(self) -> dict[str, StoredEntry]:
        """Every stored entry by id, with the model that embedded it."""
        # Every column but the 384-float vector, which only the database-side search uses.
        columns = [c for c in tables.glossary_entry.c if c.name != "embedding"]
        async with self._engine.connect() as conn:
            result = await conn.execute(select(*columns).order_by(tables.glossary_entry.c.id))
            return {
                row.id: StoredEntry(_entry_from_row(row), row.embedding_model) for row in result
            }

    async def entries(self) -> list[GlossaryEntry]:
        """Every stored entry, in id order. The `flag` rule isn't stored, so each entry has the
        default flag; read the flags from the packaged seed."""
        return [stored.entry for stored in (await self.stored()).values()]

    async def trigram_scores(
        self, words: Sequence[str], minimum: float, ids: Sequence[str]
    ) -> dict[str, float]:
        """For each entry among `ids`, its best `pg_trgm` similarity to any of `words` (already
        case-folded), measured against each form (term or variant) separately; entries scoring
        under `minimum` are left out. One round trip for every word and every form."""
        if not words or not ids:
            return {}
        query = text(
            """
            SELECT g.id AS id, max(similarity(lower(rtrim(f.form, '.:')), w.word)) AS score
            FROM glossary_entry g
            CROSS JOIN LATERAL unnest(array_append(g.variants, g.term)) AS f(form)
            CROSS JOIN unnest(:words) AS w(word)
            WHERE g.id = ANY(:ids)
            GROUP BY g.id
            HAVING max(similarity(lower(rtrim(f.form, '.:')), w.word)) >= :minimum
            """
        ).bindparams(
            bindparam("words", type_=ARRAY(Text)),
            bindparam("ids", type_=ARRAY(Text)),
        )
        async with self._engine.connect() as conn:
            result = await conn.execute(
                query, {"words": list(words), "ids": list(ids), "minimum": minimum}
            )
            return {row.id: float(row.score) for row in result}

    async def vector_distances(
        self, vectors: Sequence[Sequence[float]], per_vector: int, ids: Sequence[str]
    ) -> dict[str, float]:
        """For each query vector, its `per_vector` nearest entries among `ids` by cosine distance
        (pgvector `<=>`); an entry's value is its smallest distance over all the vectors."""
        if not vectors or not ids:
            return {}
        query = text(
            """
            SELECT near.id AS id, min(near.distance) AS distance
            FROM unnest(:vectors) AS q(v)
            CROSS JOIN LATERAL (
                SELECT g.id AS id, g.embedding <=> CAST(q.v AS vector) AS distance
                FROM glossary_entry g
                WHERE g.id = ANY(:ids)
                ORDER BY distance, g.id
                LIMIT :per_vector
            ) AS near
            GROUP BY near.id
            """
        ).bindparams(
            bindparam("vectors", type_=ARRAY(Text)),
            bindparam("ids", type_=ARRAY(Text)),
        )
        literals = ["[" + ",".join(repr(float(x)) for x in v) + "]" for v in vectors]
        async with self._engine.connect() as conn:
            result = await conn.execute(
                query, {"vectors": literals, "ids": list(ids), "per_vector": per_vector}
            )
            return {row.id: float(row.distance) for row in result}

    async def count(self) -> int:
        async with self._engine.connect() as conn:
            result = await conn.execute(select(func.count()).select_from(tables.glossary_entry))
            return result.scalar_one()

    async def upsert(self, items: Sequence[GlossaryUpsert], now: datetime) -> ImportReport:
        """Make the table hold exactly `items`, in one transaction.

        A row whose fields and embedding are unchanged is left alone (its `imported_at` stays).
        Rows whose id is not in `items` are deleted.
        """
        table = tables.glossary_entry
        wanted = {item.entry.id for item in items}
        added = updated = unchanged = re_embedded = 0
        async with self._engine.begin() as conn:
            current = {row.id: _entry_from_row(row) for row in await conn.execute(select(table))}
            for item in items:
                fields = _fields(item.entry)
                before = current.get(item.entry.id)
                if item.embedding is None:
                    if before is None:
                        raise ValueError("a new entry needs an embedding")
                    if _fields(before) == fields:
                        unchanged += 1
                        continue
                    await conn.execute(
                        table.update()
                        .where(table.c.id == item.entry.id)
                        .values(**fields, imported_at=now)
                    )
                    updated += 1
                    continue
                if item.embedding_model is None:
                    raise ValueError("an embedding needs its model name")
                values = {
                    **fields,
                    "embedding": item.embedding,
                    "embedding_model": item.embedding_model,
                    "imported_at": now,
                }
                statement = insert(table).values(id=item.entry.id, **values)
                await conn.execute(
                    statement.on_conflict_do_update(index_elements=["id"], set_=values)
                )
                re_embedded += 1
                if before is None:
                    added += 1
                else:
                    updated += 1
            removed = await conn.execute(delete(table).where(table.c.id.not_in(wanted)))
        return ImportReport(
            added=added,
            updated=updated,
            unchanged=unchanged,
            removed=removed.rowcount,
            re_embedded=re_embedded,
        )


async def import_glossary(
    path: Path, embedder: EmbeddingProvider, repo: PgGlossaryRepository, now: datetime
) -> ImportReport:
    """Load the glossary file at `path` (validated) and make the table match it.

    The entries that need an embedding go to the embedder in one batch; none, no call.
    """
    entries = load_glossary(path).terms
    stored = await repo.stored()
    to_embed = [
        entry for entry in entries if _needs_embedding(entry, stored.get(entry.id), embedder)
    ]
    vectors = (
        await embedder.embed([passage_text(entry) for entry in to_embed], kind="passage")
        if to_embed
        else []
    )
    fresh = {entry.id: vector for entry, vector in zip(to_embed, vectors, strict=True)}
    items = [
        GlossaryUpsert(entry, fresh[entry.id], embedder.model_name)
        if entry.id in fresh
        else GlossaryUpsert(entry)
        for entry in entries
    ]
    return await repo.upsert(items, now)


def _needs_embedding(
    entry: GlossaryEntry, stored: StoredEntry | None, embedder: EmbeddingProvider
) -> bool:
    return (
        stored is None
        or stored.embedding_model != embedder.model_name
        or stored.entry.version != entry.version
        or passage_text(stored.entry) != passage_text(entry)
    )
