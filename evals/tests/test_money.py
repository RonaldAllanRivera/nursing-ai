"""Money guards that need no database: the estimate, the chunk plan, the guard and the ledger,
over an in-memory usage table. Nothing here reaches the network or a model."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

import nursing_evals.money as money
import pytest
from nursing_core.domain.errors import AiBudgetReached, BilledError, ModelRefused
from nursing_core.domain.model_output import DraftRequest, ProviderResult
from nursing_core.domain.notes import GenerationInfo
from nursing_core.providers.anthropic import MAX_OUTPUT_TOKENS
from nursing_core.providers.pricing import cost_usd
from nursing_evals.cases import GoldCase, load_cases
from nursing_evals.echo import EchoProvider
from nursing_evals.money import (
    Chunk,
    Estimate,
    FakeUsageRepository,
    LiveRefused,
    Priced,
    RunPlan,
    UsageLedger,
    chunk_plan,
    estimate,
    guard_live,
    text_tokens,
)
from nursing_evals.results import DraftSlot, RunConfig, RunResults
from nursing_evals.runner import EvalProvider, run

NOW = datetime(2026, 11, 24, 9, 0, tzinfo=UTC)
OPUS = "claude-opus-5-5"
HAIKU = "claude-haiku-5-5"
DEMO_MEAN = 870  # the three committed demo recordings: 882, 907 and 820 output tokens


@pytest.fixture(scope="module")
def gold() -> dict[str, GoldCase]:
    return {c.id: c for c in load_cases()}


def _clock() -> datetime:
    return NOW


def _generation(cost: str = "0.10") -> GenerationInfo:
    return GenerationInfo(
        provider="anthropic",
        model=OPUS,
        prompt_version="fdar-v1",
        input_tokens=100,
        output_tokens=50,
        cost_usd=Decimal(cost),
        latency_ms=0,
    )


def _config(**changes: object) -> RunConfig:
    return RunConfig.model_validate({"provider": "anthropic", **changes})


def _fixed_tokens(text: str, model: str) -> int:
    return 1000


def _tenth_tokens(text: str, model: str) -> int:
    return len(text) // 10


# the estimate -------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_estimate_for_a_known_config(
    gold: dict[str, GoldCase], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(money, "text_tokens", _fixed_tokens)
    case = gold["GC-02"]
    got = await estimate(_config(), [case])
    each_expected = cost_usd(OPUS, 1000, DEMO_MEAN)
    each_worst = cost_usd(OPUS, 1000, MAX_OUTPUT_TOKENS)
    assert got.calls == len(case.notes)
    assert got.expected_output_tokens == DEMO_MEAN
    assert got.usd_expected == each_expected * len(case.notes)
    assert got.usd_worst == each_worst * len(case.notes)
    assert [p.custom_id for p in got.items][:2] == ["GC-02-n0-r1", "GC-02-n1-r1"]
    assert got.judge is None


@pytest.mark.asyncio
async def test_expected_output_tokens_can_be_given(
    gold: dict[str, GoldCase], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(money, "text_tokens", _fixed_tokens)
    got = await estimate(_config(), [gold["GC-02"]], expected_output_tokens=2000)
    assert got.calls > 0
    assert got.usd_expected == cost_usd(OPUS, 1000, 2000) * got.calls


def test_haiku_estimate_counts_thirty_percent_more_tokens() -> None:
    text = "x" * 350  # 100 tokens at 3.5 characters a token
    assert text_tokens(text, OPUS) == 100
    assert text_tokens(text, HAIKU) == 130
    assert text_tokens(text, "claude-sonnet-5-5") == 100


@pytest.mark.asyncio
async def test_haiku_default_output_is_thirty_percent_more_too(gold: dict[str, GoldCase]) -> None:
    opus = await estimate(_config(), [gold["GC-02"]])
    haiku = await estimate(_config(model=HAIKU), [gold["GC-02"]])
    assert opus.expected_output_tokens == DEMO_MEAN
    assert haiku.expected_output_tokens == round(DEMO_MEAN * Decimal("1.3"))
    # given by hand, the number is used as it is
    by_hand = await estimate(_config(model=HAIKU), [gold["GC-02"]], expected_output_tokens=500)
    assert by_hand.expected_output_tokens == 500


@pytest.mark.asyncio
async def test_a_batch_costs_half(gold: dict[str, GoldCase]) -> None:
    sync = await estimate(_config(), [gold["GC-02"]])
    batch = await estimate(_config(batch=True), [gold["GC-02"]])
    assert sync.calls > 0
    assert batch.usd_expected == sync.usd_expected / 2
    assert batch.usd_worst == sync.usd_worst / 2


@pytest.mark.asyncio
async def test_a_whole_glossary_is_one_cache_write_then_reads_and_worst_is_all_writes(
    gold: dict[str, GoldCase], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(money, "text_tokens", _tenth_tokens)
    case = gold["GC-02"]
    config = _config(prompt_version="fdar-v2", glossary="whole")
    got = await estimate(config, [case])
    first, second = got.items[0], got.items[1]
    assert first.usd_expected > second.usd_expected  # a write costs more than a read
    assert first.usd_worst > first.usd_expected
    assert second.usd_worst > second.usd_expected
    plain = await estimate(_config(prompt_version="fdar-v2"), [case])
    assert got.usd_expected > plain.usd_expected  # the glossary is paid for, once and then read
    # every later call reads what the first wrote, so it is cheaper than a write each time
    assert got.usd_expected < got.usd_worst


@pytest.mark.asyncio
async def test_the_judge_is_its_own_line_never_folded_in(gold: dict[str, GoldCase]) -> None:
    case = gold["GC-02"]
    without = await estimate(_config(batch=True), [case])
    with_judge = await estimate(_config(batch=True), [case], judge=True)
    assert with_judge.usd_expected == without.usd_expected
    assert with_judge.usd_worst == without.usd_worst
    assert with_judge.judge is not None
    assert with_judge.judge.model == "claude-sonnet-5-5"
    assert 0 < with_judge.judge.calls <= len(case.notes)
    assert 0 < with_judge.judge.usd_expected < with_judge.judge.usd_worst
    assert without.judge is None


@pytest.mark.asyncio
async def test_a_retrieved_arm_is_not_priced_without_its_retriever(
    gold: dict[str, GoldCase],
) -> None:
    config = _config(prompt_version="fdar-v2", glossary="retrieved")
    with pytest.raises(ValueError, match="retriever"):
        await estimate(config, [gold["GC-02"]])


# the chunk plan -----------------------------------------------------------------------------------


def _priced(count: int, expected: str, worst: str) -> Estimate:
    items = tuple(Priced(f"c-n{i}-r1", Decimal(expected), Decimal(worst)) for i in range(count))
    return Estimate(
        calls=count,
        usd_expected=sum((p.usd_expected for p in items), Decimal(0)),
        usd_worst=sum((p.usd_worst for p in items), Decimal(0)),
        items=items,
    )


@pytest.mark.asyncio
async def test_opus_run_is_chunked_to_fit_the_cap() -> None:
    cases = load_cases()
    got = await estimate(_config(repeats=2), cases)
    assert got.usd_worst > Decimal(5)
    plan = chunk_plan(got, Decimal(5))
    assert len(plan) > 1
    assert [cid for c in plan for cid in c.custom_ids] == [p.custom_id for p in got.items]
    before = Decimal(0)
    for chunk in plan:
        assert chunk.usd_worst <= Decimal(5) - before
        before += chunk.usd_expected
    assert sum((c.usd_worst for c in plan), Decimal(0)) > Decimal(
        5
    )  # one after another, not at once


def test_one_chunk_when_the_whole_worst_case_fits() -> None:
    plan = chunk_plan(_priced(4, "0.01", "0.10"), Decimal(5))
    assert plan == [
        Chunk(("c-n0-r1", "c-n1-r1", "c-n2-r1", "c-n3-r1"), Decimal("0.04"), Decimal("0.40"))
    ]


def test_later_chunks_have_less_room_by_what_the_earlier_ones_are_expected_to_cost() -> None:
    plan = chunk_plan(_priced(6, "0.25", "1.00"), Decimal(3))
    assert [len(c.custom_ids) for c in plan] == [3, 2, 1]
    assert plan[0].usd_worst == Decimal(3)
    assert plan[1].usd_worst <= Decimal(3) - plan[0].usd_expected


def test_live_run_refused_when_the_worst_case_passes_the_cap() -> None:
    with pytest.raises(AiBudgetReached):
        chunk_plan(_priced(3, "0.01", "0.50"), Decimal("0.40"))  # not even one call fits
    with pytest.raises(AiBudgetReached):
        chunk_plan(_priced(3, "0.01", "0.50"), Decimal(0))


def test_a_plan_that_cannot_place_every_call_is_refused() -> None:
    # 4 calls expected at 0.40 each overrun what is left before the last one can be placed
    with pytest.raises(AiBudgetReached):
        chunk_plan(_priced(4, "0.40", "0.50"), Decimal("1.00"))


# the guard ----------------------------------------------------------------------------------------


def _ledger(spent: str = "0") -> tuple[UsageLedger, FakeUsageRepository]:
    repo = FakeUsageRepository(Decimal(spent))
    return UsageLedger(repo, Decimal(5), _clock), repo


def test_live_run_refused_unless_ai_mode_is_live() -> None:
    ledger, _ = _ledger()
    est = _priced(2, "0.01", "0.10")
    for mode in ("mock", "replay", ""):
        with pytest.raises(LiveRefused, match="AI_MODE"):
            guard_live(_config(), ai_mode=mode, ledger=ledger, estimate=est, cap_left=Decimal(5))
    with pytest.raises(LiveRefused, match="ledger"):
        guard_live(_config(), ai_mode="live", ledger=None, estimate=est, cap_left=Decimal(5))
    plan = guard_live(_config(), ai_mode="live", ledger=ledger, estimate=est, cap_left=Decimal(5))
    assert len(plan) == 1


def test_guard_refuses_a_run_whose_first_call_cannot_fit() -> None:
    ledger, _ = _ledger()
    with pytest.raises(AiBudgetReached):
        guard_live(
            _config(),
            ai_mode="live",
            ledger=ledger,
            estimate=_priced(2, "0.01", "0.10"),
            cap_left=Decimal("0.05"),
        )


# the ledger ---------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_ledger_holds_for_26_hours_and_records_without_a_job() -> None:
    ledger, repo = _ledger(spent="1.25")
    assert await ledger.cap_left() == Decimal("3.75")
    hold_id = await ledger.hold(Decimal("2.00"))
    assert isinstance(hold_id, UUID)
    assert repo.ttls == [timedelta(hours=26)]
    assert repo.holds[hold_id] == Decimal("2.00")
    await ledger.record(_generation("0.30"))
    assert repo.recorded == [(_generation("0.30"), NOW)]
    await ledger.release(hold_id)
    assert repo.holds == {}


@pytest.mark.asyncio
async def test_the_ledger_hold_refuses_what_open_holds_leave_no_room_for() -> None:
    ledger, _ = _ledger()
    await ledger.hold(Decimal("4.00"))
    with pytest.raises(AiBudgetReached):
        await ledger.hold(Decimal("1.50"))


# a synchronous live run ---------------------------------------------------------------------------


class _Billing:
    """An eval provider that answers every draft, billing `cost` for each (or failing each)."""

    def __init__(self, cost: str = "0.01", fail: type[BilledError] | None = None) -> None:
        self.cost = cost
        self.fail = fail
        self.calls: list[str] = []

    async def draft(self, slot: DraftSlot, request: DraftRequest) -> ProviderResult:
        self.calls.append(slot.custom_id)
        generation = _generation(self.cost)
        if self.fail is not None:
            raise self.fail("it failed", generation=generation)
        echoed = await EchoProvider().draft_fdar(request)
        return ProviderResult(output=echoed.output, generation=generation)


def _plan(groups: list[list[str]], expected: str = "0.01", worst: str = "0.50") -> RunPlan:
    chunks = tuple(
        Chunk(tuple(g), Decimal(expected) * len(g), Decimal(worst) * len(g)) for g in groups
    )
    ids = [cid for g in groups for cid in g]
    est = Estimate(
        calls=len(ids),
        usd_expected=Decimal(expected) * len(ids),
        usd_worst=Decimal(worst) * len(ids),
        items=tuple(Priced(cid, Decimal(expected), Decimal(worst)) for cid in ids),
    )
    return RunPlan(est, chunks)


async def _sync(
    gold: dict[str, GoldCase],
    provider: EvalProvider,
    ledger: UsageLedger,
    plan: RunPlan,
) -> RunResults:
    return await run(
        _config(),
        [gold["GC-02"]],
        provider=provider,
        clock=_clock,
        git_commit=lambda: "abc1234",
        ledger=ledger,
        plan=plan,
    )


@pytest.mark.asyncio
async def test_a_live_sync_run_cannot_start_without_its_ledger(gold: dict[str, GoldCase]) -> None:
    with pytest.raises(ValueError, match="ledger"):
        await run(_config(), [gold["GC-02"]], provider=_Billing(), clock=_clock)
    # a batch's two passes build requests without sending any: they need no ledger
    await run(_config(batch=True), [gold["GC-02"]], provider=_Billing(), clock=_clock)


@pytest.mark.asyncio
async def test_a_sync_run_holds_each_chunk_records_each_answer_and_releases(
    gold: dict[str, GoldCase],
) -> None:
    ledger, repo = _ledger()
    plan = _plan([["GC-02-n0-r1"], ["GC-02-n1-r1", "GC-02-n2-r1"]])
    done = await _sync(gold, _Billing(), ledger, plan)
    assert [r.failure for r in done.records] == [None, None, None]
    assert repo.log == [
        "hold 0.50",
        "record 0.01",
        "release",
        "hold 1.00",
        "record 0.01",
        "record 0.01",
        "release",
    ]
    assert repo.holds == {}
    assert repo.ttls == [timedelta(hours=26)] * 2


@pytest.mark.asyncio
async def test_billed_failure_is_recorded(gold: dict[str, GoldCase]) -> None:
    ledger, repo = _ledger()
    plan = _plan([["GC-02-n0-r1", "GC-02-n1-r1", "GC-02-n2-r1"]])
    done = await _sync(gold, _Billing(fail=ModelRefused), ledger, plan)
    assert all(r.failure and r.failure.startswith("ModelRefused") for r in done.records)
    assert all(
        r.generation == _generation("0.01") for r in done.records
    )  # the record keeps its bill
    assert len(repo.recorded) == 3  # and the ledger has it
    assert repo.holds == {}


@pytest.mark.asyncio
async def test_a_sync_run_stops_when_spend_passes_the_estimate_by_half(
    gold: dict[str, GoldCase],
) -> None:
    ledger, repo = _ledger()
    # each answer bills 0.10 against an expected 0.01: after the first chunk, 0.10 > 1.5 * 0.03
    plan = _plan([["GC-02-n0-r1"], ["GC-02-n1-r1"], ["GC-02-n2-r1"]])
    provider = _Billing(cost="0.10")
    done = await _sync(gold, provider, ledger, plan)
    assert provider.calls == ["GC-02-n0-r1"]  # nothing was sent after the stop
    assert done.records[0].failure is None
    for record in done.records[1:]:
        assert record.failure == "NotSent: stopped: spend passed the estimate by half"
        assert record.generation is None
    assert repo.log == ["hold 0.50", "record 0.10", "release"]  # no later chunk was ever held


@pytest.mark.asyncio
async def test_a_sync_run_stops_cleanly_when_a_hold_would_pass_the_cap(
    gold: dict[str, GoldCase],
) -> None:
    ledger, repo = _ledger(spent="4.70")  # 0.30 left under the 5.00 cap; a chunk holds 0.50
    plan = _plan([["GC-02-n0-r1", "GC-02-n1-r1", "GC-02-n2-r1"]])
    provider = _Billing()
    done = await _sync(gold, provider, ledger, plan)
    assert provider.calls == []
    assert all(r.failure and r.failure.startswith("NotSent: stopped:") for r in done.records)
    assert "monthly AI cap" in (done.records[0].failure or "")
    assert repo.holds == {}


@pytest.mark.asyncio
async def test_a_usage_table_that_fails_keeps_the_answers_cost_in_its_record(
    gold: dict[str, GoldCase],
) -> None:
    ledger, repo = _ledger()

    async def broken(job_id: object, generation: object, at: object) -> None:
        raise RuntimeError("the database went away")

    repo.record = broken  # type: ignore[method-assign]
    plan = _plan([["GC-02-n0-r1", "GC-02-n1-r1", "GC-02-n2-r1"]])
    done = await _sync(gold, _Billing(), ledger, plan)
    assert all(r.failure and r.failure.startswith("LedgerWriteFailed") for r in done.records)
    assert all(r.generation == _generation("0.01") for r in done.records)
