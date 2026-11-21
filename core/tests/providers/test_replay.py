"""Replay: recorded model output comes back at no cost, and a missing recording is an error."""

import json
from decimal import Decimal
from pathlib import Path

import pytest
from nursing_core.domain.errors import ReplayMissing
from nursing_core.domain.facility import Locale, NoteFormat
from nursing_core.domain.glossary import GlossaryContext
from nursing_core.domain.model_output import (
    DraftRequest,
    ModelFdarDraft,
    ModelFdarEntry,
    ModelLine,
    ProviderResult,
    request_payload,
)
from nursing_core.domain.notes import GenerationInfo
from nursing_core.ports import LlmProvider
from nursing_core.providers import replay
from nursing_core.providers.fake import FakeProvider
from nursing_core.providers.replay import (
    RECORDINGS_DIR,
    ReplayProvider,
    replay_key,
    save_recording,
)

OUTPUT = ModelFdarDraft(
    entries=[
        ModelFdarEntry(
            focus=ModelLine(text="Pain", source_quotes=[], own_wording=True),
            data=[ModelLine(text="Pain 6/10", source_quotes=["pain 6/10"], own_wording=False)],
            action=[],
            response=[],
        )
    ]
)


def _request(text: str = "pain 6/10", locale: Locale = Locale.EN_US) -> DraftRequest:
    return DraftRequest(
        redacted_text=text,
        note_format=NoteFormat.FDAR,
        locale=locale,
        prompt_version="fdar-v1",
    )


class _Recorded:
    """Answers like a live provider, with a model name and token counts to record."""

    async def draft_fdar(self, request: DraftRequest) -> ProviderResult:
        return ProviderResult(
            output=OUTPUT,
            generation=GenerationInfo(
                provider="anthropic",
                model="claude-opus-5-5",
                prompt_version=request.prompt_version,
                input_tokens=900,
                output_tokens=120,
                cost_usd=Decimal("0.006"),
                latency_ms=4200,
            ),
        )


async def _save(request: DraftRequest, provider: LlmProvider, out_dir: Path) -> Path:
    """Asks the provider once and saves its answer under the model replay looks up."""
    return save_recording(request, await provider.draft_fdar(request), out_dir, "claude-opus-5-5")


def test_there_is_no_helper_that_keys_a_recording_by_the_answering_model() -> None:
    # The model that answers can be a longer snapshot name than the one asked for, and replay
    # looks a recording up by the one asked for: a file keyed by the answer is never found.
    assert not hasattr(replay, "record")


def test_replay_key_is_stable_and_depends_on_request_and_model() -> None:
    key = replay_key(_request(), "claude-opus-5-5")
    assert key == replay_key(_request(), "claude-opus-5-5")
    assert len(key) == 64
    assert key != replay_key(_request("other note"), "claude-opus-5-5")
    assert key != replay_key(_request(locale=Locale.EN_PH), "claude-opus-5-5")
    assert key != replay_key(_request(), "another-model")


def test_recordings_dir_is_the_packages_folder() -> None:
    assert RECORDINGS_DIR.name == "recordings"
    assert (RECORDINGS_DIR / "README.md").is_file()


@pytest.mark.asyncio
async def test_save_recording_writes_a_file_named_by_its_key(tmp_path: Path) -> None:
    out_dir = tmp_path / "new" / "folder"
    path = await _save(_request(), _Recorded(), out_dir)
    assert path == out_dir / f"{replay_key(_request(), 'claude-opus-5-5')}.json"
    text = path.read_text(encoding="utf-8")
    assert text.endswith("}\n")
    assert json.loads(text)["request"]["redacted_text"] == "pain 6/10"
    assert '\n  "request"' in text


@pytest.mark.asyncio
async def test_replay_returns_recording(tmp_path: Path) -> None:
    await _save(_request(), _Recorded(), tmp_path)
    provider: LlmProvider = ReplayProvider(tmp_path)
    result = await provider.draft_fdar(_request())
    assert result.output == OUTPUT
    generation = result.generation
    assert generation.provider == "replay"
    assert generation.model == "claude-opus-5-5"
    assert generation.prompt_version == "fdar-v1"
    assert (generation.input_tokens, generation.output_tokens) == (900, 120)
    assert generation.cost_usd == Decimal(0)
    assert generation.latency_ms == 0


@pytest.mark.asyncio
async def test_replay_missing_raises(tmp_path: Path) -> None:
    with pytest.raises(ReplayMissing) as caught:
        await ReplayProvider(tmp_path).draft_fdar(_request("a note nobody recorded"))
    assert "nobody recorded" not in str(caught.value)


@pytest.mark.asyncio
async def test_replay_of_a_recording_for_another_request_raises(tmp_path: Path) -> None:
    path = await _save(_request(), _Recorded(), tmp_path)
    stored = json.loads(path.read_text(encoding="utf-8"))
    stored["request"]["redacted_text"] = "something else"
    path.write_text(json.dumps(stored), encoding="utf-8")
    with pytest.raises(ReplayMissing):
        await ReplayProvider(tmp_path).draft_fdar(_request())


@pytest.mark.asyncio
async def test_a_recording_is_keyed_by_the_model_asked_not_the_one_that_answered(
    tmp_path: Path,
) -> None:
    request = _request()
    answered = await FakeProvider(OUTPUT).draft_fdar(request)
    answered = answered.model_copy(
        update={"generation": answered.generation.model_copy(update={"model": "claude-x-20261101"})}
    )
    path = save_recording(request, answered, tmp_path, "claude-x")
    assert path.name == f"{replay_key(request, 'claude-x')}.json"
    replayed = await ReplayProvider(tmp_path, model="claude-x").draft_fdar(request)
    assert replayed.output == OUTPUT


# The three demo drafts the live demo replays: their file names are their requests' keys.
COMMITTED_KEYS = {
    "12e1372c87b8b67f030e2edd834253ac0e18a45a40fd9943b1de38705e07c724",
    "6c86562aa790f6a0799e2dc265718adc99bcfc9c1a73d84b3be1415dadf72265",
    "b91f4a8744757de544e83380bde73e094fa0f412eca733a18ce629db3db02d47",
}


def test_v1_requests_keep_their_replay_keys() -> None:
    files = sorted(RECORDINGS_DIR.glob("*.json"))
    assert {f.stem for f in files} == COMMITTED_KEYS
    for path in files:
        stored = json.loads(path.read_text(encoding="utf-8"))
        request = DraftRequest.model_validate(stored["request"])
        assert request.glossary == []
        assert request.glossary_whole is False
        assert request_payload(request) == stored["request"]
        assert replay_key(request, "claude-opus-5-5") == path.stem


def test_a_request_with_glossary_context_has_its_own_key() -> None:
    hilo = GlossaryContext(term="hilo", meanings=("dizziness",), ambiguous=False)
    with_glossary = _request().model_copy(update={"glossary": [hilo], "glossary_whole": True})
    payload = request_payload(with_glossary)
    assert payload["glossary"] == [{"term": "hilo", "meanings": ["dizziness"], "ambiguous": False}]
    assert payload["glossary_whole"] is True
    assert "glossary" not in request_payload(_request())
    assert replay_key(with_glossary, "claude-opus-5-5") != replay_key(_request(), "claude-opus-5-5")


@pytest.mark.asyncio
async def test_a_recording_stores_the_payload_without_defaults(tmp_path: Path) -> None:
    path = await _save(_request(), _Recorded(), tmp_path)
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored["request"] == request_payload(_request())
    assert "glossary_whole" not in stored["request"]
