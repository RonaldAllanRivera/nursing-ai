"""`python -m nursing_api.glossary_import`: import the reviewed glossary into the database.

Reads `DATABASE_URL` and `EMBEDDING_CACHE_DIR` (the folder the model is baked into). Without the
model's file in that folder it refuses, before touching the database: the fake embedder never
touches a real database and nothing is downloaded.
"""

import asyncio
import os
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from nursing_core.db import create_engine
from nursing_core.glossary.local_embedder import local_embedder_if_present
from nursing_core.glossary.seed import SEED_PATH
from nursing_core.ports import EmbeddingProvider
from nursing_core.storage.glossary import ImportReport, PgGlossaryRepository, import_glossary
from pydantic import ValidationError

from nursing_api.settings import Settings


async def run_import(url: str, embedder: EmbeddingProvider, path: Path) -> ImportReport:
    engine = create_engine(url)
    try:
        return await import_glossary(
            path, embedder, PgGlossaryRepository(engine), datetime.now(UTC)
        )
    finally:
        await engine.dispose()


def main(
    argv: Sequence[str] | None = None,
    *,
    embedder: EmbeddingProvider | None = None,
    path: Path = SEED_PATH,
) -> int:
    """Print what the import did; 0 on success, 1 with a plain message otherwise.

    `embedder` is a test seam: when it is given, no cache dir is needed.
    """
    del argv  # no options yet
    try:
        # The URL is optional here so a missing one is reported, not a startup failure.
        settings = Settings(database_url=os.environ.get("DATABASE_URL", ""))
    except ValidationError:
        print("Settings are invalid: check the environment variables.")  # never the error itself
        return 1
    if not settings.database_url:
        print("DATABASE_URL is not set.")
        return 1
    if embedder is None:
        if not settings.embedding_cache_dir:
            print(
                "EMBEDDING_CACHE_DIR is not set: the glossary is embedded with the baked model, "
                "which is never downloaded here, and never with the test embedder."
            )
            return 1
        embedder = local_embedder_if_present(settings.embedding_cache_dir)
        if embedder is None:  # the folder is set in the image whether or not a model is in it
            print("The embedding model is not in EMBEDDING_CACHE_DIR.")
            return 1
    try:
        report = asyncio.run(run_import(settings.database_url, embedder, path))
    except Exception as error:  # a plain line, never a traceback or a driver's message
        print(f"The import failed ({type(error).__name__}).")
        return 1
    print(
        f"added {report.added}, updated {report.updated}, unchanged {report.unchanged}, "
        f"removed {report.removed}, re-embedded {report.re_embedded}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
