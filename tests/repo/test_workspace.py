import importlib
import shutil
import subprocess
import tomllib
from pathlib import Path
from typing import Any

import pytest


@pytest.mark.parametrize("module", ["nursing_core", "nursing_api", "nursing_mcp", "nursing_evals"])
def test_package_imports(module: str) -> None:
    importlib.import_module(module)


def test_python_tools_ignore_claude_folder(repo_root: Path) -> None:
    cfg = tomllib.loads((repo_root / "pyproject.toml").read_text())["tool"]
    assert ".claude" in cfg["ruff"]["extend-exclude"]
    assert "**/.claude" in cfg["pyright"]["exclude"]
    assert ".claude" in cfg["pytest"]["ini_options"]["norecursedirs"]


def test_pytest_skips_the_hypothesis_folder(repo_root: Path) -> None:
    # norecursedirs replaces pytest's defaults, so Hypothesis warns unless its folder is listed.
    cfg = tomllib.loads((repo_root / "pyproject.toml").read_text())["tool"]
    assert ".hypothesis" in cfg["pytest"]["ini_options"]["norecursedirs"]


@pytest.mark.parametrize("name", ["vite.config.ts", "eslint.config.js", ".prettierignore"])
def test_web_tools_ignore_claude_folder(repo_root: Path, name: str) -> None:
    assert ".claude" in (repo_root / "web" / name).read_text()


@pytest.mark.parametrize(
    "path",
    [
        ".claude/settings.local.json",
        ".claude/worktrees/a/x.txt",
        "web/.claude/settings.local.json",
        "web/.claude/worktrees/x/y",
    ],
)
def test_gitignore_ignores_machine_local_claude_files_anywhere(
    repo_root: Path, tmp_path: Path, path: str
) -> None:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)  # noqa: S607
    shutil.copy(repo_root / ".gitignore", tmp_path / ".gitignore")
    target = tmp_path / path
    target.parent.mkdir(parents=True)
    target.write_text("x\n")
    # Only the repo's own rules: no global ignore file.
    ignored = subprocess.run(  # noqa: S603
        ["git", "-c", "core.excludesFile=/dev/null", "check-ignore", "-q", path],  # noqa: S607
        cwd=tmp_path,
        check=False,
    )
    assert ignored.returncode == 0


def _project(repo_root: Path, package: str) -> dict[str, Any]:
    return tomllib.loads((repo_root / package / "pyproject.toml").read_text())["project"]


def test_heavy_libraries_stay_out_of_cores_required_dependencies(repo_root: Path) -> None:
    # One image runs the API, the worker and ops: the API's cold start mustn't pay for a model
    # only the worker loads, so the embedder is an extra and scikit-learn lives in evals.
    core = _project(repo_root, "core")
    required = " ".join(str(d) for d in core["dependencies"])
    for heavy in ("fastembed", "onnxruntime", "numpy", "scikit-learn", "torch"):
        assert heavy not in required
    extras = core["optional-dependencies"]
    assert [str(d).split("==")[0] for d in extras["embeddings"]] == ["fastembed"]


def test_only_the_worker_import_and_evals_bring_the_embedder(repo_root: Path) -> None:
    def deps(package: str) -> list[str]:
        return [str(d) for d in _project(repo_root, package)["dependencies"]]

    assert "nursing-core[embeddings]" in deps("api")
    assert "nursing-core[embeddings]" in deps("evals")
    assert "nursing-core" in deps("mcp")
    assert any(d.startswith("scikit-learn") for d in deps("evals"))
    assert not any(d.startswith("scikit-learn") for d in deps("api") + deps("mcp"))
