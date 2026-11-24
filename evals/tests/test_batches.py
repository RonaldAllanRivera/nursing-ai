"""Batched runs and the timing sample, driven by a fake batch client, a mock transport and a fake
clock. Nothing here reaches the network, the Batches API or a model."""

import asyncio
import json
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import anthropic
import httpx2
import pytest
from nursing_core.domain.errors import ProviderUnavailable
from nursing_core.providers.anthropic import AnthropicProvider, request_params
from nursing_core.providers.pricing import cost_usd
from nursing_evals.__main__ import main
from nursing_evals.batches import (
    AnthropicBatchClient,
    BatchFailure,
    FakeBatchClient,
    judge_batch,
    resume,
    run_batch,
)
from nursing_evals.cases import CaseNote, ExpectedFlags, GoldCase, TermExpectation, load_cases
from nursing_evals.echo import CapturingEcho
from nursing_evals.judge.port import judge_run
from nursing_evals.judge.replay import ReplayJudge
from nursing_evals.metrics import compute_metrics
from nursing_evals.recordings import recording_path
from nursing_evals.results import DraftSlot, RunConfig, RunResults, load_results
from nursing_evals.runner import plain, run
from pydantic import SecretStr

NOW = datetime(2026, 11, 24, 9, 0, tzinfo=UTC)
KEY = "sk-ant-synthetic-test-key-0000"
MODEL = "claude-opus-5-5"
SONNET = "claude-sonnet-5-5"
DRAFT_JSON = json.dumps(
    {
        "entries": [
            {
                "focus": {"text": "Pain", "source_quotes": [], "own_wording": True},
                "data": [],
                "action": [],
                "response": [],
            }
        ]
    }
)


def _clock() -> datetime:
    return NOW


def _commit() -> str:
    return "abc1234"


async def _no_sleep(seconds: float) -> None:
    return None


@pytest.fixture(scope="module")
def gold() -> dict[str, GoldCase]:
    return {c.id: c for c in load_cases()}


def _message(
    text: str = DRAFT_JSON,
    *,
    input_tokens: int = 1000,
    output_tokens: int = 200,
    model: str = MODEL,
    stop_reason: str = "end_turn",
) -> anthropic.types.Message:
    return anthropic.types.Message.model_validate(
        {
            "id": "msg_synthetic",
            "type": "message",
            "role": "assistant",
            "model": model,
            "content": [{"type": "text", "text": text}],
            "stop_reason": stop_reason,
            "stop_sequence": None,
            "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens},
        }
    )


def _slot(custom_id: str) -> DraftSlot:
    head, note, repeat = custom_id.rsplit("-", 2)
    return DraftSlot(case_id=head, note_index=int(note[1:]), repeat=int(repeat[1:]))


def _by_slot(custom_id: str, params: dict[str, Any]) -> anthropic.types.Message:
    """An answer whose output tokens say which draft it is for: 10 * note + repeat."""
    slot = _slot(custom_id)
    return _message(output_tokens=10 * slot.note_index + slot.repeat)


def _config(**changes: Any) -> RunConfig:
    return RunConfig(provider="anthropic", batch=True, **changes)


async def _batch(
    config: RunConfig,
    cases: list[GoldCase],
    client: FakeBatchClient,
    tmp_path: Path,
    **kwargs: Any,
) -> RunResults:
    return await run_batch(
        config,
        cases,
        client=client,
        results_dir=tmp_path / "results",
        recordings_dir=tmp_path / "recordings",
        sleep=_no_sleep,
        clock=_clock,
        git_commit=_commit,
        **kwargs,
    )


# a batch sends what a sync draft sends -----------------------------------------------------------


@pytest.mark.asyncio
async def test_batch_sends_the_same_bytes_as_a_sync_draft(
    gold: dict[str, GoldCase], tmp_path: Path
) -> None:
    cases = [gold["GC-01"], gold["GC-02"]]
    config = _config(effort="low")
    capture = CapturingEcho()
    await run(config, cases, provider=capture, clock=_clock, git_commit=_commit)
    expected = [
        {
            "custom_id": slot.custom_id,
            "params": request_params(request, model=MODEL, effort="low"),
        }
        for slot, request in capture.calls
    ]
    client = FakeBatchClient(_by_slot)
    await _batch(config, cases, client, tmp_path)
    assert len(client.created) == 1
    assert json.dumps(client.created[0], sort_keys=True) == json.dumps(expected, sort_keys=True)


