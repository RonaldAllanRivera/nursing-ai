"""Eval recordings: one file per draft slot, so a run can be replayed later at no cost.

A recording stores the prompt's hash, the model, the effort and the exact request. Replay answers
only when all of them still match; otherwise the run "needs a recorded run" again.
"""

import json
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from nursing_core.domain.errors import BilledError, InvalidModelOutput, ModelRefused, ReplayMissing
from nursing_core.domain.model_output import DraftRequest, ProviderResult, request_payload
from nursing_core.domain.notes import GenerationInfo
from nursing_core.prompts import prompt_sha256

from nursing_evals.results import DraftSlot, RunConfig, arm_key

if TYPE_CHECKING:
    from nursing_evals.runner import EvalProvider

RECORDINGS_DIR: Final = Path(__file__).resolve().parents[2] / "recordings"
_GLOSSARY_FIELDS: Final = ("glossary", "glossary_whole")
# The billed failures a slot can end in; each is recorded, so the slot replays as the same error.
_BILLED_FAILURES: Final[dict[str, type[BilledError]]] = {
    "ModelRefused": ModelRefused,
    "InvalidModelOutput": InvalidModelOutput,
}


class RecordingNotSaved(BilledError):
    """An answer was billed but its recording could not be written; it carries its cost."""


def writes_recordings(config: RunConfig) -> bool:
    """Only a full arm run writes recordings: a batch run, or a synchronous run of every case
    that is not a timing sample. Any other run (a timing sample, a run of chosen cases) keeps its
    records in its results file but never replaces the arm's recordings, which the gate replays."""
    return config.batch or (config.latency_sample == 0 and not config.case_ids)


def recording_path(root: Path, config: RunConfig, slot: DraftSlot) -> Path:
    return root / config.model / config.prompt_version / config.glossary / f"{slot.custom_id}.json"


def _write_recording(
    root: Path,
    config: RunConfig,
    slot: DraftSlot,
    request: DraftRequest,
    outcome: dict[str, Any],
) -> Path:
    document = {
        "slot": slot.model_dump(mode="json"),
        "model": config.model,
        "effort": config.effort,
        "prompt_version": config.prompt_version,
        "prompt_sha256": prompt_sha256(config.prompt_version),
        "request": request_payload(request),
        **outcome,
    }
    path = recording_path(root, config, slot)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(document, sort_keys=True, indent=2, ensure_ascii=False) + "\n"
    path.write_text(text, encoding="utf-8")
    return path


def save_eval_recording(
    root: Path, config: RunConfig, slot: DraftSlot, request: DraftRequest, result: ProviderResult
) -> Path:
    return _write_recording(root, config, slot, request, {"result": result.model_dump(mode="json")})


def save_failure_recording(
    root: Path, config: RunConfig, slot: DraftSlot, request: DraftRequest, error: BilledError
) -> Path:
    """A slot whose answer was billed and then rejected: the error is what replay gives back."""
    generation = error.generation
    failure = {
        "type": type(error).__name__,
        "message": str(error),
        "generation": None if generation is None else generation.model_dump(mode="json"),
    }
    return _write_recording(root, config, slot, request, {"failure": failure})


def _without_glossary(payload: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in payload.items() if k not in _GLOSSARY_FIELDS}


def _free(generation: GenerationInfo) -> GenerationInfo:
    return generation.model_copy(
        update={"provider": "replay", "cost_usd": Decimal(0), "latency_ms": 0}
    )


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
        if "failure" in stored:
            raise self._recorded_failure(stored["failure"])
        answer = ProviderResult.model_validate(stored["result"])
        return ProviderResult(output=answer.output, generation=_free(answer.generation))

    def _recorded_failure(self, failure: dict[str, Any]) -> Exception:
        error_class = _BILLED_FAILURES.get(failure["type"])
        if error_class is None:
            return ValueError(
                f"the recording holds a failure of an unknown kind: {failure['type']}"
            )
        stored = failure["generation"]
        generation = None if stored is None else _free(GenerationInfo.model_validate(stored))
        return error_class(failure["message"], generation=generation)


class RecordingProvider:
    """Wraps another provider and saves every answer it gets as a recording."""

    def __init__(self, inner: "EvalProvider", root: Path, config: RunConfig) -> None:
        self.inner = inner
        self.root = root
        self.config = config

    async def draft(self, slot: DraftSlot, request: DraftRequest) -> ProviderResult:
        try:
            result = await self.inner.draft(slot, request)
        except BilledError as err:
            if type(err).__name__ in _BILLED_FAILURES:
                try:
                    save_failure_recording(self.root, self.config, slot, request, err)
                except Exception:
                    msg = "the failure could not be saved as a recording"
                    raise RecordingNotSaved(msg, generation=err.generation) from None
            raise
        try:
            save_eval_recording(self.root, self.config, slot, request, result)
        except Exception as err:
            # The answer was billed: its cost goes with the failure, so it is still counted.
            msg = f"the answer could not be saved as a recording ({type(err).__name__})"
            raise RecordingNotSaved(msg, generation=result.generation) from None
        return result
