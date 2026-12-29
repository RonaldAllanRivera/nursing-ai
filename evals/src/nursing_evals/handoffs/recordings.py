"""Handoff recordings: a folder per handoff, so a run can be replayed later at no cost.

A folder holds core's agent recordings (one file per turn, named by the request's hash, without
thinking blocks) and a manifest, `slot.json`. Each handoff has its own folder because repeats of a
case send the same first request. The manifest holds what the request's hash does not cover, the
tools' texts above all, so a change to any of it "needs a recorded run"; how many turns were
recorded, so that a lost file can't go unseen; and how the handoff ended, so that a stop a replay
can't reach by itself is given again.

New answers are written to a folder beside the handoff's own, `<case>-r<n>.partial-...`, which
replay never reads. It takes the old folder's place only when the handoff is complete (a draft, a
billed failure or a limit stop), so a handoff that dies part way destroys nothing, and no paid
answer is deleted.
"""

import contextlib
import json
import shutil
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any, Final

from nursing_core.domain.agent import AgentRequest, AgentStop, AgentTurn
from nursing_core.domain.errors import BilledError, ReplayMissing
from nursing_core.ports import AgentModel
from nursing_core.prompts import prompt_sha256
from nursing_core.providers.replay_agent import (
    ReplayAgentModel,
    agent_replay_key,
    save_agent_recording,
)

from nursing_evals.handoffs.results import (
    HandoffConfig,
    HandoffRecord,
    HandoffResults,
    HandoffSlot,
    handoff_tools_sha256,
)
from nursing_evals.handoffs.runner import RecordedStop
from nursing_evals.recordings import (
    BILLED_FAILURES,
    RecordingNotSaved,
    failure_document,
    recorded_failure,
)

HANDOFF_RECORDINGS_DIR: Final = Path(__file__).resolve().parents[3] / "handoff_recordings"
MANIFEST: Final = "slot.json"
# The stops that depend on money and time, which a replay has neither of.
_REPLAYED_STOPS: Final = (AgentStop.COST_CAP, AgentStop.DEADLINE)


def handoff_arm_key(config: HandoffConfig) -> str:
    return f"{config.model}/{config.prompt_version}/{config.arm}"


def arm_dir(root: Path, config: HandoffConfig) -> Path:
    return root / config.model / config.prompt_version / config.arm


def slot_dir(root: Path, config: HandoffConfig, slot: HandoffSlot) -> Path:
    return arm_dir(root, config) / slot.custom_id


def is_complete(record: HandoffRecord) -> bool:
    """Whether the handoff ran to an end that a replay can give again: a draft or a limit stop
    (both say why the run stopped; a cost or time stop is given again from the manifest), or a
    billed answer that was rejected."""
    rejected = tuple(f"{name}: " for name in BILLED_FAILURES)
    return record.stop is not None or (record.failure or "").startswith(rejected)


def _manifest(config: HandoffConfig, slot: HandoffSlot) -> dict[str, str]:
    return {
        "slot": slot.custom_id,
        "arm": config.arm,
        "model": config.model,
        "effort": config.effort,
        "prompt_version": config.prompt_version,
        "prompt_sha256": prompt_sha256(config.prompt_version),
        "tools_sha256": handoff_tools_sha256(),
    }


def _turn_files(folder: Path) -> set[str]:
    return {path.name for path in folder.glob("*.json")} - {MANIFEST}


def _write_json(path: Path, document: dict[str, Any]) -> None:
    text = json.dumps(document, sort_keys=True, indent=2, ensure_ascii=False) + "\n"
    path.write_text(text, encoding="utf-8")