# answers are matched by custom id ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_results_matched_by_custom_id_not_order(
    gold: dict[str, GoldCase], tmp_path: Path
) -> None:
    case = gold["GC-02"]
    client = FakeBatchClient(_by_slot, order="shuffled")
    results = await _batch(_config(), [case], client, tmp_path)
    assert len(results.records) == len(case.notes)
    for record in results.records:
        assert record.failure is None
        assert record.generation is not None
        assert record.generation.output_tokens == 10 * record.note_index + 1
        assert record.generation.batch
        assert record.generation.provider == "anthropic"
    # Half price: 1000 in at $5/M and 200 out at $25/M is $0.010 full; a batch pays half.
    assert next(r.generation.cost_usd for r in results.records if r.generation) > 0


@pytest.mark.asyncio
async def test_five_repeats_keep_five_answers(gold: dict[str, GoldCase], tmp_path: Path) -> None:
    case = gold["GC-14"]
    config = _config(repeats=5, model="claude-haiku-5-5")
    client = FakeBatchClient(_by_slot)
    results = await _batch(config, [case], client, tmp_path)
    first = [r for r in results.records if r.note_index == 0]
    assert sorted(r.repeat for r in first) == [1, 2, 3, 4, 5]
    assert sorted(r.generation.output_tokens for r in first if r.generation) == [1, 2, 3, 4, 5]
    ids = [item["custom_id"] for item in client.created[0]]
    assert len(ids) == len(set(ids)) == 5 * len(case.notes)
    for repeat in range(1, 6):
        path = recording_path(
            tmp_path / "recordings", config, DraftSlot(case_id=case.id, note_index=0, repeat=repeat)
        )
        recorded = json.loads(path.read_text(encoding="utf-8"))
        assert recorded["result"]["generation"]["output_tokens"] == repeat
        assert "request" in recorded


@pytest.mark.asyncio
async def test_batch_recordings_replay_for_free(gold: dict[str, GoldCase], tmp_path: Path) -> None:
    from nursing_evals.recordings import EvalReplayProvider

    case = gold["GC-02"]
    config = _config()
    await _batch(config, [case], FakeBatchClient(_by_slot), tmp_path)
    replayed = await run(
        config.model_copy(update={"provider": "replay", "batch": False}),
        [case],
        provider=EvalReplayProvider(
            tmp_path / "recordings", config.model_copy(update={"batch": False})
        ),
        clock=_clock,
        git_commit=_commit,
    )
    assert all(r.failure is None for r in replayed.records)


# failures ----------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_errored_and_expired_results_become_failed_records(
    gold: dict[str, GoldCase], tmp_path: Path
) -> None:
    case = gold["GC-05"]
    assert len(case.notes) >= 4

    def answer(custom_id: str, params: dict[str, Any]) -> anthropic.types.Message | BatchFailure:
        index = _slot(custom_id).note_index
        if index == 0:
            return BatchFailure("errored", "invalid_request_error")
        if index == 1:
            return BatchFailure("expired", "the batch ran out of time")
        if index == 2:
            return BatchFailure("canceled", "canceled before it ran")
        return _message()

    results = await _batch(_config(), [case], FakeBatchClient(answer), tmp_path)
    by_note = {r.note_index: r for r in results.records}
    assert by_note[0].failure == "BatchErrored: invalid_request_error"
    assert (by_note[1].failure or "").startswith("BatchExpired: ")
    assert (by_note[2].failure or "").startswith("BatchCanceled: ")
    assert all(by_note[i].draft is None for i in (0, 1, 2))
    assert by_note[3].failure is None
    assert not recording_path(
        tmp_path / "recordings", _config(), DraftSlot(case_id=case.id, note_index=0, repeat=1)
    ).exists()


@pytest.mark.asyncio
async def test_a_billed_bad_answer_is_a_failed_record_that_keeps_its_cost(
    gold: dict[str, GoldCase], tmp_path: Path
) -> None:
    case = gold["GC-02"]

    def answer(custom_id: str, params: dict[str, Any]) -> anthropic.types.Message:
        return _message("not json") if _slot(custom_id).note_index == 0 else _message()

    results = await _batch(_config(), [case], FakeBatchClient(answer), tmp_path)
    first = results.records[0]
    assert first.failure is not None
    assert first.failure.startswith("InvalidModelOutput")
    assert first.generation is not None
    assert first.generation.batch
    assert first.generation.cost_usd > 0


