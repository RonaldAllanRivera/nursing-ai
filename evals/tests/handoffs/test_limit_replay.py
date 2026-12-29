"""A handoff stopped by its cost or time limit is complete, so it replaces the older recording; a
replay costs nothing and takes no time, so the manifest says how it ended. Also the two small ways
the money side of a live run could lose track."""

import asyncio
import json
from collections.abc import Sequence
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from nursing_core.agent.fakes import ScriptedAgentModel
from nursing_core.agent.loop import agent_opening
from nursing_core.domain.agent import AgentRequest, AgentStop
from nursing_evals.handoffs.money import HandoffBudget, reading_turns
from nursing_evals.handoffs.recordings import (
    MANIFEST,
    RecordingSlotModel,
    ReplaySlotModel,
    RunRecordings,
    slot_dir,
)
from nursing_evals.handoffs.results import Arm, HandoffConfig, HandoffResults, HandoffSlot
from nursing_evals.handoffs.runner import run_handoffs
from nursing_evals.money import Estimate, FakeUsageRepository, Priced, UsageLedger
from nursing_evals.recordings import RecordingNotSaved

AGENTS: tuple[Arm, ...] = ("hand", "langgraph")
SLOT = HandoffSlot(case_id="SB-01", repeat=1)
_NOW = datetime.fromisoformat("2026-11-30T09:00:00+00:00")


class _Clock:
    """Moves only when told to, so a run can pass its deadline without waiting."""

    def __init__(self) -> None:
        self.passed = timedelta()

    def now(self) -> datetime:
        return _NOW + self.passed


class _Slow(ScriptedAgentModel):
    def __init__(self, script: Sequence[Any], clock: _Clock) -> None:
        super().__init__(script)
        self._clock = clock

    async def turn(self, request: Any) -> Any:
        self._clock.passed += timedelta(seconds=50)
        return await super().turn(request)


def _config(arm: Arm) -> HandoffConfig:
    return HandoffConfig(provider="anthropic", arm=arm, case_ids=("SB-01",))


async def _record(kit: Any, root: Path, arm: Arm, stop: AgentStop) -> HandoffResults:
    """Two turns of tool calls, the second past the cost limit or the deadline."""
    clock = _Clock()
    turns = list(reading_turns()[:2])
    if stop is AgentStop.COST_CAP:
        dear = kit.generation(cost_usd=Decimal("0.03"))
        turns = [t.model_copy(update={"generation": dear}) for t in turns]
        model = ScriptedAgentModel(turns)
    else:
        model = _Slow(turns, clock)
    recorder = RunRecordings(root, _config(arm))

    def model_for(slot: HandoffSlot) -> RecordingSlotModel:
        return recorder.model_for(slot, model)

    return await run_handoffs(
        _config(arm),
        list(kit.cases.values()),
        model_for=model_for,
        handoff_saved=recorder.handoff_saved,
        clock=clock,
        git_commit=lambda: "abc123",
    )


async def _replay(kit: Any, root: Path, arm: Arm) -> HandoffResults:
    config = _config(arm)

    def model_for(slot: HandoffSlot) -> ReplaySlotModel:
        return ReplaySlotModel(root, config, slot)

    return await kit.run(arm, [], "SB-01", model_for=model_for)


def _manifest(root: Path, arm: Arm) -> dict[str, Any]:
    path = slot_dir(root, _config(arm), SLOT) / MANIFEST
    return json.loads(path.read_text(encoding="utf-8"))


