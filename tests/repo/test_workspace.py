import ast
import importlib
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

import pytest


@pytest.mark.parametrize(
    "module",
    ["nursing_core", "nursing_api", "nursing_mcp", "nursing_evals", "nursing_agent_lg"],
)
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


def test_mcp_declares_every_library_it_imports(repo_root: Path) -> None:
    # A library that arrives only through the SDK would vanish with an SDK release that drops it.
    imported: set[str] = set()
    for file in (repo_root / "mcp" / "src").rglob("*.py"):
        for node in ast.walk(ast.parse(file.read_text())):
            if isinstance(node, ast.Import):
                imported |= {alias.name.split(".")[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                imported.add(node.module.split(".")[0])
    outside = imported - sys.stdlib_module_names - {"nursing_mcp", "_typeshed"}
    dependencies = _project(repo_root, "mcp")["dependencies"]
    declared = {re.split(r"[\[=<>~ ]", str(d))[0].replace("-", "_") for d in dependencies}
    assert "mcp" in outside
    assert outside <= declared


def test_ruff_sorts_the_mcp_sdk_as_a_library(repo_root: Path) -> None:
    # The folder mcp/ has the SDK's name, so ruff would take `import mcp` for our own code.
    cfg = tomllib.loads((repo_root / "pyproject.toml").read_text())["tool"]
    assert "mcp" in cfg["ruff"]["lint"]["isort"]["known-third-party"]


def _installed_with(repo_root: Path, package: str) -> set[str]:
    """The names uv installs for one package, its own dependencies' dependencies included."""
    command = [
        "uv",
        "export",
        "--frozen",
        "--no-dev",
        "--no-hashes",
        "--no-header",
        "--no-annotate",
    ]
    done = subprocess.run(  # noqa: S603
        [*command, "--package", package], cwd=repo_root, capture_output=True, text=True, check=True
    )
    return {re.split(r"[=\\[ ;]", line)[0] for line in done.stdout.splitlines() if line}


def test_core_and_api_never_install_langgraph_or_mcp(repo_root: Path) -> None:
    # The deployed image holds what nursing-api needs. An agent framework and a protocol server
    # are for this computer and the evals, so neither may reach it, not even through core.
    extra = {"langgraph", "langchain-core", "langsmith", "mcp"}
    for package in ("nursing-core", "nursing-api"):
        assert _installed_with(repo_root, package).isdisjoint(extra), package
    # The same question answered the other way, so a change in uv's output can't hide a leak.
    evals = _installed_with(repo_root, "nursing-evals")
    assert {"langgraph", "langchain-core", "langsmith"} <= evals
    assert "mcp" in _installed_with(repo_root, "nursing-mcp")


def test_the_image_build_sees_every_package(repo_root: Path) -> None:
    # `uv sync --locked` reads every member's pyproject.toml, so a new one breaks the image build
    # until both files let it in.
    root = tomllib.loads((repo_root / "pyproject.toml").read_text())
    dockerfile = (repo_root / "api" / "Dockerfile").read_text()
    allowed = (repo_root / ".dockerignore").read_text().splitlines()
    for member in root["tool"]["uv"]["workspace"]["members"]:
        assert f"COPY {member}/pyproject.toml {member}/pyproject.toml" in dockerfile, member
        assert f"!{member}/pyproject.toml" in allowed, member


def test_every_package_is_checked_tested_and_measured(repo_root: Path) -> None:
    root = tomllib.loads((repo_root / "pyproject.toml").read_text())["tool"]
    for member in root["uv"]["workspace"]["members"]:
        assert member in root["pyright"]["include"], member
        assert member in root["pytest"]["ini_options"]["testpaths"], member
        module = _project(repo_root, member)["name"].replace("-", "_")
        assert module in root["coverage"]["run"]["source_pkgs"], member
