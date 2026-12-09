"""Eval recordings: one file per draft slot, replayed only while the prompt and request match."""

import asyncio
import json
from decimal import Decimal
from pathlib import Path

import nursing_evals.__main__ as cli
import pytest
from nursing_core.domain.errors import BilledError, InvalidModelOutput, ModelRefused, ReplayMissing
from nursing_core.domain.facility import Locale, NoteFormat
from nursing_core.domain.glossary import GlossaryContext, GlossaryMatch
from nursing_core.domain.model_output import DraftRequest, ProviderResult, request_payload
from nursing_core.domain.notes import GenerationInfo
from nursing_core.glossary.seed import load_glossary
from nursing_core.prompts import prompt_sha256
from nursing_evals.cases import load_cases
from nursing_evals.echo import CapturingEcho, EchoProvider
from nursing_evals.recordings import (
    RECORDINGS_DIR,
    EvalReplayProvider,
    RecordingProvider,
    recording_path,
    save_eval_recording,
)
from nursing_evals.results import DraftSlot, RunConfig, load_results
from nursing_evals.runner import run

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
async def test_a_retrieved_arm_replays_only_the_glossary_it_recorded(tmp_path: Path) -> None:
    config = RunConfig(provider="replay", prompt_version="fdar-v2", glossary="retrieved")
    bp = GlossaryContext(term="bp", meanings=("blood pressure",), ambiguous=False)
    sent = _request(prompt_version="fdar-v2", glossary=[bp])
    save_eval_recording(tmp_path, config, SLOT, sent, await _result(sent))
    replayed = await EvalReplayProvider(tmp_path, config).draft(SLOT, sent)
    assert replayed.generation.provider == "replay"
    # A glossary left out or changed is a changed request, like a changed note.
    changed = bp.model_copy(update={"meanings": ("blood pressure, in mmHg",)})
    for glossary in ([], [changed]):
        with pytest.raises(ReplayMissing, match="the request has changed"):
            await EvalReplayProvider(tmp_path, config).draft(
                SLOT, _request(prompt_version="fdar-v2", glossary=glossary)
            )
    with pytest.raises(ReplayMissing, match="the request has changed"):
        await EvalReplayProvider(tmp_path, config).draft(
            SLOT, _request("other", prompt_version="fdar-v2", glossary=[bp])
        )


class _PerNote:
    """A search whose hits depend on the note: each new text it is asked about gets the next two
    of its entries, in turn, so no two notes of a case are sent the same glossary."""

    def __init__(self, *entry_ids: str) -> None:
        seed = {entry.id: entry for entry in load_glossary().terms}
        self._entries = [seed[i] for i in entry_ids]
        self._given: dict[str, list[GlossaryMatch]] = {}

    async def retrieve(self, redacted_text: str, locale: Locale) -> list[GlossaryMatch]:
        if redacted_text not in self._given:
            n = len(self._given)
            pair = [self._entries[(n + i) % len(self._entries)] for i in (0, 1)]
            self._given[redacted_text] = [
                GlossaryMatch(entry=entry, legs=frozenset({"exact"}), score=1.0, spans=())
                for entry in pair
            ]
        return self._given[redacted_text]


RETRIEVED = RunConfig(provider="fake", prompt_version="fdar-v2", glossary="retrieved")
HILO, C_O, PR = "G045", "G001", "G010"


async def _record_retrieved_arm(root: Path, case_id: str) -> list[Path]:
    """Record a retrieved arm of one case; return its recordings, one per note."""
    case = next(c for c in load_cases() if c.id == case_id)
    recorder = RecordingProvider(CapturingEcho(), root, RETRIEVED)
    await run(RETRIEVED, [case], provider=recorder, retriever=_PerNote(HILO, C_O, PR))
    return [
        recording_path(root, RETRIEVED, DraftSlot(case_id=case_id, note_index=i, repeat=1))
        for i in range(len(case.notes))
    ]


def _replay_retrieved(root: Path, out: Path, monkeypatch: pytest.MonkeyPatch) -> list[DraftRequest]:
    """Replay the retrieved arm of GC-14 from the command line; return the requests replayed."""
    seen: list[DraftRequest] = []

    class _Watched(EvalReplayProvider):
        async def draft(self, slot: DraftSlot, request: DraftRequest) -> ProviderResult:
            seen.append(request)
            return await super().draft(slot, request)

    monkeypatch.setattr(cli, "EvalReplayProvider", _Watched)
    args = ["--prompt", "fdar-v2", "--glossary", "retrieved", "--cases", "GC-14"]
    code = cli.main(
        ["run", "--provider", "replay", *args, "--recordings", str(root), "--out", str(out)]
    )
    assert code == 0
    return seen


@pytest.mark.asyncio
async def test_cli_replays_a_retrieved_arm_with_its_recorded_glossary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    paths = await _record_retrieved_arm(tmp_path / "recordings", "GC-14")
    recorded = [json.loads(p.read_text(encoding="utf-8"))["request"] for p in paths]
    # Each note was sent its own glossary, so a replay that ignored the note would show.
    assert len({json.dumps(r["glossary"]) for r in recorded}) == len(recorded) == 3
    seen = await asyncio.to_thread(
        _replay_retrieved, tmp_path / "recordings", tmp_path / "out", monkeypatch
    )
    assert "failures: 0" in capsys.readouterr().out
    assert [request_payload(r).get("glossary") for r in seen] == [r["glossary"] for r in recorded]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["meaning", "term"])
async def test_a_retrieved_replay_whose_glossary_differs_from_its_recording_is_a_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    # As if the seed had changed since the recording: an entry now means something else, or the
    # seed no longer has a term the recording sent. Replay builds today's glossary, which differs.
    for path in await _record_retrieved_arm(tmp_path / "recordings", "GC-14"):
        stored = json.loads(path.read_text(encoding="utf-8"))
        first = stored["request"]["glossary"][0]
        if change == "meaning":
            first["meanings"] = ["a meaning the seed no longer gives"]
        else:
            first["term"] = "no-such-term"
        path.write_text(json.dumps(stored), encoding="utf-8")
    await asyncio.to_thread(
        _replay_retrieved, tmp_path / "recordings", tmp_path / "out", monkeypatch
    )
    (results,) = (tmp_path / "out").glob("*.json")
    failures = [r.failure or "" for r in load_results(results).records]
    assert len(failures) == 3
    assert all("needs a recorded run" in f and "the request has changed" in f for f in failures), (
        failures
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["truncated", "no locale"])
async def test_an_unreadable_recording_fails_its_own_slot_and_the_retrieved_replay_goes_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str
) -> None:
    paths = await _record_retrieved_arm(tmp_path / "recordings", "GC-14")
    broken = paths[1]
    if damage == "truncated":
        broken.write_text(broken.read_text(encoding="utf-8")[:40], encoding="utf-8")
    else:
        stored = json.loads(broken.read_text(encoding="utf-8"))
        del stored["request"]["locale"]
        broken.write_text(json.dumps(stored), encoding="utf-8")
    await asyncio.to_thread(
        _replay_retrieved, tmp_path / "recordings", tmp_path / "out", monkeypatch
    )
    (results,) = (tmp_path / "out").glob("*.json")
    records = load_results(results).records
    assert [r.failure is None for r in records] == [True, False, True]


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
