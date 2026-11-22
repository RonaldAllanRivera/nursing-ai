"""The one image: the pinned Lambda Web Adapter, and the app on 8080 everywhere."""

import re
from pathlib import Path

import yaml
from nursing_core.glossary import EMBEDDING_MODEL, EMBEDDING_REVISION

DOCKERFILE = Path(__file__).resolve().parents[1] / "Dockerfile"
COMPOSE = Path(__file__).resolve().parents[2] / "docker-compose.yml"
LOCKFILE = Path(__file__).resolve().parents[2] / "uv.lock"


def stages() -> dict[str, str]:
    """The Dockerfile's stages by name; the last, unnamed one is "final"."""
    out: dict[str, str] = {}
    for chunk in re.split(r"^FROM ", DOCKERFILE.read_text(), flags=re.MULTILINE)[1:]:
        head = chunk.splitlines()[0]
        out[head.split(" AS ")[1] if " AS " in head else "final"] = chunk
    return out


def test_dockerfile_copies_the_pinned_web_adapter_and_listens_on_8080() -> None:
    final_stage = stages()["final"]
    assert re.search(
        r"^COPY --from=public\.ecr\.aws/awsguru/aws-lambda-adapter:1\.1\.0@sha256:[0-9a-f]{64} "
        r"/lambda-adapter /opt/extensions/lambda-adapter$",
        final_stage,
        re.MULTILINE,
    )
    assert "EXPOSE 8080" in final_stage
    assert re.search(r'^CMD \[.*"--port", "8080"\]$', final_stage, re.MULTILINE)


def test_dockerfile_bakes_the_pinned_model_and_runs_offline() -> None:
    model, final = stages()["model"], stages()["final"]
    # The download happens only when the argument is true, at the revision the code pins; the
    # model and revision are fixed in the file, not build arguments that could break the image.
    assert re.search(r"^ARG BAKE_EMBEDDING_MODEL=false$", model, re.MULTILINE)
    assert '&& if [ "$BAKE_EMBEDDING_MODEL" = "true" ]; then' in model
    assert f"EMBEDDING_MODEL={EMBEDDING_MODEL} " in model
    assert f"EMBEDDING_REVISION={EMBEDDING_REVISION} " in model
    assert not re.search(r"^ARG EMBEDDING_", model, re.MULTILINE)
    # Only the files the model needs (fastembed's cache stores each twice): exactly these.
    listed = re.search(r"allow_patterns=\[(.*?)\]", model)
    assert listed is not None
    assert set(re.findall(r'"([^"]+)"', listed.group(1))) == {
        "config.json",
        "onnx/model.onnx",
        "tokenizer.json",
        "tokenizer_config.json",
        "special_tokens_map.json",
    }
    # The bake destination and the path the app reads are one and the same.
    model_dir = f"/app/models/{EMBEDDING_MODEL.replace('/', '--')}"
    assert f"MODEL_DIR={model_dir}" in model
    assert 'cache_dir=os.environ["MODEL_DIR"]' in model
    assert f"EMBEDDING_CACHE_DIR={model_dir}" in final
    # The running container never reaches the network for the model, and ONNX Runtime stays quiet.
    assert "HF_HUB_OFFLINE=1" in final
    assert "ORT_DISABLE_TELEMETRY=1" in final
    assert "HF_HUB_OFFLINE" not in model


def test_the_model_layer_is_cached_apart_from_the_code() -> None:
    model, final = stages()["model"], stages()["final"]
    # Nothing in the model stage reads the source, so a code change never re-fetches the model.
    assert "core/src" not in model
    assert "api/src" not in model
    assert "COPY pyproject.toml" not in model
    assert "--from=build" not in model
    # In the final stage the model is its own layer, before the app's.
    assert final.index("COPY --from=model ") < final.index("COPY --from=build ")
    # The hub client is pinned to the version in uv.lock.
    locked = re.search(r'name = "huggingface-hub"\nversion = "([^"]+)"', LOCKFILE.read_text())
    assert locked is not None
    assert f"huggingface-hub=={locked.group(1)} " in model


def test_compose_build_skips_the_model() -> None:
    compose: object = yaml.safe_load(COMPOSE.read_text())
    assert isinstance(compose, dict)
    build: object = compose["x-api-image"]["build"]  # pyright: ignore[reportUnknownVariableType]
    assert isinstance(build, dict)
    assert "args" not in build
    assert "BAKE_EMBEDDING_MODEL" not in COMPOSE.read_text()
    assert "ARG BAKE_EMBEDDING_MODEL=false" in DOCKERFILE.read_text()
