"""Batched runs and the timing sample, driven by a fake batch client, a mock transport and a fake
clock. Nothing here reaches the network, the Batches API or a model."""

import asyncio
import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import anthropic
import httpx2
import pytest
from nursing_core.domain.errors import AiBudgetReached, ProviderUnavailable
from nursing_core.pipeline.fdar import run_fdar_pipeline
from nursing_core.providers.anthropic import AnthropicProvider, request_params
from nursing_core.providers.pricing import cost_usd
from nursing_evals.__main__ import main
from nursing_evals.batches import (
    AnthropicBatchClient,
    BatchAnswer,
    BatchFailure,
    BatchNotCreated,
    FakeBatchClient,
    judge_batch,
    resume,
    run_batch,
)
from nursing_evals.cases import CaseNote, ExpectedFlags, GoldCase, TermExpectation, load_cases
from nursing_evals.echo import CapturingEcho
from nursing_evals.judge.anthropic import judge_request_params
from nursing_evals.judge.port import judge_run, judgeable
from nursing_evals.judge.replay import ReplayJudge
from nursing_evals.metrics import compute_metrics
from nursing_evals.money import (
    FakeUsageRepository,
    UsageLedger,
    estimate,
    plan_run,
    price_judge_requests,
)
from nursing_evals.recordings import recording_path
from nursing_evals.results import DraftSlot, RunConfig, RunResults, load_results, save_results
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


def _ledger() -> UsageLedger:
    return UsageLedger(FakeUsageRepository(), Decimal(5), _clock)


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
        ledger=_ledger(),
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
        ledger=_ledger(),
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
        ledger=_ledger(),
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
        ledger=_ledger(),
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
        ledger=_ledger(),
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
    capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("AI_MODE", "AI_MONTHLY_CAP_USD", "DATABASE_URL", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    assert main(["resume", "no-such-run", "--out", str(tmp_path)]) == 2
    assert "no saved run" in capsys.readouterr().err
    (tmp_path / "a-run.json").write_text("{}", encoding="utf-8")
    assert main(["resume", "a-run", "--out", str(tmp_path)]) == 2
    assert "AI_MONTHLY_CAP_USD" in capsys.readouterr().err  # it names what is missing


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
    cases = [gold["GC-01"], gold["GC-02"]]
    ledger = _ledger()
    plan = await plan_run(config, cases, cap_left=Decimal(5))
    results = await run(
        config,
        cases,
        provider=plain(provider),
        clock=_clock,
        git_commit=_commit,
        ledger=ledger,
        plan=plan,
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
                CaseNote(time="1000", text="c/o itch"),
                CaseNote(time="1100", text="c/o thirst"),
            ],
        }
    )


def _verdict(custom_id: str, params: dict[str, Any]) -> anthropic.types.Message:
    answer = {"terms": [{"term": "c/o", "verdict": "correct"}], "violated_claims": []}
    return _message(json.dumps(answer), model=SONNET)


async def _draft_results(case: GoldCase, tmp_path: Path, repeats: int = 2) -> RunResults:
    """Drafts of every note in each repeat; the judge reads repeat 1's only."""
    config = _config(repeats=repeats)
    return await _batch(config, [case], FakeBatchClient(_by_slot), tmp_path)


@pytest.mark.asyncio
async def test_a_five_repeat_run_is_judged_on_repeat_1_only(
    judged_case: GoldCase, tmp_path: Path
) -> None:
    results = await _draft_results(judged_case, tmp_path, repeats=5)
    assert len(results.records) == 5 * len(judged_case.notes)
    client = FakeBatchClient(_verdict)
    judged = await judge_batch(
        results,
        [judged_case],
        ledger=_ledger(),
        client=client,
        results_dir=tmp_path / "results",
        sleep=_no_sleep,
    )
    sent = [r["custom_id"] for batch in client.created for r in batch]
    assert sorted(sent) == _judge_ids(judged_case)  # a fifth of the drafts
    assert sorted(judged.verdicts) == _judge_ids(judged_case)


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
        ledger=_ledger(),
        client=client,
        results_dir=tmp_path / "results",
        sleep=_no_sleep,
    )
    assert saved[0].judge_batches[0].batch_id == "msgbatch_1"  # saved before polling
    assert sorted(judged.verdicts) == _judge_ids(judged_case)  # repeat 1's drafts, not repeat 2's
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
        if custom_id == "T-01-n1-r1":
            return _message("not json", model=SONNET)
        return _verdict(custom_id, params)

    judged = await judge_batch(
        results,
        [judged_case],
        ledger=_ledger(),
        client=FakeBatchClient(answer, omit=frozenset({"T-01-n2-r1"})),
        results_dir=tmp_path / "results",
        sleep=_no_sleep,
    )
    assert sorted(judged.verdicts) == ["T-01-n3-r1"]
    assert judged.failures["T-01-n0-r1"].reason.startswith("BatchExpired: ")
    assert judged.failures["T-01-n0-r1"].generation is None
    assert judged.failures["T-01-n1-r1"].reason.startswith("InvalidModelOutput")
    assert judged.failures["T-01-n1-r1"].generation is not None
    assert judged.failures["T-01-n2-r1"].reason.startswith("BatchMissing: ")
    assert judged.total_cost_usd > 0
    done = results.model_copy(update={"judge": judged})
    # three failures in repeat 1, the one repeat the judge read: never spread over repeat 2
    assert compute_metrics(done, [judged_case]).judge_failures == 3.0