@pytest.mark.asyncio
async def test_a_result_that_never_came_is_a_failed_record(
    gold: dict[str, GoldCase], tmp_path: Path
) -> None:
    case = gold["GC-02"]
    client = FakeBatchClient(_by_slot, omit=frozenset({f"{case.id}-n1-r1"}))
    results = await _batch(_config(), [case], client, tmp_path)
    assert (results.records[1].failure or "").startswith("BatchMissing: ")
    assert results.records[0].failure is None


@pytest.mark.asyncio
async def test_a_request_that_changed_since_it_was_sent_is_a_failed_record(
    gold: dict[str, GoldCase], tmp_path: Path
) -> None:
    case = gold["GC-02"]
    client = FakeBatchClient(_by_slot, crash_on_status=True)
    with pytest.raises(RuntimeError):
        await _batch(_config(), [case], client, tmp_path)
    path = next((tmp_path / "results").glob("*.json"))
    saved = load_results(path)
    chunk = saved.batches[0]
    forged = {**chunk.request_sha256, f"{case.id}-n0-r1": "0" * 64}
    saved = saved.model_copy(
        update={"batches": [chunk.model_copy(update={"request_sha256": forged})]}
    )
    path.write_text(saved.model_dump_json(), encoding="utf-8")
    client.crash_on_status = False
    done = await resume(
        saved.run_id,
        client=client,
        results_dir=tmp_path / "results",
        recordings_dir=tmp_path / "recordings",
        cases=[case],
        sleep=_no_sleep,
        clock=_clock,
    )
    by_note = {r.note_index: r for r in done.records}
    assert (by_note[0].failure or "").startswith("BatchRequestChanged: ")
    assert by_note[0].generation is not None  # the answer was billed, so its cost is kept
    assert by_note[0].generation.cost_usd == cost_usd(MODEL, 1000, 1, batch=True)
    assert by_note[0].generation.batch
    assert by_note[1].failure is None


# saving and resuming -----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_batch_id_saved_before_polling(gold: dict[str, GoldCase], tmp_path: Path) -> None:
    case = gold["GC-02"]
    seen: list[RunResults] = []

    def spy(batch_id: str) -> None:
        seen.append(load_results(next((tmp_path / "results").glob("*.json"))))

    client = FakeBatchClient(_by_slot, on_status=spy)
    done = await _batch(_config(), [case], client, tmp_path)
    assert seen, "the results file existed before the first poll"
    first = seen[0]
    assert [b.batch_id for b in first.batches] == ["msgbatch_1"]
    assert not first.batches[0].recorded
    assert first.finished_at is None
    assert done.batches[0].recorded
    assert done.finished_at == NOW


@pytest.mark.asyncio
async def test_resume_finishes_a_saved_batch(gold: dict[str, GoldCase], tmp_path: Path) -> None:
    case = gold["GC-02"]
    config = _config()
    client = FakeBatchClient(_by_slot, crash_on_status=True)  # the chat dies while polling
    with pytest.raises(RuntimeError):
        await _batch(config, [case], client, tmp_path)
    path = next((tmp_path / "results").glob("*.json"))
    saved = load_results(path)
    assert saved.finished_at is None
    assert [b.recorded for b in saved.batches] == [False]
    assert not (tmp_path / "recordings").exists()

    client.crash_on_status = False  # a later chat picks it up
    done = await resume(
        saved.run_id,
        client=client,
        results_dir=tmp_path / "results",
        recordings_dir=tmp_path / "recordings",
        cases=[case],
        sleep=_no_sleep,
        clock=_clock,
    )
    assert len(client.created) == 1  # never a second batch to pay for
    assert done.finished_at == NOW
    assert all(b.recorded for b in done.batches)
    assert len(done.records) == len(case.notes)
    assert all(r.failure is None for r in done.records)
    assert load_results(path) == done
    assert recording_path(
        tmp_path / "recordings", config, DraftSlot(case_id=case.id, note_index=0, repeat=1)
    ).is_file()
    again = await resume(
        saved.run_id,
        client=client,
        results_dir=tmp_path / "results",
        recordings_dir=tmp_path / "recordings",
        cases=[case],
        sleep=_no_sleep,
        clock=_clock,
    )
    assert again == done  # nothing left to finish