def _turn_files(root: Path, arm: Arm) -> list[Path]:
    folder = slot_dir(root, _config(arm), SLOT)
    return [p for p in folder.glob("*.json") if p.name != MANIFEST]


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", [AgentStop.COST_CAP, AgentStop.DEADLINE])
@pytest.mark.parametrize("arm", AGENTS)
async def test_a_cost_or_time_stop_replays_as_the_same_stop(
    kit: Any, tmp_path: Path, arm: Arm, stop: AgentStop
) -> None:
    (made,) = (await _record(kit, tmp_path, arm, stop)).records
    assert (made.stop, made.steps) == (stop, 2)

    (replayed,) = (await _replay(kit, tmp_path, arm)).records

    assert _manifest(tmp_path, arm)["stop"] == stop.value
    assert replayed.failure == f"stopped: {stop.value}"
    assert (replayed.stop, replayed.steps, replayed.draft) == (stop, 2, None)
    assert replayed.tool_uses == made.tool_uses
    assert replayed.generation is not None
    assert replayed.generation.cost_usd == 0


@pytest.mark.asyncio
async def test_the_manifest_of_a_finished_draft_says_done(kit: Any, tmp_path: Path) -> None:
    recorder = RunRecordings(tmp_path, _config("hand"))
    model = ScriptedAgentModel(reading_turns())

    def model_for(slot: HandoffSlot) -> RecordingSlotModel:
        return recorder.model_for(slot, model)

    await kit.run("hand", [], "SB-01", model_for=model_for, handoff_saved=recorder.handoff_saved)

    assert _manifest(tmp_path, "hand")["stop"] == "done"


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", ["done", "step_cap", "token_cap", None])
async def test_turns_that_run_out_without_a_cost_or_time_stop_need_a_recorded_run(
    kit: Any, tmp_path: Path, stop: str | None
) -> None:
    await _record(kit, tmp_path, "hand", AgentStop.COST_CAP)
    path = slot_dir(tmp_path, _config("hand"), SLOT) / MANIFEST
    document = _manifest(tmp_path, "hand")
    document.pop("stop", None)
    path.write_text(json.dumps(document | ({"stop": stop} if stop else {})), encoding="utf-8")

    (record,) = (await _replay(kit, tmp_path, "hand")).records

    assert record.stop is None
    assert (record.failure or "").startswith("ReplayMissing: needs a recorded run")


@pytest.mark.asyncio
@pytest.mark.parametrize("arm", AGENTS)
async def test_a_stop_with_an_answer_left_unused_needs_a_recorded_run(
    kit: Any, tmp_path: Path, arm: Arm
) -> None:
    """A request that changed part way is not the recorded turns running out."""
    await _record(kit, tmp_path, arm, AgentStop.COST_CAP)
    folder = slot_dir(tmp_path, _config(arm), SLOT)
    second = next(
        p
        for p in _turn_files(tmp_path, arm)
        if len(json.loads(p.read_text())["request"]["messages"]) > 1
    )
    second.rename(folder / f"{'0' * 64}.json")

    (record,) = (await _replay(kit, tmp_path, arm)).records

    assert (record.failure or "").startswith("ReplayMissing: needs a recorded run")


@pytest.mark.asyncio
async def test_a_stop_with_no_recorded_answer_needs_a_recorded_run(
    kit: Any, tmp_path: Path
) -> None:
    await _record(kit, tmp_path, "hand", AgentStop.COST_CAP)
    for path in _turn_files(tmp_path, "hand"):
        path.unlink()

    (record,) = (await _replay(kit, tmp_path, "hand")).records

    assert (record.failure or "").startswith("ReplayMissing: needs a recorded run")


class _Interrupted(FakeUsageRepository):
    def __init__(self, error: type[BaseException]) -> None:
        super().__init__()
        self._error = error

    async def release(self, hold_id: Any) -> None:
        raise self._error


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [KeyboardInterrupt, asyncio.CancelledError])
async def test_an_interrupted_release_still_counts_the_hold_as_held(
    kit: Any, error: type[BaseException]
) -> None:
    item = Priced("SB-01-r1", Decimal("0.01"), Decimal("0.05"))
    got = Estimate(1, item.usd_expected, item.usd_worst, (item,))
    budget = HandoffBudget(
        UsageLedger(_Interrupted(error), Decimal(5)),
        got,
        lambda _: ScriptedAgentModel([kit.answer()]),
    )
    model = budget.model_for(SLOT)
    await model.turn(_a_request())

    with pytest.raises(error):
        await budget.handoff_ended(SLOT)

    assert budget.held == Decimal("0.05")
    assert budget.kept_holds == 0  # its bill is known: only the release did not happen


