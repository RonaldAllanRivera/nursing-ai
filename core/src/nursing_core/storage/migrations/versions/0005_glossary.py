"""Glossary lookup: the `vector` and `pg_trgm` extensions and the `glossary_entry` table.

- `CREATE EXTENSION IF NOT EXISTS vector` and `pg_trgm`. Only features pgvector 0.8.0 has are
  used, because Aurora PostgreSQL 17.4 and later offer 0.8.0 to 0.8.2 (the local image pins 0.8.2).
  The migrating role must be allowed to create extensions (Aurora's master user is).
- `glossary_entry`: the reviewed word list with each entry's embedding. Reference data, not a
  record: the import replaces it, so it has no append-only trigger. `embedding` is `vector(384)`,
  the dimension the embeddings decision record fixed, written here as a number because a migration
  never changes. `search_text` holds the term and variants, case-folded, for trigram similarity.
- A GIN trigram index on `search_text`. No vector index: a scan of a few hundred rows is faster
  than keeping one.

Additive (two extensions and a new table), so it is safe on a live database. This file is a fixed
record, like 0001: it never imports `storage/tables.py`.

Revision ID: 0005
Revises: 0004
"""

from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
    op.execute(
        """
        CREATE TABLE glossary_entry (
            id text NOT NULL,
            term text NOT NULL,
            type text NOT NULL,
            variants text[] DEFAULT '{}' NOT NULL,
            meanings jsonb NOT NULL,
            example text NOT NULL,
            note text,
            entry_version integer NOT NULL,
            search_text text NOT NULL,
            embedding vector(384) NOT NULL,
            embedding_model text NOT NULL,
            imported_at timestamp with time zone NOT NULL,
            CONSTRAINT pk_glossary_entry PRIMARY KEY (id),
            CONSTRAINT ck_glossary_entry_type_values
                CHECK (type IN ('shorthand', 'symbol', 'taglish')),
            CONSTRAINT ck_glossary_entry_entry_version_positive CHECK (entry_version >= 1),
            CONSTRAINT ck_glossary_entry_id_shape CHECK (id ~ '^G[0-9]{3}$')
        )
        """
    )
    op.execute(
        "CREATE INDEX ix_glossary_entry_search_text "
        "ON glossary_entry USING gin (search_text gin_trgm_ops)"
    )


def downgrade() -> None:
    raise NotImplementedError("a live migration is undone by a new one, never by a downgrade")