@pytest.mark.asyncio
async def test_each_chunk_is_its_own_batch_saved_as_it_is_recorded(
    gold: dict[str, GoldCase], tmp_path: Path
) -> None:
    case = gold["GC-02"]
    ids = [
        DraftSlot(case_id=case.id, note_index=i, repeat=1).custom_id for i in range(len(case.notes))
    ]
    chunks = [ids[:2], ids[2:]]
    client = FakeBatchClient(_by_slot)
    done = await _batch(_config(), [case], client, tmp_path, chunks=chunks)
    assert [len(c) for c in client.created] == [2, len(ids) - 2]
    assert [b.custom_ids for b in done.batches] == chunks
    assert [b.batch_id for b in done.batches] == ["msgbatch_1", "msgbatch_2"]
    assert all(b.recorded for b in done.batches)
    assert [r.note_index for r in done.records] == list(range(len(case.notes)))
    with pytest.raises(ValueError, match="no chunk"):
        await _batch(_config(), [case], FakeBatchClient(_by_slot), tmp_path, chunks=[ids[:2]])


@pytest.mark.asyncio
async def test_polling_waits_with_the_injected_sleep(
    gold: dict[str, GoldCase], tmp_path: Path
) -> None:
    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)

    client = FakeBatchClient(_by_slot, polls_before_ended=3)
    await run_batch(
        _config(),
        [gold["GC-02"]],
        client=client,
        results_dir=tmp_path / "r",
        recordings_dir=tmp_path / "rec",
        sleep=sleep,
        poll_interval=42.0,
        clock=_clock,
        git_commit=_commit,
    )
    assert slept == [42.0, 42.0, 42.0]


@pytest.mark.asyncio
async def test_custom_ids_unique_and_valid(gold: dict[str, GoldCase], tmp_path: Path) -> None:
    case = gold["GC-02"]
    client = FakeBatchClient(_by_slot)
    bad = case.model_copy(update={"id": "bad id!"})
    with pytest.raises(ValueError, match="bad id!"):
        await _batch(_config(), [bad], client, tmp_path)
    long = case.model_copy(update={"id": "x" * 70})
    with pytest.raises(ValueError, match="xxxxxxxx"):
        await _batch(_config(), [long], client, tmp_path)
    with pytest.raises(ValueError, match="GC-02-n0-r1"):
        await _batch(_config(), [case, case], client, tmp_path)
    assert client.created == []  # nothing was sent