def _a_request() -> AgentRequest:
    return AgentRequest(prompt_version="handoff-v1", messages=(agent_opening(),), tools=())


@pytest.mark.asyncio
async def test_a_folder_that_cannot_be_tidied_does_not_hide_the_answers_cost(
    kit: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def cannot_write(*_args: Any) -> None:
        raise OSError("disk full")

    def cannot_list(_self: Path) -> Any:
        raise PermissionError("gone")

    monkeypatch.setattr("nursing_evals.handoffs.recordings.save_agent_recording", cannot_write)
    monkeypatch.setattr(Path, "iterdir", cannot_list)
    turn = kit.answer()
    model = RecordingSlotModel(ScriptedAgentModel([turn]), tmp_path, _config("hand"), SLOT)

    with pytest.raises(RecordingNotSaved) as caught:
        await model.turn(_a_request())

    assert caught.value.generation == turn.generation


def _in_order(root: Path, arm: Arm) -> list[Path]:
    """The turn files, first to last: each request holds more messages than the one before."""
    return sorted(
        _turn_files(root, arm),
        key=lambda p: len(json.loads(p.read_text())["request"]["messages"]),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("lost", [0, -1], ids=["first", "last"])
@pytest.mark.parametrize("arm", AGENTS)
async def test_a_lost_turn_of_a_stopped_handoff_needs_a_recorded_run(
    kit: Any, tmp_path: Path, arm: Arm, lost: int
) -> None:
    await _record(kit, tmp_path, arm, AgentStop.COST_CAP)
    _in_order(tmp_path, arm)[lost].unlink()

    (record,) = (await _replay(kit, tmp_path, arm)).records

    assert record.stop is None
    assert (record.failure or "").startswith("ReplayMissing: needs a recorded run")


@pytest.mark.asyncio
@pytest.mark.parametrize("arm", AGENTS)
async def test_a_lost_middle_turn_needs_a_recorded_run(kit: Any, tmp_path: Path, arm: Arm) -> None:
    cost = kit.generation(cost_usd=Decimal("0.02"))  # the third turn passes the cost limit
    turns = [t.model_copy(update={"generation": cost}) for t in reading_turns()[:3]]
    recorder = RunRecordings(tmp_path, _config(arm))

    def model_for(slot: HandoffSlot) -> RecordingSlotModel:
        return recorder.model_for(slot, ScriptedAgentModel(turns))

    await kit.run(arm, [], "SB-01", model_for=model_for, handoff_saved=recorder.handoff_saved)
    assert len(_turn_files(tmp_path, arm)) == 3
    _in_order(tmp_path, arm)[1].unlink()

    (record,) = (await _replay(kit, tmp_path, arm)).records

    assert record.stop is None
    assert (record.failure or "").startswith("ReplayMissing: needs a recorded run")


@pytest.mark.asyncio
async def test_the_manifest_counts_the_recorded_turns(kit: Any, tmp_path: Path) -> None:
    await _record(kit, tmp_path, "hand", AgentStop.COST_CAP)

    assert _manifest(tmp_path, "hand")["turns"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("turns", [None, 1, 3, "2", True])
async def test_a_missing_or_wrong_turn_count_needs_a_recorded_run(
    kit: Any, tmp_path: Path, turns: object
) -> None:
    await _record(kit, tmp_path, "hand", AgentStop.COST_CAP)
    document: dict[str, Any] = dict(_manifest(tmp_path, "hand"))
    document.pop("turns", None)
    if turns is not None:
        document["turns"] = turns
    path = slot_dir(tmp_path, _config("hand"), SLOT) / MANIFEST
    path.write_text(json.dumps(document), encoding="utf-8")

    (record,) = (await _replay(kit, tmp_path, "hand")).records

    assert (record.failure or "").startswith("ReplayMissing: needs a recorded run")
