"""Eval recordings: one file per draft slot, so a run can be replayed later at no cost.

A recording stores the prompt's hash, the model, the effort and the exact request. Replay answers
only when all of them still match; otherwise the run "needs a recorded run" again.
"""

import json
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from nursing_core.domain.errors import BilledError, ReplayMissing
from nursing_core.domain.model_output import DraftRequest, ProviderResult, request_payload
from nursing_core.prompts import prompt_sha256

from nursing_evals.results import DraftSlot, RunConfig, arm_key

if TYPE_CHECKING:
    from nursing_evals.runner import EvalProvider

RECORDINGS_DIR: Final = Path(__file__).resolve().parents[2] / "recordings"
_GLOSSARY_FIELDS: Final = ("glossary", "glossary_whole")


class RecordingNotSaved(BilledError):
    """An answer was billed but its recording could not be written; it carries its cost."""


def recording_path(root: Path, config: RunConfig, slot: DraftSlot) -> Path:
    return root / config.model / config.prompt_version / config.glossary / f"{slot.custom_id}.json"


def save_eval_recording(
    root: Path, config: RunConfig, slot: DraftSlot, request: DraftRequest, result: ProviderResult
) -> Path:
    document = {
        "slot": slot.model_dump(mode="json"),
        "model": config.model,
        "effort": config.effort,
        "prompt_version": config.prompt_version,
        "prompt_sha256": prompt_sha256(config.prompt_version),
        "request": request_payload(request),
        "result": result.model_dump(mode="json"),
    }
    path = recording_path(root, config, slot)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(document, sort_keys=True, indent=2, ensure_ascii=False) + "\n"
    path.write_text(text, encoding="utf-8")
    return path


def _without_glossary(payload: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in payload.items() if k not in _GLOSSARY_FIELDS}


class EvalReplayProvider:
    """Answers each slot from its recording. The recording is trusted only while the prompt, the
    model, the effort and the request are the ones that were recorded."""

    def __init__(self, root: Path, config: RunConfig) -> None:
        self.root = root
        self.config = config

    def _needs(self, slot: DraftSlot, why: str) -> ReplayMissing:
        return ReplayMissing(
            f"needs a recorded run: {arm_key(self.config)}/{slot.custom_id} ({why})"
        )

    async def draft(self, slot: DraftSlot, request: DraftRequest) -> ProviderResult:
        path = recording_path(self.root, self.config, slot)
        if not path.is_file():
            raise self._needs(slot, "no recording")
        stored: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
        version = self.config.prompt_version
        if stored.get("prompt_sha256") != prompt_sha256(version):
            raise self._needs(slot, "the prompt has changed")
        if stored.get("model") != self.config.model or stored.get("effort") != self.config.effort:
            raise self._needs(slot, "another model or effort")
        recorded = stored["request"]
        sent = request_payload(request)
        if self.config.glossary == "retrieved":
            # The search is not run again: the recording holds the entries that were sent.
            recorded, sent = _without_glossary(recorded), _without_glossary(sent)
        if recorded != sent:
            raise self._needs(slot, "the request has changed")
        answer = ProviderResult.model_validate(stored["result"])
        generation = answer.generation.model_copy(
            update={"provider": "replay", "cost_usd": Decimal(0), "latency_ms": 0}
        )
        return ProviderResult(output=answer.output, generation=generation)


class RecordingProvider:
    """Wraps another provider and saves every answer it gets as a recording."""

    def __init__(self, inner: "EvalProvider", root: Path, config: RunConfig) -> None:
        self.inner = inner
        self.root = root
        self.config = config

    async def draft(self, slot: DraftSlot, request: DraftRequest) -> ProviderResult:
        result = await self.inner.draft(slot, request)
        try:
            save_eval_recording(self.root, self.config, slot, request, result)
        except Exception as err:
            # The answer was billed: its cost goes with the failure, so it is still counted.
            msg = f"the answer could not be saved as a recording ({type(err).__name__})"
            raise RecordingNotSaved(msg, generation=result.generation) from None
        return result