def test_batch_and_latency_sample_refused_on_one_arm(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    with pytest.raises(ValueError, match="can't time drafts"):
        RunConfig(provider="anthropic", batch=True, latency_sample=3)
    code = main(["run", "--provider", "fake", "--batch", "--latency-sample", "3"])
    assert code == 2
    assert "can't time drafts" in capsys.readouterr().err


def test_cli_batch_and_timing_runs_wait_for_the_money_guards(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    assert main(["run", "--provider", "fake", "--batch", "--out", str(tmp_path)]) == 2
    assert "money guards" in capsys.readouterr().err
    assert main(["run", "--provider", "fake", "--latency-sample", "2", "--out", str(tmp_path)]) == 2
    assert "money guards" in capsys.readouterr().err


def test_cli_resume_needs_a_saved_run_and_the_money_guards(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    assert main(["resume", "no-such-run", "--out", str(tmp_path)]) == 2
    assert "no saved run" in capsys.readouterr().err
    (tmp_path / "a-run.json").write_text("{}", encoding="utf-8")
    assert main(["resume", "a-run", "--out", str(tmp_path)]) == 2
    assert "money guards" in capsys.readouterr().err


# the timing sample -------------------------------------------------------------------------------


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


@pytest.mark.asyncio
async def test_latency_from_a_fake_clock(gold: dict[str, GoldCase]) -> None:
    clock = _Clock()
    takes = iter([0.2, 0.5, 0.3])  # seconds each answer takes on the provider's clock
    bodies: list[dict[str, Any]] = []

    def server(request: httpx2.Request) -> httpx2.Response:
        bodies.append(json.loads(request.content))
        clock.now += next(takes)
        return httpx2.Response(200, json=json.loads(_message().model_dump_json()))

    provider = AnthropicProvider(
        SecretStr(KEY),
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(server)),
        clock=clock,
    )
    config = RunConfig(provider="anthropic", latency_sample=3)
    results = await run(
        config,
        [gold["GC-01"], gold["GC-02"]],
        provider=plain(provider),
        clock=_clock,
        git_commit=_commit,
    )
    assert len(bodies) == 3  # only the sample is drafted, never the whole set
    assert all(r.failure is None for r in results.records)
    metrics = compute_metrics(results, list(gold.values()))
    assert metrics.latency_ms_median == 300.0
    assert metrics.latency_ms_max == 500.0
    assert metrics.drafts == 3


# the judge batch ---------------------------------------------------------------------------------


@pytest.fixture
def judged_case(gold: dict[str, GoldCase]) -> GoldCase:
    return gold["GC-14"].model_copy(
        update={
            "id": "T-01",
            "facts": [],
            "must_not_appear": [],
            "expected": ExpectedFlags(
                missing_items=[], empty_sections=[], ambiguous_terms=[], numbers=[]
            ),
            "tags": frozenset({"shorthand"}),
            "judge_only": [],
            "terms": [TermExpectation(term="c/o", meaning="complains of", flag=False)],
            "notes": [
                CaseNote(time="0800", text="c/o cough"),
                CaseNote(time="0900", text="c/o pain"),
            ],
        }
    )


def _verdict(custom_id: str, params: dict[str, Any]) -> anthropic.types.Message:
    answer = {"terms": [{"term": "c/o", "verdict": "correct"}], "violated_claims": []}
    return _message(json.dumps(answer), model=SONNET)


async def _draft_results(case: GoldCase, tmp_path: Path) -> RunResults:
    config = _config(repeats=2)
    return await _batch(config, [case], FakeBatchClient(_by_slot), tmp_path)


@pytest.mark.asyncio
async def test_judge_batch_prices_at_half(judged_case: GoldCase, tmp_path: Path) -> None:
    results = await _draft_results(judged_case, tmp_path)
    saved: list[RunResults] = []
    client = FakeBatchClient(
        _verdict,
        on_status=lambda _id: saved.append(
            load_results(next((tmp_path / "results").glob("*.json")))
        ),
    )
    judged = await judge_batch(
        results,
        [judged_case],
        client=client,
        results_dir=tmp_path / "results",
        sleep=_no_sleep,
    )
    assert saved[0].judge_batches[0].batch_id == "msgbatch_1"  # saved before polling
    assert sorted(judged.verdicts) == [
        "T-01-n0-r1", "T-01-n0-r2", "T-01-n1-r1", "T-01-n1-r2",
    ]  # fmt: skip
    one = judged.verdicts["T-01-n0-r1"]
    assert one.generation is not None
    assert one.generation.batch
    assert one.generation.cost_usd == Decimal(
        "0.0020"
    )  # 1000 in at $2/M and 200 out at $10/M, halved
    assert judged.model == SONNET
    assert judged.failures == {}
    # The same params a sync judge would send, one per draft.
    assert len(client.created[0]) == 4
    # The file keeps the judgement, and a replay accepts every verdict (each is fingerprinted).
    on_disk = load_results(next((tmp_path / "results").glob("*.json")))
    assert on_disk.judge == judged
    assert on_disk.judge_batches[0].recorded
    replayed = await judge_run(results, [judged_case], ReplayJudge(judged))
    assert sorted(replayed.verdicts) == sorted(judged.verdicts)


@pytest.mark.asyncio
async def test_judge_batch_failures_are_kept_with_their_bill(
    judged_case: GoldCase, tmp_path: Path
) -> None:
    results = await _draft_results(judged_case, tmp_path)

    def answer(custom_id: str, params: dict[str, Any]) -> anthropic.types.Message | BatchFailure:
        if custom_id == "T-01-n0-r1":
            return BatchFailure("expired", "the batch ran out of time")
        if custom_id == "T-01-n0-r2":
            return _message("not json", model=SONNET)
        return _verdict(custom_id, params)

    judged = await judge_batch(
        results,
        [judged_case],
        client=FakeBatchClient(answer, omit=frozenset({"T-01-n1-r2"})),
        results_dir=tmp_path / "results",
        sleep=_no_sleep,
    )
    assert sorted(judged.verdicts) == ["T-01-n1-r1"]
    assert judged.failures["T-01-n0-r1"].reason.startswith("BatchExpired: ")
    assert judged.failures["T-01-n0-r1"].generation is None
    assert judged.failures["T-01-n0-r2"].reason.startswith("InvalidModelOutput")
    assert judged.failures["T-01-n0-r2"].generation is not None
    assert judged.failures["T-01-n1-r2"].reason.startswith("BatchMissing: ")
    assert judged.total_cost_usd > 0
    done = results.model_copy(update={"judge": judged})
    assert compute_metrics(done, [judged_case]).judge_failures == 1.5  # 1 in repeat 1, 2 in 2


@pytest.mark.asyncio
async def test_resume_finishes_a_pending_judge_batch(judged_case: GoldCase, tmp_path: Path) -> None:
    results = await _draft_results(judged_case, tmp_path)
    client = FakeBatchClient(_verdict, crash_on_status=True)
    with pytest.raises(RuntimeError):
        await judge_batch(
            results,
            [judged_case],
            client=client,
            results_dir=tmp_path / "results",
            sleep=_no_sleep,
        )
    path = next((tmp_path / "results").glob("*.json"))
    assert load_results(path).judge is None
    client.crash_on_status = False
    done = await resume(
        results.run_id,
        client=client,
        results_dir=tmp_path / "results",
        recordings_dir=tmp_path / "recordings",
        cases=[judged_case],
        sleep=_no_sleep,
        clock=_clock,
    )
    assert done.judge is not None
    assert len(done.judge.verdicts) == 4
    assert len(client.created) == 1
    assert all(b.recorded for b in done.judge_batches)


# the Anthropic client over a mock transport ------------------------------------------------------


def _line(custom_id: str, result: dict[str, Any]) -> str:
    return json.dumps({"custom_id": custom_id, "result": result})


def _batch_json(status: str = "ended", batch_id: str = "msgbatch_9") -> dict[str, Any]:
    return {
        "id": batch_id,
        "type": "message_batch",
        "processing_status": status,
        "request_counts": {
            "processing": 0,
            "succeeded": 1,
            "errored": 0,
            "canceled": 0,
            "expired": 0,
        },
        "created_at": "2026-11-24T09:00:00Z",
        "expires_at": "2026-11-25T09:00:00Z",
        "ended_at": None,
        "cancel_initiated_at": None,
        "archived_at": None,
        "results_url": f"https://api.anthropic.com/v1/messages/batches/{batch_id}/results",
    }


class _Api:
    def __init__(self, status: str = "ended", lines: list[str] | None = None) -> None:
        self.status = status
        self.lines = lines or []
        self.calls: list[tuple[str, str, Any]] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content) if request.content else None
        self.calls.append((request.method, request.url.path, body))
        if request.url.path.endswith("/results"):
            return httpx2.Response(
                200,
                content="\n".join(self.lines).encode(),
                headers={"content-type": "application/binary"},
            )
        return httpx2.Response(200, json=_batch_json(self.status))


def _adapter(api: _Api) -> AnthropicBatchClient:
    http = httpx2.AsyncClient(transport=httpx2.MockTransport(api))
    return AnthropicBatchClient(
        anthropic.AsyncAnthropic(api_key=KEY, max_retries=0, http_client=http)
    )


@pytest.mark.asyncio
async def test_the_adapter_creates_and_reads_status() -> None:
    api = _Api(status="in_progress")
    client = _adapter(api)
    params = {"model": MODEL, "max_tokens": 5, "messages": [{"role": "user", "content": "hi"}]}
    batch_id = await client.create([{"custom_id": "a-n0-r1", "params": params}])
    assert batch_id == "msgbatch_9"
    assert api.calls[0][2] == {"requests": [{"custom_id": "a-n0-r1", "params": params}]}
    assert await client.status(batch_id) == "in_progress"


@pytest.mark.asyncio
async def test_the_adapter_maps_every_result_type_by_custom_id() -> None:
    succeeded = json.loads(_message().model_dump_json())
    error = {
        "type": "error",
        "error": {"type": "invalid_request_error", "message": "secret note text"},
    }
    api = _Api(
        lines=[
            _line("c-n0-r1", {"type": "expired"}),
            _line("a-n0-r1", {"type": "succeeded", "message": succeeded}),
            _line("d-n0-r1", {"type": "canceled"}),
            _line("b-n0-r1", {"type": "errored", "error": error}),
        ]
    )
    found = await _adapter(api).results("msgbatch_9")
    assert sorted(found) == ["a-n0-r1", "b-n0-r1", "c-n0-r1", "d-n0-r1"]
    assert isinstance(found["a-n0-r1"], anthropic.types.Message)
    assert found["b-n0-r1"] == BatchFailure("errored", "invalid_request_error")
    assert found["c-n0-r1"] == BatchFailure("expired", "ran out of time")
    assert found["d-n0-r1"] == BatchFailure("canceled", "canceled before it ran")


@pytest.mark.asyncio
async def test_the_adapter_hides_the_services_words_when_a_call_fails() -> None:
    def refuse(request: httpx2.Request) -> httpx2.Response:
        body = {"type": "error", "error": {"type": "api_error", "message": "echoes the note"}}
        return httpx2.Response(500, json=body)

    http = httpx2.AsyncClient(transport=httpx2.MockTransport(refuse))
    client = AnthropicBatchClient(
        anthropic.AsyncAnthropic(api_key=KEY, max_retries=0, http_client=http)
    )
    with pytest.raises(ProviderUnavailable) as caught:
        await client.create([])
    assert "echoes the note" not in str(caught.value)
    with pytest.raises(ProviderUnavailable):
        await client.status("msgbatch_9")


def test_the_fake_client_is_a_batch_client() -> None:
    from nursing_evals.batches import BatchClient

    fake: BatchClient = FakeBatchClient(_by_slot)
    adapter: BatchClient = _adapter(_Api())
    assert fake is not None
    assert adapter is not None


_Answer = Callable[[str, dict[str, Any]], anthropic.types.Message | BatchFailure]


# fix round 1 -------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_chunk_that_was_never_sent_leaves_not_sent_records(
    gold: dict[str, GoldCase], tmp_path: Path
) -> None:
    case = gold["GC-05"]
    ids = [
        DraftSlot(case_id=case.id, note_index=i, repeat=1).custom_id for i in range(len(case.notes))
    ]
    client = FakeBatchClient(_by_slot, fail_create_on=2)
    with pytest.raises(ProviderUnavailable):
        await _batch(_config(), [case], client, tmp_path, chunks=[ids[:1], ids[1:3], ids[3:]])
    path = next((tmp_path / "results").glob("*.json"))
    saved = load_results(path)
    assert [b.custom_ids for b in saved.batches] == [ids[:1]]
    assert saved.finished_at is None
    unsent = {r.note_index: r for r in saved.records}
    assert sorted(unsent) == [1, 2, 3]  # the second and third chunk, none dropped
    assert all((r.failure or "").startswith("BatchNotSent: ") for r in unsent.values())
    assert all(r.draft is None and r.generation is None for r in unsent.values())
    done = await resume(
        saved.run_id,
        client=client,
        results_dir=tmp_path / "results",
        recordings_dir=tmp_path / "recordings",
        cases=[case],
        sleep=_no_sleep,
        clock=_clock,
    )
    assert sorted(r.note_index for r in done.records) == list(range(len(case.notes)))
    assert done.records[0].failure is None  # the chunk that was sent is recorded
    assert done.finished_at == NOW


