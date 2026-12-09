"""The CI step that caches the pinned embedding model: key, miss-only fetch, the script itself.

No test here calls the real hub: the script's `snapshot_download` is replaced by a fake.
"""

import json
import re
from pathlib import Path
from typing import Any, cast

import fetch_embedding_model
import pytest
import yaml
from nursing_core.glossary import EMBEDDING_MODEL, EMBEDDING_REVISION

ROOT = Path(__file__).resolve().parents[2]


def _python_job() -> dict[str, Any]:
    workflow: Any = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text())
    return cast("dict[str, Any]", workflow["jobs"]["python"])


def test_the_model_cache_key_names_the_pinned_revision() -> None:
    cache = next(s for s in _python_job()["steps"] if s.get("id") == "model")
    assert cache["uses"].startswith("actions/cache@")
    assert cache["with"]["path"] == "~/.cache/nursing-ai-models"
    assert EMBEDDING_REVISION in cache["with"]["key"]


def test_the_model_is_fetched_only_on_a_cache_miss_and_before_pytest() -> None:
    steps = _python_job()["steps"]
    fetch = next(s for s in steps if "fetch_embedding_model.py" in s.get("run", ""))
    assert fetch["run"] == "uv run python scripts/fetch_embedding_model.py"
    assert fetch["if"] == "steps.model.outputs.cache-hit != 'true'"
    cache = next(i for i, s in enumerate(steps) if s.get("id") == "model")
    pytest_at = next(i for i, s in enumerate(steps) if "pytest" in s.get("run", ""))
    assert cache < steps.index(fetch) < pytest_at


def test_the_script_downloads_the_same_files_as_the_image() -> None:
    dockerfile = (ROOT / "api" / "Dockerfile").read_text()
    found = re.search(r"allow_patterns=(\[[^\]]*\])", dockerfile)
    assert found
    assert json.loads(found.group(1)) == fetch_embedding_model.ALLOW_PATTERNS


def _fake_download(files: list[str], calls: list[dict[str, Any]]) -> Any:
    def download(repo_id: str, **kwargs: Any) -> str:
        calls.append({"repo_id": repo_id, **kwargs})
        snapshot = (
            Path(kwargs["cache_dir"])
            / f"models--{repo_id.replace('/', '--')}"
            / "snapshots"
            / kwargs["revision"]
        )
        for name in files:
            (snapshot / name).parent.mkdir(parents=True, exist_ok=True)
            (snapshot / name).write_text("x")
        return str(snapshot)

    return download


def test_the_script_asks_for_the_pinned_revision_into_the_given_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        fetch_embedding_model, "snapshot_download", _fake_download(["onnx/model.onnx"], calls)
    )
    assert fetch_embedding_model.main(["--cache-dir", str(tmp_path)]) == 0
    assert calls == [
        {
            "repo_id": EMBEDDING_MODEL,
            "revision": EMBEDDING_REVISION,
            "cache_dir": str(tmp_path),
            "allow_patterns": fetch_embedding_model.ALLOW_PATTERNS,
        }
    ]
    expected = (
        tmp_path
        / "models--intfloat--multilingual-e5-small"
        / "snapshots"
        / EMBEDDING_REVISION
        / "onnx"
        / "model.onnx"
    )
    assert capsys.readouterr().out.strip() == str(expected)


def test_the_script_exits_1_when_the_model_file_did_not_arrive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        fetch_embedding_model, "snapshot_download", _fake_download(["config.json"], [])
    )
    assert fetch_embedding_model.main(["--cache-dir", str(tmp_path)]) == 1
    out = capsys.readouterr()
    assert "model file is missing" in out.err
    assert out.out == ""


def test_the_script_defaults_to_the_folder_the_tests_and_make_read() -> None:
    expected = Path.home() / ".cache" / "nursing-ai-models" / "intfloat--multilingual-e5-small"
    assert expected == fetch_embedding_model.DEFAULT_CACHE_DIR


def test_the_script_turns_hub_telemetry_off_before_importing_the_client() -> None:
    source = (ROOT / "scripts" / "fetch_embedding_model.py").read_text()
    assert source.index("HF_HUB_DISABLE_TELEMETRY") < source.index("from huggingface_hub")


def test_the_script_forces_telemetry_off_even_when_the_environment_says_otherwise() -> None:
    source = (ROOT / "scripts" / "fetch_embedding_model.py").read_text()
    assert 'os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"' in source
    assert "setdefault" not in source
