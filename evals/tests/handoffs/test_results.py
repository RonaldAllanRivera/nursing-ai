"""A handoff run's settings and its saved file."""

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
from nursing_core.agent.tools import AGENT_TOOLS
from nursing_core.prompts import prompt_sha256
from nursing_core.providers.anthropic_agent import handoff_output_schema, tool_definitions
from nursing_evals.handoffs.results import (
    HandoffConfig,
    HandoffResults,
    HandoffSlot,
    handoff_tools_sha256,
    load_handoff_results,
    save_handoff_results,
)
from pydantic import ValidationError


def test_the_defaults_are_the_apps_model_and_prompt() -> None:
    config = HandoffConfig(provider="replay", arm="packed")

    assert (config.model, config.effort, config.prompt_version) == (
        "claude-haiku-5-5",
        "medium",
        "handoff-v1",
    )
    assert (config.repeats, config.case_ids) == (1, ())


@pytest.mark.parametrize(
    "changes",
    [{"repeats": 0}, {"repeats": 6}, {"arm": "mcp"}, {"prompt_version": "handoff-v0"}],
)
def test_a_wrong_setting_is_refused(changes: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        HandoffConfig.model_validate({"provider": "replay", "arm": "packed", **changes})


def test_a_slot_names_its_case_and_repeat() -> None:
    assert HandoffSlot(case_id="SB-01", repeat=2).custom_id == "SB-01-r2"


def test_the_tools_hash_covers_the_tool_texts_and_the_answers_schema() -> None:
    sent = [tool_definitions(AGENT_TOOLS), handoff_output_schema()]
    canonical = json.dumps(sent, sort_keys=True, separators=(",", ":"), ensure_ascii=False)

    assert handoff_tools_sha256() == hashlib.sha256(canonical.encode()).hexdigest()


@pytest.mark.asyncio
async def test_a_run_is_saved_whole_and_read_back(kit: Any, tmp_path: Path) -> None:
    script = [kit.calls(("shift_notes", {})), kit.answer(kit.line("Seen", ("n1", "awake")))]
    results = await kit.run("hand", script, "SB-01")

    path = save_handoff_results(results, tmp_path, new=True)

    assert path == tmp_path / f"{results.run_id}.json"
    assert load_handoff_results(path) == results
    assert list(tmp_path.iterdir()) == [path]  # noqa: ASYNC240 - no temporary file is left
    assert results.prompt_sha256 == prompt_sha256("handoff-v1")
    assert results.tools_sha256 == handoff_tools_sha256()
    assert results.run_id == "20261130T090000Z-scripted-claude-haiku-5-5-handoff-v1-hand"
    with pytest.raises(FileExistsError, match="already saved"):
        save_handoff_results(results, tmp_path, new=True)
    save_handoff_results(results, tmp_path)


@pytest.mark.asyncio
async def test_an_unfinished_run_is_saved_and_read_back(kit: Any, tmp_path: Path) -> None:
    results = await kit.run("notes", [kit.answer()], "SB-01")
    unfinished = HandoffResults.model_validate({**results.model_dump(), "finished_at": None})

    path = save_handoff_results(unfinished, tmp_path)

    assert load_handoff_results(path).finished_at is None
