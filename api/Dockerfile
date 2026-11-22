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
RUN uv sync --locked --no-dev --package nursing-api

# The deploy builds with BAKE_EMBEDDING_MODEL=true; Compose and CI build without it, so they never
# download the model. Only the files the model needs, at the revision the code pins (the
# revision equals nursing_core.glossary.EMBEDDING_REVISION; a test checks).
ARG BAKE_EMBEDDING_MODEL=false
ARG EMBEDDING_MODEL=intfloat/multilingual-e5-small
ARG EMBEDDING_REVISION=614241f622f53c4eeff9890bdc4f31cfecc418b3
RUN if [ "$BAKE_EMBEDDING_MODEL" = "true" ]; then \
      /app/.venv/bin/python -c 'import os; from huggingface_hub import snapshot_download; m = os.environ["EMBEDDING_MODEL"]; snapshot_download(m, revision=os.environ["EMBEDDING_REVISION"], cache_dir="/app/models/" + m.replace("/", "--"), allow_patterns=["config.json", "onnx/model.onnx", "tokenizer.json", "tokenizer_config.json", "special_tokens_map.json"])'; \
    fi

FROM python:3.13-slim-bookworm
RUN useradd --create-home --uid 1000 app
WORKDIR /app
COPY --from=public.ecr.aws/awsguru/aws-lambda-adapter:1.1.0@sha256:17cfd08eff1dfea3f6a9a1e9c65fdac80aa4919b6085e746615530f43f57d2f1 /lambda-adapter /opt/extensions/lambda-adapter
COPY --from=build --chown=app:app /app /app
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1
# The model is read from the image and never fetched; ONNX Runtime's telemetry stays off.
ENV HF_HUB_OFFLINE=1 ORT_DISABLE_TELEMETRY=1 EMBEDDING_CACHE_DIR=/app/models/intfloat--multilingual-e5-small
USER app
EXPOSE 8080
CMD ["uvicorn", "--factory", "nursing_api.app:create_app", "--host", "0.0.0.0", "--port", "8080"]