@pytest.mark.asyncio
async def test_a_judge_answer_for_a_changed_draft_keeps_its_cost(
    judged_case: GoldCase, tmp_path: Path
) -> None:
    results = await _draft_results(judged_case, tmp_path)
    client = FakeBatchClient(_verdict, crash_on_status=True)
    with pytest.raises(RuntimeError):
        await judge_batch(
            results, [judged_case], client=client, results_dir=tmp_path / "results", sleep=_no_sleep
        )
    path = next((tmp_path / "results").glob("*.json"))
    saved = load_results(path)
    chunk = saved.judge_batches[0]
    forged = {**chunk.request_sha256, "T-01-n0-r1": "0" * 64}
    saved = saved.model_copy(
        update={"judge_batches": [chunk.model_copy(update={"request_sha256": forged})]}
    )
    path.write_text(saved.model_dump_json(), encoding="utf-8")
    client.crash_on_status = False
    done = await resume(
        results.run_id,
        client=client,
        results_dir=tmp_path / "results",
        recordings_dir=tmp_path / "recordings",
        cases=[judged_case],
        sleep=_no_sleep,
        clock=_clock,
    )
    assert done.judge is not None
    failure = done.judge.failures["T-01-n0-r1"]
    assert failure.reason.startswith("JudgeChanged: ")
    assert failure.generation is not None
    assert failure.generation.cost_usd == cost_usd(SONNET, 1000, 200, batch=True)


