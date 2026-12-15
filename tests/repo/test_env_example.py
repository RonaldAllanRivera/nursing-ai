"""`.env.example` lists the glossary settings with values the app accepts, and says what they do."""

from pathlib import Path

import pytest
from nursing_api.settings import Settings

ROOT = Path(__file__).resolve().parents[2]
EXAMPLE = (ROOT / ".env.example").read_text().splitlines()


def _values() -> dict[str, str]:
    pairs = (line.split("=", 1) for line in EXAMPLE if "=" in line and not line.startswith("#"))
    return {key: value for key, value in pairs}


def _comment_above(key: str) -> str:
    at = next(i for i, line in enumerate(EXAMPLE) if line.startswith(f"{key}="))
    block: list[str] = []
    for line in reversed(EXAMPLE[:at]):
        if not line.startswith("#"):
            break
        block.insert(0, line.removeprefix("#").strip())
    return " ".join(block)


def test_the_glossary_settings_are_listed_with_the_safe_defaults() -> None:
    values = _values()
    assert values["GLOSSARY_MODE"] == "whole"
    assert values["EMBEDDING_CACHE_DIR"] == ""


def test_the_app_accepts_the_example_values(monkeypatch: pytest.MonkeyPatch) -> None:
    for key, value in _values().items():
        if key in ("GLOSSARY_MODE", "EMBEDDING_CACHE_DIR", "HANDOFF_MODE"):
            monkeypatch.setenv(key, value)
    settings = Settings(database_url="postgresql+asyncpg://u:p@127.0.0.1:5432/app")
    assert settings.glossary_mode == "whole"
    assert settings.handoff_mode == "packed"
    assert settings.embedding_cache_dir is None  # empty means none


def test_the_comments_say_what_the_settings_do() -> None:
    mode = _comment_above("GLOSSARY_MODE")
    assert "ambiguous-term flag runs in every mode" in mode
    assert "replays the recorded setup, whatever this says" in mode
    cache = _comment_above("EMBEDDING_CACHE_DIR")
    assert "retrieved mode" in cache
    assert "glossary import" in cache
    assert "nothing is ever downloaded by the app" in cache


def test_the_handoff_mode_is_listed_with_its_default() -> None:
    assert _values()["HANDOFF_MODE"] == "packed"
    mode = _comment_above("HANDOFF_MODE")
    assert "packed | agent" in mode
    assert "packed (the default)" in mode
    assert "an unsigned draft" in mode


def test_env_example_names_the_three_modes() -> None:
    mode = _comment_above("GLOSSARY_MODE")
    assert "off | whole | retrieved" in mode
    assert "whole (the default) sends every entry and needs no model file" in mode
    assert "retrieved sends what the search finds and needs EMBEDDING_CACHE_DIR" in mode
    assert "off drafts with the first prompt and no glossary" in mode


def test_the_ai_mode_comment_names_every_command_that_uses_live() -> None:
    comment = _comment_above("AI_MODE")
    for command in ("make record-replays", "make evals-live", "evals-resume"):
        assert command in comment
