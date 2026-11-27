"""The local embedder: fastembed loaded late, the model read and never written."""

import math
import os
import shutil
import stat
import subprocess
import sys
import textwrap
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

import pytest
from nursing_core.glossary import EMBEDDING_DIM, EMBEDDING_MODEL
from nursing_core.glossary.local_embedder import (
    EMBED_BATCH_SIZE,
    LocalEmbedder,
    local_embedder_if_present,
)
from nursing_core.ports import EmbeddingProvider

REPO = Path(__file__).resolve().parents[3]


def cosine(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True))


def run_python(code: str, *, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    """Run `code` in a fresh interpreter, so what other tests imported cannot leak in."""
    return subprocess.run(  # noqa: S603
        [sys.executable, "-c", textwrap.dedent(code)],
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, **(env or {})},
    )


def test_api_role_never_imports_fastembed(tmp_path: Path) -> None:
    done = run_python(
        f"""
        import sys
        from nursing_api.app import create_app
        from nursing_api.settings import Settings
        from nursing_core.glossary.local_embedder import LocalEmbedder

        create_app(Settings(app_role="api", database_url="postgresql+asyncpg://x:x@localhost/x"))
        LocalEmbedder(cache_dir={str(tmp_path)!r})
        loaded = [m for m in ("fastembed", "onnxruntime") if m in sys.modules]
        print("LOADED", loaded)
        """,
        env={"APP_ROLE": "api"},
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip().splitlines()[-1] == "LOADED []"


def run_with_stub_fastembed(tmp_path: Path, then: str) -> subprocess.CompletedProcess[str]:
    """Embed two passages with a stand-in fastembed (it records what it was given) and a stand-in
    model file, in a fresh interpreter with telemetry not yet switched off; then run `then`."""
    stub = tmp_path / "stub" / "fastembed"
    (stub / "common").mkdir(parents=True)
    (stub / "__init__.py").write_text(
        "import os\n"
        "SEEN = os.environ.get('ORT_DISABLE_TELEMETRY')\n"
        "EMBED_KW = []\n"
        "class TextEmbedding:\n"
        "    @staticmethod\n"
        "    def list_supported_models(): return []\n"
        "    @staticmethod\n"
        "    def add_custom_model(**kw): pass\n"
        "    def __init__(self, *a, **kw): pass\n"
        "    def embed(self, texts, **kw):\n"
        "        EMBED_KW.append(kw)\n"
        "        return []\n"
    )
    (stub / "common" / "__init__.py").write_text("")
    (stub / "common" / "model_description.py").write_text(
        "class ModelSource:\n"
        "    def __init__(self, **kw): pass\n"
        "class PoolingType:\n"
        "    MEAN = 'mean'\n"
    )
    cache = baked(tmp_path / "cache")
    env = {k: v for k, v in os.environ.items() if k != "ORT_DISABLE_TELEMETRY"}
    return subprocess.run(  # noqa: S603
        [
            sys.executable,
            "-c",
            "import asyncio, sys\n"
            "from pathlib import Path\n"
            "from nursing_core.glossary.local_embedder import LocalEmbedder\n"
            f"e = LocalEmbedder(cache_dir=Path({str(cache)!r}))\n"
            "asyncio.run(e.embed(['hilo', 'pt c/o hilo'], kind='passage'))\n"
            "import fastembed\n" + then,
        ],
        capture_output=True,
        text=True,
        check=False,
        env={**env, "PYTHONPATH": str(tmp_path / "stub")},
    )


def test_telemetry_is_off_before_fastembed_is_imported(tmp_path: Path) -> None:
    done = run_with_stub_fastembed(tmp_path, "print('SEEN', fastembed.SEEN)\n")
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip().splitlines()[-1] == "SEEN 1"


def test_the_model_embeds_in_small_batches(tmp_path: Path) -> None:
    # fastembed's default batch of 256 lifts the import's memory peak above the model's own on
    # a 1024 MB function; 16 keeps it at the load peak.
    assert EMBED_BATCH_SIZE == 16
    done = run_with_stub_fastembed(tmp_path, "print('KW', fastembed.EMBED_KW)\n")
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip().splitlines()[-1] == "KW [{'batch_size': 16}]"


@pytest.mark.asyncio
async def test_a_missing_model_is_an_error_not_a_download(tmp_path: Path) -> None:
    embedder = LocalEmbedder(cache_dir=tmp_path)
    with pytest.raises(FileNotFoundError, match="multilingual-e5-small"):
        await embedder.embed(["hilo"], kind="query")


def baked(cache: Path) -> Path:
    """A stand-in for a baked model: an empty model file where the image puts the real one."""
    model = LocalEmbedder(cache_dir=cache).model_file
    model.parent.mkdir(parents=True)
    model.write_bytes(b"")
    return cache


def test_the_embedder_is_offered_only_when_its_model_file_is_there(tmp_path: Path) -> None:
    # The image sets the folder whether or not a model was baked into it: a set folder is not a
    # model, only the model file is.
    assert local_embedder_if_present(None) is None
    assert local_embedder_if_present("") is None
    assert local_embedder_if_present(tmp_path / "missing") is None
    folders_only = tmp_path / "folders-only"
    (LocalEmbedder(cache_dir=folders_only).snapshot_dir / "onnx").mkdir(parents=True)
    assert local_embedder_if_present(folders_only) is None
    found = local_embedder_if_present(str(baked(tmp_path / "baked")))
    assert isinstance(found, LocalEmbedder)
    assert found.is_present()
    assert found.model_file == LocalEmbedder(cache_dir=tmp_path / "baked").model_file


@pytest.mark.local_model
@pytest.mark.asyncio
async def test_vectors_have_the_adr_dimension_and_unit_length(cache_dir: Path) -> None:
    embedder: EmbeddingProvider = LocalEmbedder(cache_dir=cache_dir)
    assert embedder.dimension == EMBEDDING_DIM
    assert embedder.model_name == EMBEDDING_MODEL
    vectors = await embedder.embed(["nahihilo si pt", "pt c/o dizziness", "hilo"], kind="query")
    assert len(vectors) == 3
    for vector in vectors:
        assert len(vector) == EMBEDDING_DIM
        assert math.isclose(math.sqrt(sum(v * v for v in vector)), 1.0, abs_tol=1e-4)
    # Same meaning in Tagalog and English sits closer than an unrelated sentence.
    unrelated = (await embedder.embed(["the cafeteria opens at noon"], kind="query"))[0]
    assert cosine(vectors[0], vectors[1]) > cosine(vectors[0], unrelated)
    assert await embedder.embed([], kind="passage") == []


@pytest.mark.local_model
@pytest.mark.asyncio
async def test_the_kinds_use_different_prefixes(cache_dir: Path) -> None:
    embedder = LocalEmbedder(cache_dir=cache_dir)
    query = (await embedder.embed(["hilo"], kind="query"))[0]
    passage = (await embedder.embed(["hilo"], kind="passage"))[0]
    assert query != passage


@contextmanager
def read_only_tree(root: Path) -> Generator[None]:
    """Make every file and directory under `root` unwritable, then put the modes back."""
    paths = [root, *root.rglob("*")]
    modes = {p: p.lstat().st_mode for p in paths if not p.is_symlink()}
    for p, mode in modes.items():
        p.chmod(mode & ~(stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH))
    try:
        yield
    finally:
        for p, mode in modes.items():
            p.chmod(mode)


@pytest.mark.local_model
@pytest.mark.asyncio
async def test_loading_writes_nothing(cache_dir: Path, tmp_path: Path) -> None:
    copy = tmp_path / "models"
    shutil.copytree(cache_dir, copy, symlinks=True)
    before = sorted(str(p.relative_to(copy)) for p in copy.rglob("*"))
    with read_only_tree(copy):
        vectors = await LocalEmbedder(cache_dir=copy).embed(["hilo"], kind="query")
    assert len(vectors[0]) == EMBEDDING_DIM
    assert sorted(str(p.relative_to(copy)) for p in copy.rglob("*")) == before


def newest_api_image() -> str | None:
    """The most recently built local API image (it has fastembed), or None."""
    if shutil.which("docker") is None:
        return None
    done = subprocess.run(
        [  # noqa: S607
            "docker",
            "image",
            "ls",
            "--filter",
            "reference=nursing-ai-*-api:latest",
            "--format",
            "{{.CreatedAt}}\t{{.Repository}}:{{.Tag}}",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if done.returncode != 0:
        return None
    rows = sorted(line.split("\t") for line in done.stdout.splitlines() if "\t" in line)
    return rows[-1][1] if rows else None


@pytest.mark.local_model
def test_model_loads_in_a_read_only_container(cache_dir: Path, snapshot_dir: Path) -> None:
    image = newest_api_image()
    if image is None:
        pytest.skip("Docker is down or no local nursing-ai-*-api image has been built")
    model_dir = f"/app/models/{EMBEDDING_MODEL.replace('/', '--')}"
    done = subprocess.run(  # noqa: S603
        [  # noqa: S607
            "docker",
            "run",
            "--rm",
            "--read-only",
            "--tmpfs",
            "/tmp",  # noqa: S108
            "--network",
            "none",
            "-v",
            f"{REPO / 'core' / 'src'}:/app/core/src:ro",
            "-v",
            f"{cache_dir}:{model_dir}:ro",
            "-e",
            f"EMBEDDING_CACHE_DIR={model_dir}",
            "-e",
            "HF_HUB_OFFLINE=1",
            "-e",
            "ORT_DISABLE_TELEMETRY=1",
            "--entrypoint",
            "python",
            image,
            "-c",
            "import asyncio, os; from pathlib import Path; "
            "from nursing_core.glossary.local_embedder import LocalEmbedder; "
            "e = LocalEmbedder(cache_dir=Path(os.environ['EMBEDDING_CACHE_DIR'])); "
            "v = asyncio.run(e.embed(['hilo'], kind='query')); print('DIM', len(v[0]))",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=180,
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip().splitlines()[-1] == f"DIM {EMBEDDING_DIM}"