@pytest.mark.asyncio
async def test_judge_verdicts_keep_the_prompt_they_were_asked_with(
    judged_case: GoldCase, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import nursing_evals.batches as batches_module
    import nursing_evals.judge.replay as replay_module
    from nursing_core.domain.errors import ReplayMissing
    from nursing_evals.judge.port import judge_prompt_sha256

    asked_with = judge_prompt_sha256()
    results = await _draft_results(judged_case, tmp_path)
    client = FakeBatchClient(_verdict, crash_on_status=True)
    with pytest.raises(RuntimeError):
        await judge_batch(
            results, [judged_case], client=client, results_dir=tmp_path / "results", sleep=_no_sleep
        )
    client.crash_on_status = False
    monkeypatch.setattr(batches_module, "judge_prompt_sha256", lambda: "f" * 64)
    monkeypatch.setattr(replay_module, "judge_prompt_sha256", lambda: "f" * 64)
    done = await resume(
        results.run_id,
        client=client,
        results_dir=tmp_path / "results",
        recordings_dir=tmp_path / "recordings",
        cases=[judged_case],
        sleep=_no_sleep,
        clock=_clock,
    )
    assert done.judge is not None
    assert done.judge.prompt_sha256 == asked_with  # not the prompt of the day it was read
    with pytest.raises(ReplayMissing):
        ReplayJudge(done.judge)


class _NoMatches:
    async def retrieve(self, redacted_text: str, locale: object) -> list[Any]:
        return []


@pytest.mark.asyncio
async def test_a_retrieved_arm_needs_its_retriever_to_run_and_to_resume(
    gold: dict[str, GoldCase], tmp_path: Path
) -> None:
    case = gold["GC-02"]
    config = _config(prompt_version="fdar-v2", glossary="retrieved")
    client = FakeBatchClient(_by_slot)
    with pytest.raises(ValueError, match="retriever"):
        await _batch(config, [case], client, tmp_path)
    assert client.created == []
    crashing = FakeBatchClient(_by_slot, crash_on_status=True)
    with pytest.raises(RuntimeError):
        await _batch(config, [case], crashing, tmp_path, retriever=_NoMatches())
    run_id = load_results(next((tmp_path / "results").glob("*.json"))).run_id
    crashing.crash_on_status = False
    with pytest.raises(ValueError, match="retriever"):
        await resume(
            run_id,
            client=crashing,
            results_dir=tmp_path / "results",
            recordings_dir=tmp_path / "recordings",
            cases=[case],
            sleep=_no_sleep,
            clock=_clock,
        )
    assert not (tmp_path / "recordings").exists()  # no pass 2 ran


# fix round 2 -------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_run_stopped_between_creates_is_not_finished_with_drafts_missing(
    gold: dict[str, GoldCase], tmp_path: Path
) -> None:
    case = gold["GC-05"]
    ids = [
        DraftSlot(case_id=case.id, note_index=i, repeat=1).custom_id for i in range(len(case.notes))
    ]
    # Ctrl-C under asyncio.run: not an Exception, so no error handler of ours runs.
    client = FakeBatchClient(_by_slot, fail_create_on=2, create_error=asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        await _batch(_config(), [case], client, tmp_path, chunks=[ids[:1], ids[1:3], ids[3:]])
    path = next((tmp_path / "results").glob("*.json"))
    saved = load_results(path)
    assert saved.planned_ids == ids  # the whole plan was saved before the first create
    assert saved.finished_at is None
    client.fail_create_on = None
    done = await resume(
        saved.run_id,
        client=client,
        results_dir=tmp_path / "results",
        recordings_dir=tmp_path / "recordings",
        cases=[case],
        sleep=_no_sleep,
        clock=_clock,
    )
    keys = [(r.note_index, r.failure is None) for r in done.records]
    assert keys == [(0, True)] + [(i, False) for i in (1, 2, 3)]  # one record per planned id
    assert all((r.failure or "").startswith("BatchNotSent: ") for r in done.records[1:])
    assert done.finished_at == NOW


@pytest.mark.asyncio
async def test_resume_with_cases_that_cannot_make_a_planned_draft_refuses(
    gold: dict[str, GoldCase], tmp_path: Path
) -> None:
    case = gold["GC-02"]
    client = FakeBatchClient(_by_slot, crash_on_status=True)
    with pytest.raises(RuntimeError):
        await _batch(_config(), [case], client, tmp_path)
    path = next((tmp_path / "results").glob("*.json"))
    run_id = load_results(path).run_id
    client.crash_on_status = False
    with pytest.raises(ValueError, match="GC-02-n0-r1"):
        await resume(
            run_id,
            client=client,
            results_dir=tmp_path / "results",
            recordings_dir=tmp_path / "recordings",
            cases=[],
            sleep=_no_sleep,
            clock=_clock,
        )
    after = load_results(path)
    assert after.finished_at is None
    assert [b.recorded for b in after.batches] == [False]
