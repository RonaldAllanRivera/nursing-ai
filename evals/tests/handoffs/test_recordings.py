"""Handoff recordings: one folder per handoff, replayed only while nothing it was made from has
changed."""

import json
from collections.abc import Callable, Sequence
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from nursing_core.agent import tools as agent_tools
from nursing_core.agent.fakes import ScriptedAgentModel
from nursing_core.agent.tools import ToolName
from nursing_core.domain.errors import (
    InvalidModelOutput,
    ModelRefused,
    ProviderUnavailable,
)
from nursing_evals.handoffs import recordings
from nursing_evals.handoffs.money import reading_turns
from nursing_evals.handoffs.recordings import RecordingSlotModel, ReplaySlotModel, slot_dir
from nursing_evals.handoffs.results import Arm, HandoffConfig, HandoffResults, HandoffSlot
from nursing_evals.money import NotSent
from nursing_evals.recordings import RecordingNotSaved

SLOT = HandoffSlot(case_id="SB-01", repeat=1)


def _config(arm: Arm, **changes: Any) -> HandoffConfig:
    return HandoffConfig(
        provider="anthropic", arm=arm, repeats=changes.pop("repeats", 1), **changes
    )


async def _record(
    kit: Any,
    root: Path,
    arm: Arm,
    script: Callable[[HandoffSlot], Sequence[Any]],
    repeats: int = 1,
) -> HandoffResults:
    config = _config(arm, repeats=repeats)

    def model_for(slot: HandoffSlot) -> RecordingSlotModel:
        return RecordingSlotModel(ScriptedAgentModel(script(slot)), root, config, slot)

    return await kit.run(arm, [], "SB-01", repeats=repeats, model_for=model_for)


async def _replay(
    kit: Any, root: Path, arm: Arm, repeats: int = 1, **changes: Any
) -> HandoffResults:
    config = _config(arm, repeats=repeats, **changes)

    def model_for(slot: HandoffSlot) -> ReplaySlotModel:
        return ReplaySlotModel(root, config, slot)

    return await kit.run(arm, [], "SB-01", repeats=repeats, model_for=model_for)


def _numbered(kit: Any) -> Callable[[HandoffSlot], Sequence[Any]]:
    return lambda slot: [kit.answer(kit.line(f"Repeat {slot.repeat}", own=True))]


