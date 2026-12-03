"""The local embedding model behind the `EmbeddingProvider` port.

fastembed (and ONNX Runtime under it) is imported on the first `embed`, never at import time, so
the web API process, which never embeds, does not carry it. The model is read from a directory
and nothing is written: Lambda's disk is read-only outside `/tmp`, and fastembed's own download
path would write a cache.
"""

import asyncio
import os
import threading
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal, cast

from nursing_core.glossary import (
    EMBEDDING_DIM,
    EMBEDDING_MODEL,
    EMBEDDING_PASSAGE_PREFIX,
    EMBEDDING_QUERY_PREFIX,
    EMBEDDING_REVISION,
)

# Texts per model call. fastembed's default (256) makes the one-batch import of the seed peak
# about 90 MB above the model's own load peak (~1 GB), on functions that have 1024 MB; at 16 the
# import's peak is the load peak. Queries are a few sentences, so they never notice.
EMBED_BATCH_SIZE = 16


class LocalEmbedder:
    """An `EmbeddingProvider` that runs `intfloat/multilingual-e5-small` on this machine.

    `cache_dir` is fastembed's cache layout (`models--<org>--<name>/snapshots/<revision>`), as
    the image bakes it and as the evals' download leaves it.
    """

    def __init__(self, model_name: str = EMBEDDING_MODEL, *, cache_dir: Path) -> None:
        self.model_name = model_name
        self.dimension = EMBEDDING_DIM
        self._cache_dir = cache_dir
        self._model: Any = None
        self._lock = threading.Lock()

    @property
    def snapshot_dir(self) -> Path:
        """The pinned revision's files inside the cache directory."""
        return (
            self._cache_dir
            / f"models--{self.model_name.replace('/', '--')}"
            / "snapshots"
            / EMBEDDING_REVISION
        )

    @property
    def model_file(self) -> Path:
        """The ONNX model inside the snapshot: the one file that says the model is there."""
        return self.snapshot_dir / "onnx" / "model.onnx"

    def is_present(self) -> bool:
        """Is the model file in the cache directory? A folder alone is not a model: the image
        sets the folder whether or not a model was baked into it."""
        return self.model_file.is_file()

    async def embed(
        self, texts: Sequence[str], *, kind: Literal["query", "passage"]
    ) -> list[list[float]]:
        if not texts:
            return []
        prefix = EMBEDDING_QUERY_PREFIX if kind == "query" else EMBEDDING_PASSAGE_PREFIX
        prefixed = [prefix + text for text in texts]
        # The model is CPU-bound and synchronous: keep the event loop free.
        return await asyncio.to_thread(self._embed_sync, prefixed)

    def _embed_sync(self, texts: list[str]) -> list[list[float]]:
        model = self._load()
        vectors = model.embed(texts, batch_size=EMBED_BATCH_SIZE)
        return [cast("list[float]", vector.tolist()) for vector in vectors]

    def _load(self) -> Any:
        with self._lock:
            if self._model is None:
                self._model = self._load_model()
            return self._model

    def _load_model(self) -> Any:
        snapshot = self.snapshot_dir
        if not self.is_present():
            raise FileNotFoundError(
                f"the embedding model {self.model_name} is not at {snapshot}; "
                "it is baked into the image or downloaded ahead of time, never at run time"
            )
        # ONNX Runtime's Linux builds carry Microsoft telemetry, read once when the library is
        # first imported: this has to come before the import below.
        os.environ["ORT_DISABLE_TELEMETRY"] = "1"
        # fastembed is untyped in places; the ignores stop at this import boundary.
        from fastembed import TextEmbedding  # pyright: ignore[reportMissingTypeStubs]
        from fastembed.common.model_description import (
            ModelSource,
            PoolingType,
        )

        if self.model_name not in {m["model"] for m in TextEmbedding.list_supported_models()}:
            TextEmbedding.add_custom_model(
                model=self.model_name,
                pooling=PoolingType.MEAN,
                normalization=True,
                sources=ModelSource(hf=self.model_name),
                dim=self.dimension,
                model_file="onnx/model.onnx",
            )
        # `specific_model_path` makes fastembed use the directory as it is: no download, no
        # hard links, no cache writes.
        return TextEmbedding(
            self.model_name,
            cache_dir=str(self._cache_dir),
            specific_model_path=str(snapshot),
        )


def local_embedder_if_present(cache_dir: str | Path | None) -> LocalEmbedder | None:
    """The local embedder reading `cache_dir`, or None when the model file is not there (no
    folder given, or a folder nothing was baked into). Nothing is downloaded either way; the
    import, the ops task and the worker's startup all decide with this one check."""
    if not cache_dir:
        return None
    embedder = LocalEmbedder(cache_dir=Path(cache_dir))
    return embedder if embedder.is_present() else None
