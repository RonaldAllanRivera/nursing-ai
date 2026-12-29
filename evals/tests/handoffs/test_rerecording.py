"""Re-recording a handoff: the old recording stands until the new handoff is complete, and no
paid answer is deleted, however the run ends."""

import asyncio
from collections.abc import Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from nursing_core.agent.fakes import ScriptedAgentModel
from nursing_core.domain.errors import ModelRefused, ProviderUnavailable
from nursing_core.providers.replay_agent import save_agent_recording
from nursing_evals.handoffs import recordings
from nursing_evals.handoffs.money import HandoffBudget, reading_turns
from nursing_evals.handoffs.recordings import ReplaySlotModel, RunRecordings, slot_dir
from nursing_evals.handoffs.results import Arm, HandoffConfig, HandoffResults, HandoffSlot
from nursing_evals.money import Estimate, FakeUsageRepository, Priced, UsageLedger

AGENTS: tuple[Arm, ...] = ("hand", "langgraph")
SLOT = HandoffSlot(case_id="SB-01", repeat=1)


def _config(arm: Arm) -> HandoffConfig:
    return HandoffConfig(provider="anthropic", arm=arm)


async def _record(
    kit: Any, root: Path, arm: Arm, model: Any, *, repo: FakeUsageRepository | None = None
) -> HandoffResults:
    """One recording run of SB-01, under a budget when a usage table is given."""
    recorder = RunRecordings(root, _config(arm))

    def model_of(slot: HandoffSlot) -> Any:
        return recorder.model_for(slot, model)

    options: dict[str, Any] = {"model_for": model_of, "handoff_saved": recorder.handoff_saved}
    if repo is not None:
        item = Priced("SB-01-r1", Decimal("0.01"), Decimal("0.05"))
        got = Estimate(1, item.usd_expected, item.usd_worst, (item,))
        budget = HandoffBudget(UsageLedger(repo, Decimal(5)), got, model_of)
        options |= {"model_for": budget.model_for, "handoff_ended": budget.handoff_ended}
    return await kit.run(arm, [], "SB-01", **options)


async def _replays(kit: Any, root: Path, arm: Arm) -> str | None:
    """The failure of a replay of SB-01; None when it replays."""

    def model_for(slot: HandoffSlot) -> ReplaySlotModel:
        return ReplaySlotModel(root, _config(arm), slot)

    results = await kit.run(arm, [], "SB-01", model_for=model_for)
    return results.records[0].failure


def _files(folder: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in folder.iterdir()}


def _new_turns(kit: Any) -> list[Any]:
    """The agent's four turns with other answers' usage, so their files differ from the old."""
    return [
        t.model_copy(update={"generation": kit.generation(output_tokens=99)})
        for t in reading_turns()
    ]


class _Old:
    """A complete four-turn recording of SB-01, and what must stay true of it."""

    def __init__(self, root: Path, arm: Arm) -> None:
        self.root = root
        self.arm: Arm = arm
        self.folder = slot_dir(root, _config(arm), SLOT)
        self.files: dict[str, bytes] = {}

    async def record(self, kit: Any) -> None:
        await _record(kit, self.root, self.arm, ScriptedAgentModel(reading_turns()))
        self.files = _files(self.folder)
        assert len(self.files) == 5

    async def stands_beside(self, kit: Any, paid: int) -> None:
        assert _files(self.folder) == self.files
        assert await _replays(kit, self.root, self.arm) is None
        (side,) = [p for p in self.folder.parent.iterdir() if p != self.folder]
        assert side.name.startswith("SB-01-r1.partial-")
        answers = [p for p in side.iterdir() if p.name != "slot.json"]
        assert len(answers) == paid
        assert all(b'"output_tokens": 99' in p.read_bytes() for p in answers)


@pytest.mark.asyncio
@pytest.mark.parametrize("arm", AGENTS)
async def test_a_timeout_on_a_later_turn_keeps_the_old_recording(
    kit: Any, tmp_path: Path, arm: Arm
) -> None:
    old = _Old(tmp_path, arm)
    await old.record(kit)
    slow = ProviderUnavailable("the AI service did not answer in time")

    await _record(kit, tmp_path, arm, ScriptedAgentModel([_new_turns(kit)[0], slow]))

    await old.stands_beside(kit, paid=1)


@pytest.mark.asyncio
@pytest.mark.parametrize("arm", AGENTS)
async def test_a_cancelled_rerecording_keeps_the_old_recording(
    kit: Any, tmp_path: Path, arm: Arm
) -> None:
    old = _Old(tmp_path, arm)
    await old.record(kit)
    waiting = asyncio.Event()
    first = _new_turns(kit)[0]

    class StopsAnswering(ScriptedAgentModel):
        async def turn(self, request: Any) -> Any:
            if not self.requests:
                return await super().turn(request)
            waiting.set()
            await asyncio.Event().wait()

    run = asyncio.create_task(_record(kit, tmp_path, arm, StopsAnswering([first])))
    await waiting.wait()
    run.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run

    await old.stands_beside(kit, paid=1)