@pytest.mark.asyncio
async def test_three_repeats_of_one_case_replay_their_own_three_answers(
    kit: Any, tmp_path: Path
) -> None:
    recorded = await _record(kit, tmp_path, "packed", _numbered(kit), repeats=3)

    replayed = await _replay(kit, tmp_path, "packed", repeats=3)

    assert [r.failure for r in replayed.records] == [None] * 3
    assert [r.draft for r in replayed.records] == [r.draft for r in recorded.records]
    assert [r.draft.lines[0].text for r in replayed.records if r.draft] == [
        "Repeat 1",
        "Repeat 2",
        "Repeat 3",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("arm", ["hand", "langgraph"])
async def test_an_agent_run_replays_turn_by_turn_at_no_cost(
    kit: Any, tmp_path: Path, arm: Arm
) -> None:
    recorded = await _record(kit, tmp_path, arm, lambda _: reading_turns())

    (replayed,) = (await _replay(kit, tmp_path, arm)).records

    folder = slot_dir(tmp_path, _config(arm), SLOT)
    assert folder == tmp_path / "claude-haiku-5-5" / "handoff-v1" / arm / "SB-01-r1"
    assert len(list(folder.iterdir())) == 5  # four turns and the manifest
    assert replayed.failure is None
    assert replayed.tool_uses == recorded.records[0].tool_uses
    assert replayed.generation is not None
    assert replayed.generation.cost_usd == 0
    assert replayed.generation.provider == "replay"


@pytest.mark.asyncio
async def test_the_manifest_says_what_the_folder_was_recorded_from(
    kit: Any, tmp_path: Path
) -> None:
    results = await _record(kit, tmp_path, "packed", _numbered(kit))

    manifest = json.loads(
        (slot_dir(tmp_path, _config("packed"), SLOT) / "slot.json").read_text(encoding="utf-8")
    )

    assert manifest == {
        "slot": "SB-01-r1",
        "arm": "packed",
        "model": "claude-haiku-5-5",
        "effort": "medium",
        "prompt_version": "handoff-v1",
        "prompt_sha256": results.prompt_sha256,
        "tools_sha256": results.tools_sha256,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [ModelRefused, InvalidModelOutput])
async def test_a_recorded_billed_failure_replays_as_the_same_error(
    kit: Any, tmp_path: Path, error: type[ModelRefused | InvalidModelOutput]
) -> None:
    def script(slot: HandoffSlot) -> Sequence[Any]:
        return [error("the model declined this request", generation=kit.generation())]

    recorded = await _record(kit, tmp_path, "packed", script)
    (replayed,) = (await _replay(kit, tmp_path, "packed")).records

    assert replayed.failure == f"{error.__name__}: the model declined this request"
    assert replayed.failure == recorded.records[0].failure
    assert replayed.generation is not None
    assert replayed.generation.cost_usd == Decimal(0)


NEEDS = "ReplayMissing: needs a recorded run: claude-haiku-5-5/handoff-v1/{arm}/SB-01-r1 ({why})"


@pytest.mark.asyncio
async def test_a_handoff_never_recorded_needs_a_recorded_run(kit: Any, tmp_path: Path) -> None:
    (replayed,) = (await _replay(kit, tmp_path, "packed")).records

    assert replayed.failure == NEEDS.format(arm="packed", why="no recording")


@pytest.mark.asyncio
async def test_a_changed_prompt_needs_a_recorded_run(
    kit: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _record(kit, tmp_path, "packed", _numbered(kit))

    def another(version: str) -> str:
        return "another"

    monkeypatch.setattr(recordings, "prompt_sha256", another)

    (replayed,) = (await _replay(kit, tmp_path, "packed")).records

    assert replayed.failure == NEEDS.format(arm="packed", why="the prompt has changed")


@pytest.mark.asyncio
@pytest.mark.parametrize("arm", ["packed", "hand"])
async def test_a_changed_tool_description_needs_a_recorded_run(
    kit: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, arm: Arm
) -> None:
    await _record(kit, tmp_path, arm, _numbered(kit))
    spec = agent_tools.TOOL_SPECS[ToolName.VITALS_TREND]
    changed = {**agent_tools.TOOL_SPECS, spec.name: replace(spec, description="Other words.")}
    monkeypatch.setattr("nursing_core.providers.anthropic_agent.TOOL_SPECS", changed)

    (replayed,) = (await _replay(kit, tmp_path, arm)).records

    assert replayed.failure == NEEDS.format(arm=arm, why="the tools have changed")


@pytest.mark.asyncio
@pytest.mark.parametrize("arm", ["packed", "hand"])
async def test_a_changed_tool_answer_needs_a_recorded_run(
    kit: Any, tmp_path: Path, arm: Arm
) -> None:
    def reading(slot: HandoffSlot) -> Sequence[Any]:
        return reading_turns()

    await _record(kit, tmp_path, arm, reading if arm == "hand" else _numbered(kit))
    case = kit.cases["SB-01"]
    note = case.notes[0].model_copy(update={"text": case.notes[0].text + " Slept well."})
    kit.cases["SB-01"] = case.model_copy(update={"notes": [note, *case.notes[1:]]})

    (replayed,) = (await _replay(kit, tmp_path, arm)).records

    assert replayed.failure == NEEDS.format(arm=arm, why="no recorded answer to this request")


@pytest.mark.asyncio
async def test_another_effort_needs_a_recorded_run(kit: Any, tmp_path: Path) -> None:
    await _record(kit, tmp_path, "packed", _numbered(kit))

    (replayed,) = (await _replay(kit, tmp_path, "packed", effort="high")).records

    assert replayed.failure == NEEDS.format(arm="packed", why="another model or effort")


@pytest.mark.asyncio
async def test_a_folder_of_another_slot_is_not_replayed(kit: Any, tmp_path: Path) -> None:
    await _record(kit, tmp_path, "packed", _numbered(kit), repeats=2)
    config = _config("packed")
    second = slot_dir(tmp_path, config, HandoffSlot(case_id="SB-01", repeat=2))
    first = slot_dir(tmp_path, config, SLOT)
    for path in second.iterdir():
        (first / path.name).write_bytes(path.read_bytes())

    (replayed,) = (await _replay(kit, tmp_path, "packed")).records

    assert replayed.failure == NEEDS.format(arm="packed", why="the manifest is another slot's")


@pytest.mark.asyncio
async def test_an_unreadable_manifest_needs_a_recorded_run(kit: Any, tmp_path: Path) -> None:
    await _record(kit, tmp_path, "packed", _numbered(kit))
    (slot_dir(tmp_path, _config("packed"), SLOT) / "slot.json").write_text("{", encoding="utf-8")

    (replayed,) = (await _replay(kit, tmp_path, "packed")).records

    assert replayed.failure == NEEDS.format(arm="packed", why="the manifest can't be read")


def _files(folder: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in folder.iterdir()}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [NotSent("stopped: no money"), ProviderUnavailable("the AI service did not answer in time")],
)
async def test_a_handoff_without_an_answer_keeps_the_old_recording(
    kit: Any, tmp_path: Path, error: Exception
) -> None:
    await _record(kit, tmp_path, "packed", _numbered(kit))
    folder = slot_dir(tmp_path, _config("packed"), SLOT)
    before = _files(folder)

    await _record(kit, tmp_path, "packed", lambda _: [error])

    assert _files(folder) == before
    assert [p.name for p in folder.parent.iterdir()] == ["SB-01-r1"]


@pytest.mark.asyncio
async def test_a_new_recording_replaces_the_folder_old_turns_included(
    kit: Any, tmp_path: Path
) -> None:
    await _record(kit, tmp_path, "hand", lambda _: reading_turns())

    await _record(kit, tmp_path, "hand", _numbered(kit))

    folder = slot_dir(tmp_path, _config("hand"), SLOT)
    assert len(_files(folder)) == 2
    assert [p.name for p in folder.parent.iterdir()] == ["SB-01-r1"]


@pytest.mark.asyncio
async def test_a_folder_that_cannot_take_its_place_leaves_the_old_one(
    kit: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _record(kit, tmp_path, "packed", _numbered(kit))
    folder = slot_dir(tmp_path, _config("packed"), SLOT)
    before = _files(folder)
    real = Path.replace

    def refuses(self: Path, target: Path) -> Path:
        if self.name.endswith(".new"):
            raise OSError("no")
        return real(self, target)

    monkeypatch.setattr(Path, "replace", refuses)

    (record,) = (await _record(kit, tmp_path, "packed", _numbered(kit))).records

    assert (record.failure or "").startswith("RecordingNotSaved: ")
    assert _files(folder) == before
    assert [p.name for p in folder.parent.iterdir()] == ["SB-01-r1"]


@pytest.mark.asyncio
async def test_an_answer_that_cannot_be_saved_still_carries_its_cost(
    kit: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _record(kit, tmp_path, "packed", _numbered(kit))
    folder = slot_dir(tmp_path, _config("packed"), SLOT)
    before = _files(folder)

    def broken(*args: object, **kwargs: object) -> Path:
        raise OSError("disk full at /secret/place")

    monkeypatch.setattr(recordings, "save_agent_recording", broken)
    model = RecordingSlotModel(
        ScriptedAgentModel([kit.answer()]), tmp_path, _config("packed"), SLOT
    )
    request = await _a_request(kit)

    with pytest.raises(RecordingNotSaved) as caught:
        await model.turn(request)

    assert caught.value.generation is not None
    assert "/secret/place" not in str(caught.value)
    assert _files(folder) == before
    assert [p.name for p in folder.parent.iterdir()] == ["SB-01-r1"]


async def _a_request(kit: Any) -> Any:
    await kit.run("packed", [kit.answer()], "SB-01")
    return kit.models[-1].requests[0]


def _every_byte(root: Path) -> bytes:
    return b"".join(path.read_bytes() for path in root.rglob("*") if path.is_file())


@pytest.mark.asyncio
async def test_thinking_is_in_no_recorded_file(kit: Any, tmp_path: Path) -> None:
    def script(slot: HandoffSlot) -> Sequence[Any]:
        turns = reading_turns()
        thought = {"type": "thinking", "thinking": "A-PRIVATE-THOUGHT", "signature": "A-SIGNATURE"}
        return [t.model_copy(update={"blocks": [thought, *t.blocks]}) for t in turns]

    await _record(kit, tmp_path, "hand", script)
    (replayed,) = (await _replay(kit, tmp_path, "hand")).records

    assert replayed.failure is None
    written = _every_byte(tmp_path)
    assert b"A-PRIVATE-THOUGHT" not in written
    assert b"A-SIGNATURE" not in written
