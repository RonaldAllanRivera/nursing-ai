"""The system prompts sent to the model, one folder per prompt and version.

A released prompt never changes: `prompts.lock.json` holds each one's SHA-256, and a test fails if
a released text changes, so "fdar-v1" always means the same words and a change is a new version.
"""

import hashlib
import json
from importlib import resources
from pathlib import Path
from typing import Final

FDAR_PROMPT_VERSION = "fdar-v1"
HANDOFF_PROMPT_VERSION = "handoff-v1"
PROMPTS_DIR: Final = Path(__file__).parent
LOCK_FILE: Final = "prompts.lock.json"

_PROMPT_FILES = {
    "fdar-v1": ("fdar", "v1", "system.md"),
    "fdar-v2": ("fdar", "v2", "system.md"),
    # v1 without its quote-exactly and copy-numbers rules: only to prove the eval gate fails it.
    "fdar-v0-worse": ("fdar", "v0-worse", "system.md"),
    # One text for a handoff written with tools and for one written without.
    "handoff-v1": ("handoff", "v1", "system.md"),
}
# The versions whose note drafts can carry glossary entries in the user message.
GLOSSARY_PROMPTS: Final = frozenset({"fdar-v2"})


def load_prompt(version: str) -> str:
    """The system prompt text for a version name such as "fdar-v1"."""
    try:
        parts = _PROMPT_FILES[version]
    except KeyError:
        raise ValueError("unknown prompt version") from None
    return resources.files(__package__).joinpath(*parts).read_text(encoding="utf-8")


def prompt_sha256(version: str) -> str:
    """The SHA-256 of a version's text, as the lock and every eval result record it."""
    return hashlib.sha256(load_prompt(version).encode("utf-8")).hexdigest()


def released_prompts() -> dict[str, str]:
    """Each released version and the SHA-256 its text must keep."""
    lock: dict[str, str] = json.loads((PROMPTS_DIR / LOCK_FILE).read_text(encoding="utf-8"))
    return lock


def check_prompt_lock(root: Path = PROMPTS_DIR) -> list[str]:
    """The versions under `root` whose text no longer matches that folder's lock, or that have
    no lock entry; empty when every released prompt is unchanged."""
    lock: dict[str, str] = json.loads((root / LOCK_FILE).read_text(encoding="utf-8"))
    changed: list[str] = []
    for version, parts in sorted(_PROMPT_FILES.items()):
        text = root.joinpath(*parts).read_text(encoding="utf-8")
        if lock.get(version) != hashlib.sha256(text.encode("utf-8")).hexdigest():
            changed.append(version)
    return changed
