"""Eval recordings: one file per draft slot, replayed only while the prompt and request match."""

import json
from decimal import Decimal
from pathlib import Path

import pytest
from nursing_core.domain.errors import BilledError, InvalidModelOutput, ModelRefused, ReplayMissing
from nursing_core.domain.facility import Locale, NoteFormat
from nursing_core.domain.glossary import GlossaryContext
from nursing_core.domain.model_output import DraftRequest, ProviderResult, request_payload
from nursing_core.domain.notes import GenerationInfo
from nursing_core.prompts import prompt_sha256
from nursing_evals.echo import CapturingEcho, EchoProvider
from nursing_evals.recordings import (
    RECORDINGS_DIR,
    EvalReplayProvider,
    RecordingProvider,
    recording_path,
    save_eval_recording,
)
from nursing_evals.results import DraftSlot, RunConfig

SLOT = DraftSlot(case_id="GC-01", note_index=0, repeat=1)


def _request(text: str = "BP 110/70, PR 78.", **changes: object) -> DraftRequest:
    base = DraftRequest(
        redacted_text=text,
        note_format=NoteFormat.FDAR,
        locale=Locale.EN_PH,
        prompt_version="fdar-v1",
    )
    return base.model_copy(update=changes)


def generation() -> GenerationInfo:
    return GenerationInfo(
        provider="anthropic",
        model="claude-opus-5-5",
        prompt_version="fdar-v1",
        input_tokens=100,
        output_tokens=50,
        cost_usd=Decimal("0.01"),
        latency_ms=900,
    )


async def _result(request: DraftRequest) -> ProviderResult:
    echoed = await EchoProvider().draft_fdar(request)
    return ProviderResult(output=echoed.output, generation=generation())


def test_default_folder_is_inside_evals() -> None:
    assert RECORDINGS_DIR.name == "recordings"
    assert RECORDINGS_DIR.parent.name == "evals"


def test_layout_is_model_prompt_glossary_then_slot(tmp_path: Path) -> None:
    config = RunConfig(provider="fake", prompt_version="fdar-v2", glossary="whole")
    assert recording_path(tmp_path, config, SLOT) == (
        tmp_path / "claude-opus-5-5" / "fdar-v2" / "whole" / "GC-01-n0-r1.json"
    )


@pytest.mark.asyncio
async def test_saved_file_holds_the_hash_the_request_and_the_result(tmp_path: Path) -> None:
    config = RunConfig(provider="fake", effort="high")
    request = _request()
    result = await _result(request)
    path = save_eval_recording(tmp_path, config, SLOT, request, result)
    text = path.read_text(encoding="utf-8")
    assert text.endswith("\n")
    stored = json.loads(text)
    assert stored["prompt_sha256"] == prompt_sha256("fdar-v1")
    assert (stored["model"], stored["effort"], stored["prompt_version"]) == (
        "claude-opus-5-5",
        "high",
        "fdar-v1",
    )
    assert stored["slot"] == {"case_id": "GC-01", "note_index": 0, "repeat": 1}
    assert stored["request"] == request_payload(request)
    assert stored["result"] == result.model_dump(mode="json")


@pytest.mark.asyncio
async def test_replay_returns_the_recorded_draft_at_no_cost(tmp_path: Path) -> None:
    config = RunConfig(provider="replay")
    request = _request()
    result = await _result(request)
    save_eval_recording(tmp_path, config, SLOT, request, result)
    replayed = await EvalReplayProvider(tmp_path, config).draft(SLOT, request)
    assert replayed.output == result.output
    assert replayed.generation.provider == "replay"
    assert replayed.generation.cost_usd == Decimal(0)
    assert replayed.generation.latency_ms == 0
    assert replayed.generation.input_tokens == 100


@pytest.mark.asyncio
async def test_replay_without_a_file_says_it_needs_a_recorded_run(tmp_path: Path) -> None:
    provider = EvalReplayProvider(tmp_path, RunConfig(provider="replay"))
    with pytest.raises(ReplayMissing, match=r"needs a recorded run: .*GC-01-n0-r1"):
        await provider.draft(SLOT, _request())


@pytest.mark.asyncio
async def test_replay_refuses_a_changed_prompt_hash(tmp_path: Path) -> None:
    config = RunConfig(provider="replay")
    request = _request()
    path = save_eval_recording(tmp_path, config, SLOT, request, await _result(request))
    stored = json.loads(path.read_text(encoding="utf-8"))
    stored["prompt_sha256"] = "0" * 64
    path.write_text(json.dumps(stored), encoding="utf-8")
    with pytest.raises(ReplayMissing, match="needs a recorded run"):
        await EvalReplayProvider(tmp_path, config).draft(SLOT, request)


@pytest.mark.asyncio
async def test_replay_refuses_a_changed_request(tmp_path: Path) -> None:
    config = RunConfig(provider="replay")
    request = _request()
    save_eval_recording(tmp_path, config, SLOT, request, await _result(request))
    with pytest.raises(ReplayMissing, match="needs a recorded run"):
        await EvalReplayProvider(tmp_path, config).draft(SLOT, _request("BP 120/80, PR 78."))


