"""Handoff recordings: a folder per handoff, so a run can be replayed later at no cost.

A folder holds core's agent recordings (one file per turn, named by the request's hash, without
thinking blocks) and a manifest, `slot.json`. Each handoff has its own folder because repeats of a
case send the same first request. The manifest holds what the request's hash does not cover, the
tools' texts above all, so a change to any of it "needs a recorded run".

A re-recorded handoff keeps its old folder until its first new answer arrives, so a handoff that
is refused or cancelled destroys nothing.
"""

import json
import shutil
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any, Final

from nursing_core.domain.agent import AgentRequest, AgentTurn
from nursing_core.domain.errors import BilledError, ReplayMissing
from nursing_core.ports import AgentModel
from nursing_core.prompts import prompt_sha256
from nursing_core.providers.replay_agent import (
    ReplayAgentModel,
    agent_replay_key,
    save_agent_recording,
)

from nursing_evals.handoffs.results import HandoffConfig, HandoffSlot, handoff_tools_sha256
from nursing_evals.recordings import (
    BILLED_FAILURES,
    RecordingNotSaved,
    failure_document,
    recorded_failure,
)

HANDOFF_RECORDINGS_DIR: Final = Path(__file__).resolve().parents[3] / "handoff_recordings"
MANIFEST: Final = "slot.json"


def handoff_arm_key(config: HandoffConfig) -> str:
    return f"{config.model}/{config.prompt_version}/{config.arm}"


def slot_dir(root: Path, config: HandoffConfig, slot: HandoffSlot) -> Path:
    return root / config.model / config.prompt_version / config.arm / slot.custom_id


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
        self._replaced = False

    async def turn(self, request: AgentRequest) -> AgentTurn:
        model = self._config.model
        try:
            turn = await self._inner.turn(request)
        except BilledError as err:
            if type(err).__name__ in BILLED_FAILURES:
                name = f"{agent_replay_key(request, model)}.json"
                document = {"failure": failure_document(err)}
                self._save(err.generation, lambda folder: _write_json(folder / name, document))
            raise
        self._save(
            turn.generation,
            lambda folder: save_agent_recording(request, turn, folder, model),
        )
        return turn

    def _save(self, generation: Any, write: Callable[[Path], object]) -> None:
        try:
            if self._replaced:
                write(self._folder)
            else:
                self._replace(write)
        except Exception as err:
            msg = f"the answer could not be saved as a recording ({type(err).__name__})"
            raise RecordingNotSaved(msg, generation=generation) from None

    def _replace(self, write: Callable[[Path], object]) -> None:
        """The first new answer: a folder with it and its manifest is made beside the old one,
        and only then takes its place."""
        parent = self._folder.parent
        parent.mkdir(parents=True, exist_ok=True)
        fresh = Path(
            tempfile.mkdtemp(dir=parent, prefix=f".{self._slot.custom_id}.", suffix=".new")
        )
        try:
            _write_json(fresh / MANIFEST, _manifest(self._config, self._slot))
            write(fresh)
            # The old folder is moved aside, not removed, until the new one is in its place.
            old = fresh.with_suffix(".old")
            if self._folder.exists():
                self._folder.replace(old)
            try:
                fresh.replace(self._folder)
            except OSError:
                if old.exists():
                    old.replace(self._folder)
                raise
            shutil.rmtree(old, ignore_errors=True)
        finally:
            shutil.rmtree(fresh, ignore_errors=True)  # gone already, unless a write failed
        self._replaced = True


class ReplaySlotModel:
    """Answers one handoff from its folder, only while the manifest still matches."""

    def __init__(self, root: Path, config: HandoffConfig, slot: HandoffSlot) -> None:
        self._config = config
        self._slot = slot
        self._folder = slot_dir(root, config, slot)

    def _needs(self, why: str) -> ReplayMissing:
        return ReplayMissing(
            f"needs a recorded run: {handoff_arm_key(self._config)}/{self._slot.custom_id} ({why})"
        )

    def _check_manifest(self) -> None:
        path = self._folder / MANIFEST
        if not path.is_file():
            raise self._needs("no recording")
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

    async def turn(self, request: AgentRequest) -> AgentTurn:
        self._check_manifest()
        model = self._config.model
        path = self._folder / f"{agent_replay_key(request, model)}.json"
        if not path.is_file():
            raise self._needs("no recorded answer to this request")
        try:
            stored: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
            failure = stored.get("failure")
            if failure is None:
                return await ReplayAgentModel(self._folder, model).turn(request)
            error = recorded_failure(failure)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, ReplayMissing):
            raise self._needs("the recording can't be read") from None
        raise error