class RecordingSlotModel:
    """Wraps the live model for one handoff: each answer is saved as it arrives, a billed failure
    too, then returned or raised unchanged. An answer that can't be saved raises
    `RecordingNotSaved`, which carries its cost."""

    def __init__(
        self, inner: AgentModel, root: Path, config: HandoffConfig, slot: HandoffSlot
    ) -> None:
        self._inner = inner
        self._config = config
        self._slot = slot
        self._folder = slot_dir(root, config, slot)
        self._partial: Path | None = None  # where the new answers are, until they are placed
        self._saved: set[str] = set()  # the turn files written there

    async def turn(self, request: AgentRequest) -> AgentTurn:
        model = self._config.model
        try:
            turn = await self._inner.turn(request)
        except BilledError as err:
            if type(err).__name__ in BILLED_FAILURES:
                name = f"{agent_replay_key(request, model)}.json"
                document = {"failure": failure_document(err)}
                self._save(
                    err.generation, name, lambda folder: _write_json(folder / name, document)
                )
            raise
        self._save(
            turn.generation,
            f"{agent_replay_key(request, model)}.json",
            lambda folder: save_agent_recording(request, turn, folder, model),
        )
        return turn

    def _save(self, generation: Any, name: str, write: Callable[[Path], object]) -> None:
        try:
            write(self._partial or self._new_folder())
        except Exception as err:
            self._drop_if_empty()
            msg = f"the answer could not be saved as a recording ({type(err).__name__})"
            raise RecordingNotSaved(msg, generation=generation) from None
        self._saved.add(name)

    def _new_folder(self) -> Path:
        parent = self._folder.parent
        parent.mkdir(parents=True, exist_ok=True)
        prefix = f"{self._slot.custom_id}.partial-"
        self._partial = Path(tempfile.mkdtemp(dir=parent, prefix=prefix))
        _write_json(self._partial / MANIFEST, _manifest(self._config, self._slot))
        return self._partial

    def _drop_if_empty(self) -> None:
        """A folder that holds no answer is nothing to keep. A folder that can't be read is left:
        an error here must not take the place of the one that carries the answer's cost."""
        with contextlib.suppress(OSError):
            if self._partial is not None and all(
                p.name == MANIFEST for p in self._partial.iterdir()
            ):
                shutil.rmtree(self._partial, ignore_errors=True)
                self._partial = None

    def settle(self, record: HandoffRecord) -> None:
        """Puts the new answers in the handoff's place if it is complete; else they stay beside
        it. The old folder is only moved aside until the new one is in, so whatever interrupts,
        one of the two is in place or both are on disk."""
        partial = self._partial
        if partial is None or not is_complete(record):
            return
        old = partial.with_name(partial.name.replace(".partial-", ".old-"))
        try:
            manifest: dict[str, Any] = dict(_manifest(self._config, self._slot))
            manifest["turns"] = len(self._saved)
            if record.stop is not None:
                manifest["stop"] = record.stop.value
            _write_json(partial / MANIFEST, manifest)
            if self._folder.exists():
                self._folder.replace(old)
            partial.replace(self._folder)
        except BaseException as err:
            if old.exists() and not self._folder.exists():
                old.replace(self._folder)
            if isinstance(err, OSError):
                msg = f"the new recording could not take its place and is in {partial}"
                raise ValueError(msg) from None
            raise
        self._partial = None
        shutil.rmtree(old, ignore_errors=True)


class RunRecordings:
    """The recorders of one live run. The model wrapper can't see a limit stop, so the run's saved
    results tell it which handoffs are complete."""

    def __init__(self, root: Path, config: HandoffConfig) -> None:
        self._root = root
        self._config = config
        self._open: dict[str, RecordingSlotModel] = {}

    def model_for(self, slot: HandoffSlot, inner: AgentModel) -> RecordingSlotModel:
        model = RecordingSlotModel(inner, self._root, self._config, slot)
        self._open[slot.custom_id] = model
        return model

    def handoff_saved(self, results: HandoffResults) -> None:
        record = results.records[-1]
        model = self._open.pop(record.custom_id, None)
        if model is not None:
            model.settle(record)


class ReplaySlotModel:
    """Answers one handoff from its folder, only while the manifest still matches."""

    def __init__(self, root: Path, config: HandoffConfig, slot: HandoffSlot) -> None:
        self._config = config
        self._slot = slot
        self._folder = slot_dir(root, config, slot)
        self._served: set[str] = set()  # the recorded turns this handoff was answered from

    def _needs(self, why: str) -> ReplayMissing:
        return ReplayMissing(
            f"needs a recorded run: {handoff_arm_key(self._config)}/{self._slot.custom_id} ({why})"
        )

    def _missing(self) -> str:
        """Why there is nothing to replay; a run that died may have left a copy beside."""
        beside = sorted(self._folder.parent.glob(f"{self._slot.custom_id}.*"))
        if self._folder.exists() or not beside:
            return "no recording"
        copies = ", ".join(str(path) for path in beside)
        return f"no recording; an unfinished or set-aside copy is in {copies}"

    def _ran_out(self) -> bool:
        """Whether every recorded answer has been given. One left over means a request changed."""
        return bool(self._served) and self._served == _turn_files(self._folder)

    def _check_manifest(self) -> dict[str, Any]:
        path = self._folder / MANIFEST
        if not path.is_file():
            raise self._needs(self._missing())
        try:
            stored: dict[str, Any] = dict(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError, TypeError):
            raise self._needs("the manifest can't be read") from None
        now = _manifest(self._config, self._slot)
        for names, why in (
            (("slot", "arm"), "the manifest is another slot's"),
            (("prompt_version", "prompt_sha256"), "the prompt has changed"),
            (("model", "effort"), "another model or effort"),
            (("tools_sha256",), "the tools have changed"),
        ):
            if any(stored.get(name) != now[name] for name in names):
                raise self._needs(why)
        turns = stored.get("turns")
        if type(turns) is not int or turns != len(_turn_files(self._folder)):
            raise self._needs("the recorded turns are not all there")
        return stored

    async def turn(self, request: AgentRequest) -> AgentTurn:
        stop = self._check_manifest().get("stop")
        model = self._config.model
        path = self._folder / f"{agent_replay_key(request, model)}.json"
        if not path.is_file():
            if stop in _REPLAYED_STOPS and self._ran_out():
                raise RecordedStop(AgentStop(stop))
            raise self._needs("no recorded answer to this request")
        self._served.add(path.name)
        try:
            stored: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
            failure = stored.get("failure")
            if failure is None:
                return await ReplayAgentModel(self._folder, model).turn(request)
            error = recorded_failure(failure)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, ReplayMissing):
            raise self._needs("the recording can't be read") from None
        raise error