@pytest.mark.parametrize("field", ["model", "effort"])
@pytest.mark.asyncio
async def test_replay_refuses_another_model_or_effort(tmp_path: Path, field: str) -> None:
    config = RunConfig(provider="replay")
    request = _request()
    path = save_eval_recording(tmp_path, config, SLOT, request, await _result(request))
    stored = json.loads(path.read_text(encoding="utf-8"))
    stored[field] = "other"
    path.write_text(json.dumps(stored), encoding="utf-8")
    with pytest.raises(ReplayMissing, match="needs a recorded run"):
        await EvalReplayProvider(tmp_path, config).draft(SLOT, request)


@pytest.mark.asyncio
async def test_retrieved_arm_replays_whatever_glossary_was_recorded(tmp_path: Path) -> None:
    config = RunConfig(provider="replay", prompt_version="fdar-v2", glossary="retrieved")
    sent = _request(
        prompt_version="fdar-v2",
        glossary=[GlossaryContext(term="bp", meanings=("blood pressure",), ambiguous=False)],
    )
    save_eval_recording(tmp_path, config, SLOT, sent, await _result(sent))
    # The run does not search again, so the request arrives without the glossary.
    bare = _request(prompt_version="fdar-v2")
    replayed = await EvalReplayProvider(tmp_path, config).draft(SLOT, bare)
    assert replayed.generation.provider == "replay"
    # ... but the note itself must still be the one recorded.
    with pytest.raises(ReplayMissing):
        await EvalReplayProvider(tmp_path, config).draft(
            SLOT, _request("other", prompt_version="fdar-v2")
        )


@pytest.mark.asyncio
async def test_recording_provider_saves_every_answer(tmp_path: Path) -> None:
    capture = CapturingEcho()
    config = RunConfig(provider="fake")
    request = _request()
    recorder = RecordingProvider(capture, tmp_path, config)
    result = await recorder.draft(SLOT, request)
    assert capture.calls == [(SLOT, request)]
    saved = recording_path(tmp_path, config, SLOT)
    assert json.loads(saved.read_text(encoding="utf-8"))["result"] == result.model_dump(mode="json")


class _Billed:
    """An eval provider whose answer was billed."""

    async def draft(self, slot: DraftSlot, request: DraftRequest) -> ProviderResult:
        return await _result(request)


@pytest.mark.asyncio
async def test_a_recording_that_cannot_be_saved_still_carries_the_answers_cost(
    tmp_path: Path,
) -> None:
    blocked = tmp_path / "recordings"
    blocked.write_text("a file where a folder should be", encoding="utf-8")
    recorder = RecordingProvider(_Billed(), blocked, RunConfig(provider="anthropic"))
    with pytest.raises(BilledError) as caught:
        await recorder.draft(SLOT, _request())
    assert caught.value.generation == generation()
    assert type(caught.value).__name__ == "RecordingNotSaved"
    assert str(blocked) not in str(caught.value)  # no path in the message


class _Refuses:
    """An eval provider whose answer was billed and then refused."""

    def __init__(self, error: type[BilledError]) -> None:
        self.error = error

    async def draft(self, slot: DraftSlot, request: DraftRequest) -> ProviderResult:
        raise self.error("the model refused", generation=generation())


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [ModelRefused, InvalidModelOutput])
async def test_a_billed_failure_is_recorded_and_replays_as_the_same_error(
    tmp_path: Path, error: type[BilledError]
) -> None:
    config = RunConfig(provider="fake", prompt_version="fdar-v1")
    request = _request()
    with pytest.raises(error):
        await RecordingProvider(_Refuses(error), tmp_path, config).draft(SLOT, request)  # type: ignore[arg-type]
    path = recording_path(tmp_path, config, SLOT)
    assert path.is_file(), "a billed failure leaves a failure recording"
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored["prompt_sha256"] == prompt_sha256("fdar-v1")
    assert stored["failure"]["type"] == error.__name__
    assert "result" not in stored

    with pytest.raises(error, match="the model refused") as caught:
        await EvalReplayProvider(tmp_path, config).draft(SLOT, request)
    assert type(caught.value) is error
    replayed = caught.value.generation
    assert replayed is not None
    assert replayed.provider == "replay"
    assert replayed.cost_usd == Decimal(0)
    assert replayed.input_tokens == generation().input_tokens


@pytest.mark.asyncio
async def test_a_failure_recording_is_stale_when_the_request_changes(tmp_path: Path) -> None:
    config = RunConfig(provider="fake", prompt_version="fdar-v1")
    with pytest.raises(ModelRefused):
        await RecordingProvider(_Refuses(ModelRefused), tmp_path, config).draft(  # type: ignore[arg-type]
            SLOT, _request()
        )
    assert recording_path(tmp_path, config, SLOT).is_file()
    with pytest.raises(ReplayMissing, match="the request has changed"):
        await EvalReplayProvider(tmp_path, config).draft(SLOT, _request("another note"))
