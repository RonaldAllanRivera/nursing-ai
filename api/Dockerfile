# The embedding model in its own stage and layer: it depends on nothing but the hub client, so a
# code change never fetches it again. Building with BAKE_EMBEDDING_MODEL=true bakes it in; no
# script passes that today (ADR 0014: the deployed image has no model). Compose, CI and the deploy
# build without it, never touch the network for the model, and get an empty directory. Only the
# files the model needs, at the pinned revision (equal to nursing_core.glossary.EMBEDDING_REVISION;
# a test checks). The hub client's version equals the one in uv.lock (a test checks).
FROM python:3.13-slim-bookworm AS model
COPY --from=ghcr.io/astral-sh/uv:0.13.7 /uv /bin/
ARG BAKE_EMBEDDING_MODEL=false
ENV UV_PYTHON_DOWNLOADS=never EMBEDDING_MODEL=intfloat/multilingual-e5-small EMBEDDING_REVISION=614241f622f53c4eeff9890bdc4f31cfecc418b3 MODEL_DIR=/app/models/intfloat--multilingual-e5-small
RUN mkdir -p "$MODEL_DIR" && if [ "$BAKE_EMBEDDING_MODEL" = "true" ]; then \
      uv venv /hub && uv pip install --python /hub/bin/python huggingface-hub==1.33.0 && \
      /hub/bin/python -c 'import os; from huggingface_hub import snapshot_download; snapshot_download(os.environ["EMBEDDING_MODEL"], revision=os.environ["EMBEDDING_REVISION"], cache_dir=os.environ["MODEL_DIR"], allow_patterns=["config.json", "onnx/model.onnx", "tokenizer.json", "tokenizer_config.json", "special_tokens_map.json"])'; \
    fi

FROM python:3.13-slim-bookworm AS build
COPY --from=ghcr.io/astral-sh/uv:0.13.7 /uv /uvx /bin/
ENV UV_PYTHON_DOWNLOADS=never UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
WORKDIR /app
COPY pyproject.toml uv.lock .python-version ./
COPY core/pyproject.toml core/pyproject.toml
COPY core/src core/src
COPY api/pyproject.toml api/pyproject.toml
COPY api/src api/src
COPY mcp/pyproject.toml mcp/pyproject.toml
COPY evals/pyproject.toml evals/pyproject.toml
COPY agent-lg/pyproject.toml agent-lg/pyproject.toml
RUN uv sync --locked --no-dev --package nursing-api

FROM python:3.13-slim-bookworm
RUN useradd --create-home --uid 1000 app
WORKDIR /app
COPY --from=public.ecr.aws/awsguru/aws-lambda-adapter:1.1.0@sha256:17cfd08eff1dfea3f6a9a1e9c65fdac80aa4919b6085e746615530f43f57d2f1 /lambda-adapter /opt/extensions/lambda-adapter
COPY --from=model --chown=app:app /app/models /app/models
COPY --from=build --chown=app:app /app /app
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1
# The model is read from the image and never fetched; ONNX Runtime's telemetry stays off.
ENV HF_HUB_OFFLINE=1 ORT_DISABLE_TELEMETRY=1 EMBEDDING_CACHE_DIR=/app/models/intfloat--multilingual-e5-small
USER app
EXPOSE 8080
CMD ["uvicorn", "--factory", "nursing_api.app:create_app", "--host", "0.0.0.0", "--port", "8080"]