class _NoRecords(FakeUsageRepository):
    async def record(self, job_id: Any, generation: Any, at: Any) -> None:
        raise ConnectionError("no")


@pytest.mark.asyncio
@pytest.mark.parametrize("arm", AGENTS)
async def test_a_failed_usage_write_keeps_the_old_recording(
    kit: Any, tmp_path: Path, arm: Arm
) -> None:
    old = _Old(tmp_path, arm)
    await old.record(kit)

    await _record(kit, tmp_path, arm, ScriptedAgentModel(_new_turns(kit)), repo=_NoRecords())

    await old.stands_beside(kit, paid=1)


@pytest.mark.asyncio
@pytest.mark.parametrize("arm", AGENTS)
async def test_a_later_answer_that_cannot_be_saved_keeps_the_old_recording(
    kit: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, arm: Arm
) -> None:
    old = _Old(tmp_path, arm)
    await old.record(kit)
    real = save_agent_recording
    saves: list[int] = []

    def second_fails(*args: Any) -> Any:
        saves.append(1)
        if len(saves) == 2:
            raise OSError("disk full")
        return real(*args)

    with monkeypatch.context() as patched:
        patched.setattr(recordings, "save_agent_recording", second_fails)
        await _record(kit, tmp_path, arm, ScriptedAgentModel(_new_turns(kit)))

    await old.stands_beside(kit, paid=1)


@pytest.mark.asyncio
@pytest.mark.parametrize("arm", AGENTS)
@pytest.mark.parametrize("how", ["draft", "billed failure", "limit stop"])
async def test_a_complete_rerecording_takes_the_old_ones_place(
    kit: Any, tmp_path: Path, arm: Arm, how: str
) -> None:
    old = _Old(tmp_path, arm)
    await old.record(kit)
    script: Sequence[Any]
    if how == "draft":
        script, turns = [kit.answer(output_tokens=99)], 1
    elif how == "billed failure":
        refused = ModelRefused("declined", generation=kit.generation(output_tokens=99))
        script, turns = [_new_turns(kit)[0], refused], 2
    else:
        lookup = ("lookup_term", {"term": "NPO"})
        script, turns = [kit.calls(lookup, output_tokens=99) for _ in range(8)], 8

    (record,) = (await _record(kit, tmp_path, arm, ScriptedAgentModel(script))).records

    assert (record.stop is not None) == (how != "billed failure")
    # Eight identical requests can't happen: each turn's history is longer than the last.
    assert len(_files(old.folder)) == turns + 1
    assert [p.name for p in old.folder.parent.iterdir()] == ["SB-01-r1"]


@pytest.mark.asyncio
async def test_a_first_recording_that_does_not_complete_is_kept_aside_and_named(
    kit: Any, tmp_path: Path
) -> None:
    slow = ProviderUnavailable("the AI service did not answer in time")

    await _record(kit, tmp_path, "hand", ScriptedAgentModel([reading_turns()[0], slow]))

    folder = slot_dir(tmp_path, _config("hand"), SLOT)
    (side,) = folder.parent.iterdir()
    assert side.name.startswith("SB-01-r1.partial-")
    failure = await _replays(kit, tmp_path, "hand")
    assert failure is not None
    assert "needs a recorded run" in failure
    assert str(side) in failure


@pytest.mark.asyncio
@pytest.mark.parametrize("after", ["nothing moved", "the old one moved aside"])
@pytest.mark.parametrize("error", [KeyboardInterrupt, OSError])
async def test_an_interrupted_swap_restores_the_old_recording_and_loses_no_answer(
    kit: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    after: str,
    error: type[BaseException],
) -> None:
    old = _Old(tmp_path, "hand")
    await old.record(kit)
    real = Path.replace

    def interrupted(self: Path, target: Path) -> Path:
        taking_its_place = target == old.folder and ".partial-" in self.name
        moving_aside = self == old.folder
        if (after == "nothing moved" and moving_aside) or (
            after != "nothing moved" and taking_its_place
        ):
            raise error("interrupted")
        return real(self, target)

    with monkeypatch.context() as patched:
        patched.setattr(Path, "replace", interrupted)
        recorder = RunRecordings(tmp_path, _config("hand"))
        model = recorder.model_for(SLOT, ScriptedAgentModel([kit.answer(output_tokens=99)]))

        def model_for(slot: HandoffSlot) -> Any:
            return model

        results = await kit.run("hand", [], "SB-01", model_for=model_for)
        # A failed move is said in our words, with where the new answers are.
        raised = ValueError if error is OSError else error
        with pytest.raises(raised, match=r"SB-01-r1\.partial-" if error is OSError else None):
            recorder.handoff_saved(results)

    await old.stands_beside(kit, paid=1)


@pytest.mark.asyncio
async def test_a_slot_left_only_in_a_side_folder_is_named(kit: Any, tmp_path: Path) -> None:
    old = _Old(tmp_path, "hand")
    await old.record(kit)
    aside = old.folder.with_name("SB-01-r1.old-killed")
    old.folder.rename(aside)  # a run killed between the two renames

    failure = await _replays(kit, tmp_path, "hand")

    assert failure is not None
    assert str(aside) in failure
