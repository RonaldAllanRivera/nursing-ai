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
from nursing_core.glossary import EMBEDDING_DIM, EMBEDDING_MODEL, EMBEDDING_REVISION
from nursing_core.glossary.local_embedder import LocalEmbedder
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


def test_telemetry_is_off_before_fastembed_is_imported(tmp_path: Path) -> None:
    stub = tmp_path / "stub" / "fastembed"
    (stub / "common").mkdir(parents=True)
    (stub / "__init__.py").write_text(
        "import os\n"
        "SEEN = os.environ.get('ORT_DISABLE_TELEMETRY')\n"
        "class TextEmbedding:\n"
        "    @staticmethod\n"
        "    def list_supported_models(): return []\n"
        "    @staticmethod\n"
        "    def add_custom_model(**kw): pass\n"
        "    def __init__(self, *a, **kw): pass\n"
        "    def embed(self, texts): return []\n"
    )
    (stub / "common" / "__init__.py").write_text("")
    (stub / "common" / "model_description.py").write_text(
        "class ModelSource:\n"
        "    def __init__(self, **kw): pass\n"
        "class PoolingType:\n"
        "    MEAN = 'mean'\n"
    )
    snapshot = tmp_path / "cache" / f"models--{EMBEDDING_MODEL.replace('/', '--')}"
    (snapshot / "snapshots").mkdir(parents=True)
    (snapshot / "snapshots" / EMBEDDING_REVISION / "onnx").mkdir(parents=True)
    (snapshot / "snapshots" / EMBEDDING_REVISION / "onnx" / "model.onnx").write_bytes(b"")
    env = {k: v for k, v in os.environ.items() if k != "ORT_DISABLE_TELEMETRY"}
    done = subprocess.run(  # noqa: S603
        [
            sys.executable,
            "-c",
            "import asyncio, sys\n"
            "from pathlib import Path\n"
            "from nursing_core.glossary.local_embedder import LocalEmbedder\n"
            f"e = LocalEmbedder(cache_dir=Path({str(tmp_path / 'cache')!r}))\n"
            "asyncio.run(e.embed(['hilo'], kind='query'))\n"
            "import fastembed\n"
            "print('SEEN', fastembed.SEEN)\n",
        ],
        capture_output=True,
        text=True,
        check=False,
        env={**env, "PYTHONPATH": str(tmp_path / "stub")},
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip().splitlines()[-1] == "SEEN 1"


@pytest.mark.asyncio
async def test_a_missing_model_is_an_error_not_a_download(tmp_path: Path) -> None:
    embedder = LocalEmbedder(cache_dir=tmp_path)
    with pytest.raises(FileNotFoundError, match="multilingual-e5-small"):
        await embedder.embed(["hilo"], kind="query")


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
