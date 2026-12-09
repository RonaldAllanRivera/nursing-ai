"""Download the pinned embedding model into a cache folder (CI runs this on a cache miss).

    uv run python scripts/fetch_embedding_model.py [--cache-dir DIR]

The model, its revision and the file list equal the ones the API image bakes (a test compares
them). The app never downloads anything: this script is the only place the model is fetched
outside the image build. Prints the model file's path, or exits 1 if it is still missing.
"""

import argparse
import os
import sys
from collections.abc import Sequence
from pathlib import Path

os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"

# huggingface_hub comes with fastembed (nursing-core[embeddings]), so it is not declared apart.
from huggingface_hub import snapshot_download  # pyright: ignore[reportUnknownVariableType]
from nursing_core.glossary import EMBEDDING_MODEL, EMBEDDING_REVISION

ALLOW_PATTERNS = [
    "config.json",
    "onnx/model.onnx",
    "tokenizer.json",
    "tokenizer_config.json",
    "special_tokens_map.json",
]
DEFAULT_CACHE_DIR = (
    Path.home() / ".cache" / "nursing-ai-models" / EMBEDDING_MODEL.replace("/", "--")
)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Download the pinned embedding model.")
    parser.add_argument("--cache-dir", type=Path, default=DEFAULT_CACHE_DIR)
    args = parser.parse_args(argv)
    cache_dir: Path = args.cache_dir
    snapshot = Path(
        snapshot_download(
            EMBEDDING_MODEL,
            revision=EMBEDDING_REVISION,
            cache_dir=str(cache_dir),
            allow_patterns=ALLOW_PATTERNS,
        )
    )
    model = snapshot / "onnx" / "model.onnx"
    if not model.is_file():
        print(f"The model file is missing after the download: {model}", file=sys.stderr)
        return 1
    print(model)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
