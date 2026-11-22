"""The one image: the pinned Lambda Web Adapter, and the app on 8080 everywhere."""

import re
from pathlib import Path

import yaml
from nursing_core.glossary import EMBEDDING_MODEL, EMBEDDING_REVISION

DOCKERFILE = Path(__file__).resolve().parents[1] / "Dockerfile"
COMPOSE = Path(__file__).resolve().parents[2] / "docker-compose.yml"


def test_dockerfile_copies_the_pinned_web_adapter_and_listens_on_8080() -> None:
    text = DOCKERFILE.read_text()
    final_stage = text.rsplit("\nFROM ", 1)[1]
    assert re.search(
        r"^COPY --from=public\.ecr\.aws/awsguru/aws-lambda-adapter:1\.1\.0@sha256:[0-9a-f]{64} "
        r"/lambda-adapter /opt/extensions/lambda-adapter$",
        final_stage,
        re.MULTILINE,
    )
    assert "EXPOSE 8080" in final_stage
    assert re.search(r'^CMD \[.*"--port", "8080"\]$', final_stage, re.MULTILINE)


def test_dockerfile_bakes_the_pinned_model_and_runs_offline() -> None:
    text = DOCKERFILE.read_text()
    build_stage, final_stage = text.split("\nFROM ")
    # The download happens only when the argument is true, at the revision the code pins.
    assert re.search(r"^ARG BAKE_EMBEDDING_MODEL=false$", build_stage, re.MULTILINE)
    assert re.search(r'^RUN if \[ "\$BAKE_EMBEDDING_MODEL" = "true" \]; then ', build_stage, re.M)
    assert re.search(rf"^ARG EMBEDDING_MODEL={re.escape(EMBEDDING_MODEL)}$", build_stage, re.M)
    assert re.search(rf"^ARG EMBEDDING_REVISION={EMBEDDING_REVISION}$", build_stage, re.MULTILINE)
    # Only the files the model needs: each is stored twice by fastembed's cache.
    for needed in (
        "config.json",
        "onnx/model.onnx",
        "tokenizer.json",
        "tokenizer_config.json",
        "special_tokens_map.json",
    ):
        assert f'"{needed}"' in build_stage
    # The running container never reaches the network for the model, and ONNX Runtime stays quiet.
    model_dir = f"/app/models/{EMBEDDING_MODEL.replace('/', '--')}"
    for setting in (
        "HF_HUB_OFFLINE=1",
        "ORT_DISABLE_TELEMETRY=1",
        f"EMBEDDING_CACHE_DIR={model_dir}",
    ):
        assert setting in final_stage
    assert "HF_HUB_OFFLINE" not in build_stage


def test_compose_build_skips_the_model() -> None:
    compose: object = yaml.safe_load(COMPOSE.read_text())
    assert isinstance(compose, dict)
    build: object = compose["x-api-image"]["build"]  # pyright: ignore[reportUnknownVariableType]
    assert isinstance(build, dict)
    assert "args" not in build
    assert "BAKE_EMBEDDING_MODEL" not in COMPOSE.read_text()
    assert "ARG BAKE_EMBEDDING_MODEL=false" in DOCKERFILE.read_text()