@pytest.mark.asyncio
async def test_resume_finishes_a_pending_judge_batch(judged_case: GoldCase, tmp_path: Path) -> None:
    results = await _draft_results(judged_case, tmp_path)
    client = FakeBatchClient(_verdict, crash_on_status=True)
    with pytest.raises(RuntimeError):
        await judge_batch(
            results,
            [judged_case],
            ledger=_ledger(),
            client=client,
            results_dir=tmp_path / "results",
            sleep=_no_sleep,
        )
    path = next((tmp_path / "results").glob("*.json"))
    pending = load_results(path).judge
    assert pending is not None  # every judged draft is already counted, as not yet judged
    assert pending.verdicts == {}
    # The batch was created and its id saved: its drafts wait for verdicts, they were sent.
    assert sorted(pending.failures) == _judge_ids(judged_case)
    assert {f.reason for f in pending.failures.values()} == {
        "BatchPending: judge batch msgbatch_1 created, verdicts not read yet; resume to finish"
    }
    client.crash_on_status = False
    done = await resume(
        results.run_id,
        ledger=_ledger(),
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
        return httpx2.Response(500, json=body, headers={"retry-after-ms": "1"})  # reads retry

    http = httpx2.AsyncClient(transport=httpx2.MockTransport(refuse))
    client = AnthropicBatchClient(
        anthropic.AsyncAnthropic(api_key=KEY, max_retries=0, http_client=http)
    )
    with pytest.raises(ProviderUnavailable) as caught:
        await client.create([])
    assert "echoes the note" not in str(caught.value)
    with pytest.raises(ProviderUnavailable):
        await client.status("msgbatch_9")


class _FailsFirst:
    """Answers each call with a server error first (asking to wait a millisecond), then as _Api."""

    def __init__(self, status: int) -> None:
        self.status = status
        self.api = _Api(status="ended", lines=[_line("a-n0-r1", {"type": "expired"})])
        self.failed: set[str] = set()

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        key = f"{request.method} {request.url.path}"
        if key not in self.failed:
            self.failed.add(key)
            self.api.calls.append((request.method, request.url.path, None))
            body = {"type": "error", "error": {"type": "overloaded_error", "message": "x"}}
            return httpx2.Response(self.status, json=body, headers={"retry-after-ms": "1"})
        return self.api(request)


@pytest.mark.asyncio
async def test_only_the_create_goes_without_retries_status_and_results_are_retried() -> None:
    handler = _FailsFirst(529)
    http = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    # however the SDK client was built, a create is never sent twice (it could make a 2nd batch)
    client = AnthropicBatchClient(
        anthropic.AsyncAnthropic(api_key=KEY, max_retries=5, http_client=http)
    )
    with pytest.raises(ProviderUnavailable):
        await client.create([])
    assert [c[0] for c in handler.api.calls] == ["POST"]
    assert await client.status("msgbatch_9") == "ended"  # a read is retried
    found = await client.results("msgbatch_9")
    assert found == {"a-n0-r1": BatchFailure("expired", "ran out of time")}
    reads = [path for method, path, _ in handler.api.calls if method == "GET"]
    assert sum(path.endswith("/results") for path in reads) == 2  # failed once, then answered
    assert reads[:2] == ["/v1/messages/batches/msgbatch_9"] * 2  # the status: the same


@pytest.mark.asyncio
async def test_a_read_is_retried_twice_and_no_more() -> None:
    def always(request: httpx2.Request) -> httpx2.Response:
        calls.append(request.url.path)
        body = {"type": "error", "error": {"type": "api_error", "message": "x"}}
        return httpx2.Response(500, json=body, headers={"retry-after-ms": "1"})

    calls: list[str] = []
    http = httpx2.AsyncClient(transport=httpx2.MockTransport(always))
    client = AnthropicBatchClient(
        anthropic.AsyncAnthropic(api_key=KEY, max_retries=0, http_client=http)
    )
    with pytest.raises(ProviderUnavailable):
        await client.status("msgbatch_9")
    assert len(calls) == 3  # the call and two retries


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
    # the service answered and refused: no second batch exists
    client = FakeBatchClient(_by_slot, fail_create_on=2, create_error=BatchNotCreated("refused"))
    with pytest.raises(BatchNotCreated):
        await _batch(_config(), [case], client, tmp_path, chunks=[ids[:1], ids[1:3], ids[3:]])
    path = next((tmp_path / "results").glob("*.json"))
    saved = load_results(path)
    assert [b.custom_ids for b in saved.batches] == [ids[:1]]
    assert saved.finished_at is None
    assert [b.recorded for b in saved.batches] == [True]  # the first chunk was settled first
    unsent = {r.note_index: r for r in saved.records if r.failure is not None}
    assert sorted(unsent) == [1, 2, 3]  # the second and third chunk, none dropped
    assert all((r.failure or "").startswith("BatchNotSent: ") for r in unsent.values())
    assert all(r.draft is None and r.generation is None for r in unsent.values())
    done = await resume(
        saved.run_id,
        ledger=_ledger(),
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
            results,
            [judged_case],
            ledger=_ledger(),
            client=client,
            results_dir=tmp_path / "results",
            sleep=_no_sleep,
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
        ledger=_ledger(),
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
async def test_resume_with_cases_that_can_no_longer_be_judged_still_bills_the_answers(
    judged_case: GoldCase, tmp_path: Path
) -> None:
    """The judge twin of the draft refusal: a gold case edited while a judge batch was out must
    not drop the bill of the answers that came back."""
    results = await _draft_results(judged_case, tmp_path)
    ledger, repo = _money()
    client = FakeBatchClient(_verdict, crash_on_status=True)
    with pytest.raises(RuntimeError):
        await judge_batch(
            results,
            [judged_case],
            ledger=ledger,
            client=client,
            results_dir=tmp_path / "results",
            sleep=_no_sleep,
        )
    client.crash_on_status = False
    repo.recorded.clear()
    done = await resume(
        results.run_id,
        ledger=ledger,
        client=client,
        results_dir=tmp_path / "results",
        recordings_dir=tmp_path / "recordings",
        cases=[],  # the case was deleted: nothing is judgeable now
        sleep=_no_sleep,
        clock=_clock,
    )
    assert len(repo.recorded) == 4  # every answer that came back is billed from the answer alone
    assert repo.holds == {}
    assert done.judge is not None
    assert done.judge.verdicts == {}
    assert sorted(done.judge.failures) == _judge_ids(judged_case)
    for failure in done.judge.failures.values():
        assert failure.reason.startswith("JudgeChanged: the case changed since the batch was sent")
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
            results,
            [judged_case],
            ledger=_ledger(),
            client=client,
            results_dir=tmp_path / "results",
            sleep=_no_sleep,
        )
    client.crash_on_status = False
    monkeypatch.setattr(batches_module, "judge_prompt_sha256", lambda: "f" * 64)
    monkeypatch.setattr(replay_module, "judge_prompt_sha256", lambda: "f" * 64)
    done = await resume(
        results.run_id,
        ledger=_ledger(),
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
            ledger=_ledger(),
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
    # A chat killed outright leaves neither the intent nor the records the handler wrote: take
    # them out, as a kill between the first batch and the second would have left the file.
    first_chunk = saved.batches[0]
    killed = saved.model_copy(
        update={
            "batches": [first_chunk],
            "records": [r for r in saved.records if r.note_index == 0],
        }
    )
    save_results(killed, tmp_path / "results")
    saved = killed
    client.fail_create_on = None
    done = await resume(
        saved.run_id,
        ledger=_ledger(),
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
            ledger=_ledger(),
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


# money: holds, records, intents and the stop rule ------------------------------------------------


def _money(spent: str = "0") -> tuple[UsageLedger, FakeUsageRepository]:
    repo = FakeUsageRepository(Decimal(spent))
    return UsageLedger(repo, Decimal(5), _clock), repo


def _timeout() -> anthropic.APITimeoutError:
    return anthropic.APITimeoutError(request=httpx2.Request("POST", "https://example.invalid"))


def _ids(case: GoldCase) -> list[str]:
    return [
        DraftSlot(case_id=case.id, note_index=i, repeat=1).custom_id for i in range(len(case.notes))
    ]


class _Spy(FakeBatchClient):
    """Looks at the money and the saved file at the moment each batch is created."""

    def __init__(
        self,
        repo: FakeUsageRepository,
        results_dir: Path,
        on_status: Callable[[str], None] | None = None,
    ) -> None:
        super().__init__(_by_slot, on_status=on_status)
        self.repo = repo
        self.results_dir = results_dir
        self.at_create: list[tuple[int, RunResults]] = []

    async def create(self, requests: Any) -> str:
        saved = load_results(next(self.results_dir.glob("*.json")))
        self.at_create.append((len(self.repo.holds), saved))
        return await super().create(requests)


async def _guarded(
    case: GoldCase,
    client: FakeBatchClient,
    ledger: UsageLedger,
    tmp_path: Path,
    **kwargs: Any,
) -> RunResults:
    return await run_batch(
        _config(),
        [case],
        client=client,
        ledger=ledger,
        results_dir=tmp_path / "results",
        recordings_dir=tmp_path / "recordings",
        sleep=_no_sleep,
        clock=_clock,
        git_commit=_commit,
        **kwargs,
    )


@pytest.mark.asyncio
async def test_hold_released_when_batch_results_are_recorded(
    gold: dict[str, GoldCase], tmp_path: Path
) -> None:
    case = gold["GC-02"]
    ledger, repo = _money()
    during: list[int] = []
    client = _Spy(repo, tmp_path / "results", on_status=lambda _id: during.append(len(repo.holds)))
    done = await _guarded(case, client, ledger, tmp_path)
    held, saved = client.at_create[0]
    assert held == 1  # the chunk's worst case is held before the batch is created
    assert saved.batches[0].batch_id is None  # ... and the chunk is saved as an intent first
    assert saved.batches[0].hold_id is not None
    assert saved.batches[0].custom_ids == _ids(case)
    assert set(saved.batches[0].request_sha256) == set(_ids(case))
    assert during
    assert all(n == 1 for n in during)  # held while the batch runs
    assert repo.holds == {}  # released once the results were recorded
    assert repo.ttls == [timedelta(hours=26)]
    worst = (await estimate(_config(), [case])).usd_worst
    assert repo.log[0] == f"hold {worst}"  # the hold is the chunk's worst case, all of it
    assert repo.log[-1] == "release"
    assert all(entry.startswith("record") for entry in repo.log[1:-1])
    assert done.batches[0].hold_id is not None
    assert done.batches[0].batch_id == "msgbatch_1"


@pytest.mark.asyncio
async def test_batch_answers_are_recorded_at_the_batch_price(
    gold: dict[str, GoldCase], tmp_path: Path
) -> None:
    case = gold["GC-02"]
    ledger, repo = _money()
    done = await _guarded(case, FakeBatchClient(_by_slot), ledger, tmp_path)
    each = [cost_usd(MODEL, 1000, 10 * i + 1, batch=True) for i in range(len(case.notes))]
    assert [g.cost_usd for g, _ in repo.recorded] == each
    assert all(g.batch for g, _ in repo.recorded)
    assert all(at == NOW for _, at in repo.recorded)
    assert sum(r.generation.cost_usd for r in done.records if r.generation) == sum(each)


@pytest.mark.asyncio
async def test_chunks_are_held_and_released_one_after_another(
    gold: dict[str, GoldCase], tmp_path: Path
) -> None:
    case = gold["GC-05"]
    ids = _ids(case)
    ledger, repo = _money()
    await _guarded(case, FakeBatchClient(_by_slot), ledger, tmp_path, chunks=[ids[:2], ids[2:]])
    kinds = [entry.split()[0] for entry in repo.log]
    rest = len(ids) - 2
    assert kinds == ["hold", "record", "record", "release", "hold", *["record"] * rest, "release"]


@pytest.mark.asyncio
async def test_billed_failures_are_recorded_too(gold: dict[str, GoldCase], tmp_path: Path) -> None:
    case = gold["GC-02"]
    ledger, repo = _money()

    def answer(custom_id: str, params: dict[str, Any]) -> BatchAnswer:
        if custom_id.endswith("n0-r1"):
            return BatchFailure("errored", "overloaded_error")  # never billed
        if custom_id.endswith("n1-r1"):
            return _message("not json", output_tokens=40)  # billed, and unusable
        return _message(output_tokens=20)

    done = await _guarded(case, FakeBatchClient(answer), ledger, tmp_path)
    assert done.records[0].generation is None
    assert (done.records[1].failure or "").startswith("InvalidModelOutput")
    assert [g.output_tokens for g, _ in repo.recorded] == [40, 20]  # the failure and the good one
    assert all(g.batch for g, _ in repo.recorded)


@pytest.mark.asyncio
async def test_an_answer_whose_draft_failed_before_pass_2_reached_it_is_still_billed(
    gold: dict[str, GoldCase], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import nursing_evals.runner as runner_module

    case = gold["GC-02"]
    ledger, repo = _money()
    real = run_fdar_pipeline  # the runner's own, patched below in the runner module
    armed: list[bool] = []

    async def breaks_in_pass_2(note: Any, *args: Any, **kwargs: Any) -> Any:
        if armed and note.text == case.notes[1].text:
            raise RuntimeError("the pipeline broke before it asked for an answer")
        return await real(note, *args, **kwargs)

    monkeypatch.setattr(runner_module, "run_fdar_pipeline", breaks_in_pass_2)
    client = FakeBatchClient(_by_slot, on_status=lambda _id: armed.append(True))
    done = await _guarded(case, client, ledger, tmp_path)
    broken = done.records[1]
    assert (broken.failure or "").startswith("RuntimeError: ")
    # The batch answered it, so it was billed: its cost is kept and written to the usage table.
    assert broken.generation is not None
    assert broken.generation.batch
    assert broken.generation.cost_usd == cost_usd(MODEL, 1000, 11, batch=True)
    assert len(repo.recorded) == len(case.notes)


@pytest.mark.asyncio
async def test_a_live_batch_cannot_start_without_its_ledger(
    gold: dict[str, GoldCase], tmp_path: Path
) -> None:
    client = FakeBatchClient(_by_slot)
    with pytest.raises(ValueError, match="ledger"):
        await run_batch(
            _config(),
            [gold["GC-02"]],
            client=client,
            results_dir=tmp_path / "r",
            recordings_dir=tmp_path / "rec",
        )
    assert client.created == []
    assert not (tmp_path / "r").exists()


@pytest.mark.asyncio
async def test_a_batch_that_cannot_fit_the_cap_is_refused_before_anything_is_saved(
    gold: dict[str, GoldCase], tmp_path: Path
) -> None:
    ledger, _ = _money(spent="4.999")
    client = FakeBatchClient(_by_slot)
    with pytest.raises(AiBudgetReached):
        await _guarded(gold["GC-02"], client, ledger, tmp_path)
    assert client.created == []
    assert not (tmp_path / "results").exists()


@pytest.mark.asyncio
async def test_a_run_never_replaces_a_saved_run_with_the_same_id(
    gold: dict[str, GoldCase], tmp_path: Path
) -> None:
    case = gold["GC-02"]
    ledger, _ = _money()
    await _guarded(case, FakeBatchClient(_by_slot), ledger, tmp_path)
    again = FakeBatchClient(_by_slot)
    with pytest.raises(FileExistsError):
        await _guarded(case, again, ledger, tmp_path)
    assert again.created == []


@pytest.mark.asyncio
async def test_a_create_the_service_refused_releases_its_hold(
    gold: dict[str, GoldCase], tmp_path: Path
) -> None:
    case = gold["GC-05"]
    ids = _ids(case)
    ledger, repo = _money()
    client = FakeBatchClient(_by_slot, fail_create_on=2, create_error=BatchNotCreated("refused"))
    with pytest.raises(BatchNotCreated):
        await _guarded(case, client, ledger, tmp_path, chunks=[ids[:1], ids[1:]])
    saved = load_results(next((tmp_path / "results").glob("*.json")))
    assert [b.custom_ids for b in saved.batches] == [ids[:1]]  # the refused chunk is not kept
    assert repo.holds == {}
    unsent = [r for r in saved.records if r.failure]
    assert [r.note_index for r in unsent] == [1, 2, 3]
    assert all((r.failure or "").startswith("BatchNotSent: ") for r in unsent)


@pytest.mark.parametrize("error", [_timeout(), asyncio.CancelledError(), RuntimeError("?")])
@pytest.mark.asyncio
async def test_a_create_that_may_have_happened_keeps_its_intent_and_its_hold(
    gold: dict[str, GoldCase], tmp_path: Path, error: BaseException
) -> None:
    case = gold["GC-05"]
    ids = _ids(case)
    ledger, repo = _money()
    client = FakeBatchClient(_by_slot, fail_create_on=2, create_error=error)
    with pytest.raises(type(error)):
        await _guarded(case, client, ledger, tmp_path, chunks=[ids[:1], ids[1:3], ids[3:]])
    saved = load_results(next((tmp_path / "results").glob("*.json")))
    pending = saved.batches[1]
    assert pending.batch_id is None
    assert pending.custom_ids == ids[1:3]
    assert pending.hold_id in repo.holds  # the money stays reserved
    assert len(repo.holds) == 1  # the first chunk's hold was released; this one is kept
    by_note = {r.note_index: (r.failure or "") for r in saved.records}
    assert by_note[1].startswith("BatchUnknown: the outcome of this draft's batch is unknown")
    assert "Anthropic Console" in by_note[2]
    assert by_note[3].startswith("BatchNotSent: ")


@pytest.mark.asyncio
async def test_resume_does_not_retry_an_intent_and_does_not_release_its_hold(
    gold: dict[str, GoldCase], tmp_path: Path
) -> None:
    case = gold["GC-02"]
    ids = _ids(case)
    ledger, repo = _money()
    client = FakeBatchClient(_by_slot, fail_create_on=1, create_error=_timeout())
    with pytest.raises(anthropic.APITimeoutError):
        await _guarded(case, client, ledger, tmp_path)
    saved = load_results(next((tmp_path / "results").glob("*.json")))
    # a chat killed outright leaves the intent but not what the handler wrote
    killed = saved.model_copy(
        update={
            "records": [],
            "batches": [saved.batches[0].model_copy(update={"recorded": False})],
        }
    )
    save_results(killed, tmp_path / "results")
    done = await resume(
        saved.run_id,
        ledger=ledger,
        client=client,
        results_dir=tmp_path / "results",
        recordings_dir=tmp_path / "recordings",
        cases=[case],
        sleep=_no_sleep,
        clock=_clock,
    )
    assert client.created == []  # nothing was created again
    assert [(r.note_index, (r.failure or "")[:12]) for r in done.records] == [
        (i, "BatchUnknown") for i in range(len(ids))
    ]
    assert len(repo.holds) == 1  # the hold stays until its own expiry
    assert done.finished_at == NOW
    assert all(r.draft is None and r.generation is None for r in done.records)


@pytest.mark.asyncio
async def test_a_run_stops_before_the_next_chunk_when_spend_passes_the_estimate_by_half(
    gold: dict[str, GoldCase], tmp_path: Path
) -> None:
    case = gold["GC-05"]
    ids = _ids(case)
    ledger, repo = _money()

    def costly(custom_id: str, params: dict[str, Any]) -> anthropic.types.Message:
        return _message(input_tokens=1000, output_tokens=15_000)  # far over the expected answer

    client = FakeBatchClient(costly)
    done = await _guarded(case, client, ledger, tmp_path, chunks=[ids[:1], ids[1:3], ids[3:]])
    assert len(client.created) == 1  # no second batch
    assert [b.custom_ids for b in done.batches] == [ids[:1]]
    stopped = [r for r in done.records if r.failure]
    assert [r.note_index for r in stopped] == [1, 2, 3]
    assert all(
        r.failure == "BatchNotSent: stopped: spend passed the estimate by half" for r in stopped
    )
    assert repo.holds == {}  # the later chunks' holds were never taken
    assert [e.split()[0] for e in repo.log] == ["hold", "record", "release"]
    assert done.finished_at == NOW  # every planned draft has a record


@pytest.mark.asyncio
async def test_a_run_stops_cleanly_when_a_later_hold_would_pass_the_cap(
    gold: dict[str, GoldCase], tmp_path: Path
) -> None:
    case = gold["GC-05"]
    ids = _ids(case)
    ledger, repo = _money()
    # something else spends most of what is left once the first chunk is out
    client = FakeBatchClient(_by_slot, on_status=lambda _id: setattr(repo, "spent", Decimal("4.9")))
    done = await _guarded(case, client, ledger, tmp_path, chunks=[ids[:1], ids[1:]])
    assert len(client.created) == 1
    later = [r for r in done.records if r.failure]
    assert [r.note_index for r in later] == [1, 2, 3]
    assert all("monthly AI cap" in (r.failure or "") for r in later)
    assert all((r.failure or "").startswith("BatchNotSent: stopped: ") for r in later)
    assert done.finished_at == NOW


@pytest.mark.asyncio
async def test_resume_of_a_run_that_holds_money_needs_the_ledger(
    gold: dict[str, GoldCase], tmp_path: Path
) -> None:
    case = gold["GC-02"]
    ledger, _ = _money()
    client = FakeBatchClient(_by_slot, crash_on_status=True)
    with pytest.raises(RuntimeError):
        await _guarded(case, client, ledger, tmp_path)
    saved = load_results(next((tmp_path / "results").glob("*.json")))
    client.crash_on_status = False
    with pytest.raises(ValueError, match="ledger"):
        await resume(
            saved.run_id,
            client=client,
            results_dir=tmp_path / "results",
            recordings_dir=tmp_path / "recordings",
            cases=[case],
            sleep=_no_sleep,
            clock=_clock,
        )
    # with the ledger it finishes, records the answers and lets go of the hold
    hold_id = saved.batches[0].hold_id
    assert hold_id is not None
    repo = FakeUsageRepository()
    repo.holds[hold_id] = Decimal(1)
    done = await resume(
        saved.run_id,
        ledger=UsageLedger(repo, Decimal(5), _clock),
        client=client,
        results_dir=tmp_path / "results",
        recordings_dir=tmp_path / "recordings",
        cases=[case],
        sleep=_no_sleep,
        clock=_clock,
    )
    assert done.finished_at == NOW
    assert repo.holds == {}
    assert len(repo.recorded) == len(case.notes)


@pytest.mark.asyncio
async def test_a_judge_batch_is_held_recorded_and_released(
    judged_case: GoldCase, tmp_path: Path
) -> None:
    results = await _draft_results(judged_case, tmp_path)
    ledger, repo = _money()
    during: list[int] = []
    client = FakeBatchClient(_verdict, on_status=lambda _id: during.append(len(repo.holds)))
    judged = await judge_batch(
        results,
        [judged_case],
        ledger=ledger,
        client=client,
        results_dir=tmp_path / "results",
        sleep=_no_sleep,
    )
    assert during == [1, 1]
    asked = {
        slot.custom_id: judge_request_params(case, slot.note_index, draft)
        for case, slot, draft in judgeable(results, [judged_case])
    }
    worst = sum((p.usd_worst for p in price_judge_requests(asked, SONNET, batch=True)), Decimal(0))
    assert repo.log[0] == f"hold {worst}"  # the judge chunk's worst case, all of it
    assert repo.holds == {}
    assert len(repo.recorded) == len(judged.verdicts) == 4
    assert all(g.batch and g.model == SONNET for g, _ in repo.recorded)
    saved = load_results(next((tmp_path / "results").glob("*.json")))
    assert saved.judge_batches[0].hold_id is not None


@pytest.mark.asyncio
async def test_a_judge_batch_needs_its_ledger_and_the_cap(
    judged_case: GoldCase, tmp_path: Path
) -> None:
    results = await _draft_results(judged_case, tmp_path)
    client = FakeBatchClient(_verdict)
    with pytest.raises(ValueError, match="ledger"):
        await judge_batch(results, [judged_case], client=client, results_dir=tmp_path / "results")
    full, _ = _money(spent="4.9999")
    with pytest.raises(AiBudgetReached):
        await judge_batch(
            results, [judged_case], ledger=full, client=client, results_dir=tmp_path / "results"
        )
    assert client.created == []


@pytest.mark.asyncio
async def test_a_judge_create_that_may_have_happened_keeps_its_hold(
    judged_case: GoldCase, tmp_path: Path
) -> None:
    results = await _draft_results(judged_case, tmp_path)
    ledger, repo = _money()
    client = FakeBatchClient(_verdict, fail_create_on=1, create_error=_timeout())
    with pytest.raises(anthropic.APITimeoutError):
        await judge_batch(
            results, [judged_case], ledger=ledger, client=client, results_dir=tmp_path / "results"
        )
    saved = load_results(next((tmp_path / "results").glob("*.json")))
    assert saved.judge_batches[0].batch_id is None
    assert len(repo.holds) == 1
    assert saved.judge is not None
    assert all("BatchUnknown" in f.reason for f in saved.judge.failures.values())
    # a refusal from the service, in contrast, frees the money
    _, repo2 = _money()
    refused = FakeBatchClient(_verdict, fail_create_on=1, create_error=BatchNotCreated("no"))
    with pytest.raises(BatchNotCreated):
        await judge_batch(
            results,
            [judged_case],
            ledger=UsageLedger(repo2, Decimal(5), _clock),
            client=refused,
            results_dir=tmp_path / "other",
        )
    assert repo2.holds == {}


@pytest.mark.asyncio
async def test_the_adapter_tells_a_refusal_from_a_create_that_may_have_happened() -> None:
    def refuse(request: httpx2.Request) -> httpx2.Response:
        body = {"type": "error", "error": {"type": "invalid_request_error", "message": "no"}}
        return httpx2.Response(400, json=body)

    def broken(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("gone", request=request)

    def client_for(handler: Callable[[httpx2.Request], httpx2.Response]) -> AnthropicBatchClient:
        http = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
        return AnthropicBatchClient(
            anthropic.AsyncAnthropic(api_key=KEY, max_retries=0, http_client=http)
        )

    with pytest.raises(BatchNotCreated):
        await client_for(refuse).create([])
    with pytest.raises(ProviderUnavailable) as caught:
        await client_for(broken).create([])
    assert not isinstance(caught.value, BatchNotCreated)


# fix round: billed rejections, early stop, 5xx creates -------------------------------------------


@pytest.mark.asyncio
async def test_a_billed_answer_the_pipeline_rejects_is_recorded_in_a_batch(
    gold: dict[str, GoldCase], tmp_path: Path
) -> None:
    case = gold["GC-02"]
    ledger, repo = _money()
    empty = json.dumps({"entries": []})

    def answer(custom_id: str, params: dict[str, Any]) -> BatchAnswer:
        return _message(empty, output_tokens=30)

    done = await _guarded(case, FakeBatchClient(answer), ledger, tmp_path)
    assert all((r.failure or "").startswith("InvalidModelOutput") for r in done.records)
    each = cost_usd(MODEL, 1000, 30, batch=True)
    assert [r.generation.cost_usd for r in done.records if r.generation] == [each] * len(case.notes)
    assert [g.cost_usd for g, _ in repo.recorded] == [each] * len(case.notes)


@pytest.mark.asyncio
async def test_a_batch_run_stops_at_three_times_what_the_sent_chunks_were_expected_to_cost(
    gold: dict[str, GoldCase], tmp_path: Path
) -> None:
    case = gold["GC-05"]
    ids = _ids(case)
    ledger, repo = _money()
    est = await estimate(_config(), [case])
    first = est.items[0].usd_expected
    out = next(
        n
        for n in range(1, 16_000)
        if cost_usd(MODEL, 1000, n, batch=True) >= first * 3  # about three times the chunk's own
    )
    assert cost_usd(MODEL, 1000, out, batch=True) < est.usd_expected * Decimal("1.5")  # old rule

    def over(custom_id: str, params: dict[str, Any]) -> BatchAnswer:
        return _message(output_tokens=out)

    client = FakeBatchClient(over)
    done = await _guarded(case, client, ledger, tmp_path, chunks=[ids[:1], ids[1:3], ids[3:]])
    assert len(client.created) == 1
    stopped = [r for r in done.records if r.failure]
    assert [r.note_index for r in stopped] == [1, 2, 3]
    assert all("stopped: spend passed the estimate by half" in (r.failure or "") for r in stopped)
    assert repo.holds == {}


def _status_error(status: int) -> anthropic.APIStatusError:
    request = httpx2.Request("POST", "https://example.invalid")
    return anthropic.APIStatusError(
        "no", response=httpx2.Response(status, request=request), body=None
    )


@pytest.mark.parametrize("status", [500, 502, 503, 504, 529])
@pytest.mark.asyncio
async def test_a_server_error_on_create_may_have_made_a_batch_so_the_hold_stays(
    gold: dict[str, GoldCase], tmp_path: Path, status: int
) -> None:
    case = gold["GC-02"]
    ledger, repo = _money()
    client = FakeBatchClient(_by_slot, fail_create_on=1, create_error=_status_error(status))
    with pytest.raises(anthropic.APIStatusError):
        await _guarded(case, client, ledger, tmp_path)
    saved = load_results(next((tmp_path / "results").glob("*.json")))
    assert saved.batches[0].batch_id is None  # the intent is kept
    assert len(repo.holds) == 1  # and so is the hold
    assert (saved.records[0].failure or "").startswith("BatchUnknown")


@pytest.mark.parametrize("status", [400, 401, 413, 429])
@pytest.mark.asyncio
async def test_a_client_error_on_create_means_no_batch_so_the_hold_is_released(
    gold: dict[str, GoldCase], tmp_path: Path, status: int
) -> None:
    case = gold["GC-02"]
    ledger, repo = _money()
    client = FakeBatchClient(_by_slot, fail_create_on=1, create_error=_status_error(status))
    with pytest.raises(anthropic.APIStatusError):
        await _guarded(case, client, ledger, tmp_path)
    saved = load_results(next((tmp_path / "results").glob("*.json")))
    assert saved.batches == []
    assert repo.holds == {}
    assert (saved.records[0].failure or "").startswith("BatchNotSent")


@pytest.mark.parametrize("status", [500, 504, 529])
@pytest.mark.asyncio
async def test_the_adapter_does_not_call_a_server_error_a_refusal(status: int) -> None:
    def fail(request: httpx2.Request) -> httpx2.Response:
        body = {"type": "error", "error": {"type": "api_error", "message": "x"}}
        return httpx2.Response(status, json=body)

    http = httpx2.AsyncClient(transport=httpx2.MockTransport(fail))
    client = AnthropicBatchClient(
        anthropic.AsyncAnthropic(api_key=KEY, max_retries=0, http_client=http)
    )
    with pytest.raises(ProviderUnavailable) as caught:
        await client.create([])
    assert not isinstance(caught.value, BatchNotCreated)


# the judge in chunks -----------------------------------------------------------------------------


def _judge_ids(case: GoldCase) -> list[str]:
    """What the judge reads of a run: every note of repeat 1, in sorted order."""
    return sorted(f"{case.id}-n{n}-r1" for n in range(len(case.notes)))


@pytest.mark.asyncio
async def test_a_judge_batch_runs_in_chunks_one_after_another_each_held(
    judged_case: GoldCase, tmp_path: Path
) -> None:
    results = await _draft_results(judged_case, tmp_path)
    ids = sorted(_judge_ids(judged_case))
    ledger, repo = _money()
    client = FakeBatchClient(_verdict)
    judged = await judge_batch(
        results,
        [judged_case],
        ledger=ledger,
        client=client,
        results_dir=tmp_path / "results",
        sleep=_no_sleep,
        chunks=[ids[:2], ids[2:]],
    )
    kinds = [entry.split()[0] for entry in repo.log]
    assert kinds == ["hold", "record", "record", "release", "hold", "record", "record", "release"]
    assert [len(c) for c in client.created] == [2, 2]
    assert sorted(judged.verdicts) == ids  # both chunks' verdicts, merged
    saved = load_results(next((tmp_path / "results").glob("*.json")))
    assert [b.recorded for b in saved.judge_batches] == [True, True]
    assert saved.judge == judged


@pytest.mark.asyncio
async def test_a_judge_chunk_that_does_not_fit_stops_the_judge_cleanly(
    judged_case: GoldCase, tmp_path: Path
) -> None:
    results = await _draft_results(judged_case, tmp_path)
    ids = sorted(_judge_ids(judged_case))
    ledger, repo = _money()
    client = FakeBatchClient(
        _verdict, on_status=lambda _id: setattr(repo, "spent", Decimal("4.99"))
    )
    judged = await judge_batch(
        results,
        [judged_case],
        ledger=ledger,
        client=client,
        results_dir=tmp_path / "results",
        sleep=_no_sleep,
        chunks=[ids[:2], ids[2:]],
    )
    assert len(client.created) == 1
    assert sorted(judged.verdicts) == ids[:2]
    assert sorted(judged.failures) == ids[2:]
    assert all(
        f.reason.startswith("BatchNotSent: stopped: ") and "monthly AI cap" in f.reason
        for f in judged.failures.values()
    )
    assert repo.holds == {}


@pytest.mark.asyncio
async def test_a_judge_create_that_may_have_happened_leaves_later_chunks_unsent(
    judged_case: GoldCase, tmp_path: Path
) -> None:
    results = await _draft_results(judged_case, tmp_path)
    ids = sorted(_judge_ids(judged_case))
    ledger, repo = _money()
    client = FakeBatchClient(_verdict, fail_create_on=2, create_error=_timeout())
    with pytest.raises(anthropic.APITimeoutError):
        await judge_batch(
            results,
            [judged_case],
            ledger=ledger,
            client=client,
            results_dir=tmp_path / "results",
            sleep=_no_sleep,
            chunks=[ids[:2], ids[2:3], ids[3:]],
        )
    saved = load_results(next((tmp_path / "results").glob("*.json")))
    assert [b.batch_id for b in saved.judge_batches] == ["msgbatch_1", None]
    assert len(repo.holds) == 1  # the first was released, the second is kept
    assert saved.judge is not None
    assert sorted(saved.judge.verdicts) == ids[:2]
    assert "BatchUnknown" in saved.judge.failures[ids[2]].reason
    assert saved.judge.failures[ids[3]].reason.startswith("BatchNotSent: ")


@pytest.mark.asyncio
async def test_a_judge_stops_when_its_spend_passes_what_the_sent_chunks_were_expected_to_cost(
    judged_case: GoldCase, tmp_path: Path
) -> None:
    results = await _draft_results(judged_case, tmp_path)
    ids = sorted(_judge_ids(judged_case))
    ledger, repo = _money()

    def costly(custom_id: str, params: dict[str, Any]) -> anthropic.types.Message:
        answer = {"terms": [{"term": "c/o", "verdict": "correct"}], "violated_claims": []}
        return _message(json.dumps(answer), model=SONNET, input_tokens=1000, output_tokens=3500)

    client = FakeBatchClient(costly)
    judged = await judge_batch(
        results,
        [judged_case],
        ledger=ledger,
        client=client,
        results_dir=tmp_path / "results",
        sleep=_no_sleep,
        chunks=[ids[:2], ids[2:]],
    )
    assert len(client.created) == 1
    assert [judged.failures[c].reason for c in ids[2:]] == [
        "BatchNotSent: stopped: spend passed the estimate by half"
    ] * 2
    assert repo.holds == {}


# a judge chunk that never ran still counts --------------------------------------------------


def _second_hold_raises(repo: FakeUsageRepository, error: BaseException) -> None:
    real = repo.hold
    calls = 0

    async def hold(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise error
        return await real(*args, **kwargs)

    repo.hold = hold  # type: ignore[method-assign]


def _covered(results: RunResults, ids: list[str]) -> bool:
    assert results.judge is not None
    return all(cid in results.judge.verdicts or cid in results.judge.failures for cid in ids)


@pytest.mark.asyncio
async def test_a_judge_hold_that_fails_for_any_reason_stops_it_and_leaves_no_draft_uncounted(
    judged_case: GoldCase, tmp_path: Path
) -> None:
    results = await _draft_results(judged_case, tmp_path)
    ids = sorted(_judge_ids(judged_case))
    ledger, repo = _money()
    _second_hold_raises(repo, RuntimeError("the database went away"))
    client = FakeBatchClient(_verdict)
    judged = await judge_batch(
        results,
        [judged_case],
        ledger=ledger,
        client=client,
        results_dir=tmp_path / "results",
        sleep=_no_sleep,
        chunks=[ids[:2], ids[2:]],
    )
    assert len(client.created) == 1  # no hold, so nothing was sent for the second chunk
    assert sorted(judged.verdicts) == ids[:2]
    assert sorted(judged.failures) == ids[2:]
    assert all(
        f.reason.startswith("BatchNotSent: stopped: the usage ledger failed")
        for f in judged.failures.values()
    )
    saved = load_results(next((tmp_path / "results").glob("*.json")))
    assert saved.judge == judged
    assert _covered(saved, ids)
    metrics = compute_metrics(saved, [judged_case])
    assert metrics.judge_failures == 2.0  # two failed drafts in the one judged repeat


@pytest.mark.asyncio
async def test_a_judge_killed_between_chunks_leaves_every_draft_counted_and_resume_keeps_it(
    judged_case: GoldCase, tmp_path: Path
) -> None:
    results = await _draft_results(judged_case, tmp_path)
    ids = sorted(_judge_ids(judged_case))
    ledger, repo = _money()
    _second_hold_raises(repo, KeyboardInterrupt())  # the chat dies before the second create
    client = FakeBatchClient(_verdict)
    with pytest.raises(KeyboardInterrupt):
        await judge_batch(
            results,
            [judged_case],
            ledger=ledger,
            client=client,
            results_dir=tmp_path / "results",
            sleep=_no_sleep,
            chunks=[ids[:2], ids[2:]],
        )
    saved = load_results(next((tmp_path / "results").glob("*.json")))
    assert _covered(saved, ids)  # saved with the first intent: the rest hold a placeholder
    assert saved.judge is not None
    assert sorted(saved.judge.failures) == ids[2:]
    assert saved.judge.failures[ids[2]].reason == (
        "BatchNotSent: the run stopped before this draft's judge batch was created"
    )
    assert saved.judge.failures[ids[2]].generation is None
    done = await resume(
        saved.run_id,
        ledger=ledger,
        client=client,
        results_dir=tmp_path / "results",
        recordings_dir=tmp_path / "recordings",
        cases=[judged_case],
        sleep=_no_sleep,
        clock=_clock,
    )
    assert _covered(done, ids)
    assert compute_metrics(done, [judged_case]).judge_failures == 2.0
