"""The money rules of a live handoff run: a hold per handoff, every bill recorded as it arrives,
and nothing more sent once the money or its record can't be trusted."""

import asyncio
from collections.abc import Callable, Sequence
from decimal import Decimal
from typing import Any

import pytest
from nursing_core.agent.fakes import ScriptedAgentModel
from nursing_core.domain.errors import (
    AiBudgetReached,
    InvalidModelOutput,
    ModelRefused,
    ProviderUnavailable,
)
from nursing_evals.handoffs.money import HandoffBudget, reading_turns
from nursing_evals.handoffs.results import Arm, HandoffResults, HandoffSlot
from nursing_evals.money import STOPPED, Estimate, FakeUsageRepository, Priced, UsageLedger
from nursing_evals.recordings import RecordingNotSaved

SENT = "needs a fresh OK"


def _estimate(*expected: str, repeats: int = 1) -> Estimate:
    """An estimate of SB-01's handoffs, one per amount."""
    items = tuple(
        Priced(f"SB-01-r{i}", Decimal(e), Decimal("0.05")) for i, e in enumerate(expected, 1)
    )
    return Estimate(len(items), sum((i.usd_expected for i in items), Decimal(0)), Decimal(0), items)


class _Run:
    """One run of SB-01 under a budget: the usage table, and the models that were asked."""

    def __init__(
        self,
        kit: Any,
        script: Callable[[HandoffSlot], Sequence[Any]],
        *expected: str,
        repo: FakeUsageRepository | None = None,
        cap: str = "5",
    ) -> None:
        self.kit = kit
        self.repo = repo or FakeUsageRepository()
        self.models: list[ScriptedAgentModel] = []

        def model_of(slot: HandoffSlot) -> ScriptedAgentModel:
            model = ScriptedAgentModel(script(slot))
            self.models.append(model)
            return model

        self.budget = HandoffBudget(
            UsageLedger(self.repo, Decimal(cap)), _estimate(*expected), model_of
        )
        self.repeats = len(expected)

    async def go(self, arm: Arm = "packed") -> HandoffResults:
        return await self.kit.run(
            arm,
            [],
            "SB-01",
            repeats=self.repeats,
            model_for=self.budget.model_for,
            handoff_ended=self.budget.handoff_ended,
        )

    @property
    def sent(self) -> int:
        return sum(len(m.requests) for m in self.models)


def _ok(kit: Any, cost: str = "0.001") -> Callable[[HandoffSlot], Sequence[Any]]:
    return lambda slot: [kit.answer(cost_usd=Decimal(cost))]


@pytest.mark.asyncio
async def test_each_handoff_is_held_and_released_and_every_turn_recorded(kit: Any) -> None:
    run = _Run(kit, lambda _: reading_turns(), "0.01", "0.01")

    results = await run.go("hand")

    assert [r.failure for r in results.records] == [None, None]
    one = ["hold 0.05", "record 0", "record 0", "record 0", "record 0", "release"]
    assert run.repo.log == one * 2
    assert run.repo.holds == {}
    assert run.budget.spend().needs_a_fresh_ok is False


@pytest.mark.asyncio
async def test_a_turn_is_recorded_before_the_next_one_is_sent(kit: Any) -> None:
    seen: list[int] = []
    repo = FakeUsageRepository()

    class Watching(ScriptedAgentModel):
        async def turn(self, request: Any) -> Any:
            seen.append(len(repo.recorded))
            return await super().turn(request)

    budget = HandoffBudget(
        UsageLedger(repo, Decimal(5)), _estimate("0.01"), lambda _: Watching(reading_turns())
    )
    await kit.run(
        "hand", [], "SB-01", model_for=budget.model_for, handoff_ended=budget.handoff_ended
    )

    assert seen == [0, 1, 2, 3]


@pytest.mark.asyncio
async def test_the_run_stops_once_it_billed_half_again_the_whole_estimate(kit: Any) -> None:
    run = _Run(kit, _ok(kit, "0.02"), "0.004", "0.004", "0.004", "0.004")  # the whole: 0.016

    results = await run.go()

    # 0.02 is within 0.024 (one handoff's 0.004 would not be), 0.04 is past it.
    assert [r.failure for r in results.records] == [
        None,
        None,
        f"NotSent: {STOPPED}",
        f"NotSent: {STOPPED}",
    ]
    assert run.sent == 2
    assert run.repo.log.count("hold 0.05") == 2
    check = run.budget.spend()
    assert (check.billed, check.expected) == (Decimal("0.04"), Decimal("0.008"))
    assert check.needs_a_fresh_ok
    assert check.stopped == STOPPED


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        ProviderUnavailable("the AI service did not answer in time"),
        InvalidModelOutput("no bill came with it"),
    ],
)
async def test_a_turn_with_no_known_bill_keeps_its_hold(kit: Any, error: Exception) -> None:
    run = _Run(kit, lambda s: [error] if s.repeat == 1 else [kit.answer()], "0.01", "0.01")

    results = await run.go()

    assert results.records[0].failure == f"{type(error).__name__}: {error}"
    assert results.records[1].failure is None  # the run goes on
    assert run.repo.log == ["hold 0.05", "hold 0.05", "record 0.001", "release"]
    assert list(run.repo.holds.values()) == [Decimal("0.05")]
    assert run.budget.kept_holds == 1


@pytest.mark.asyncio
async def test_a_billed_failure_is_recorded_and_its_hold_released(kit: Any) -> None:
    refused = ModelRefused("the model declined this request", generation=kit.generation())
    run = _Run(kit, lambda _: [refused], "0.01")

    await run.go()

    assert run.repo.log == ["hold 0.05", "record 0.001", "release"]
    assert run.budget.billed == Decimal("0.001")


@pytest.mark.asyncio
async def test_a_providers_own_words_reach_no_record(kit: Any) -> None:
    leak = RuntimeError("request body: Juan dela Cruz, sk-ant-secret")
    run = _Run(kit, lambda _: [leak], "0.01")

    (record,) = (await run.go()).records

    assert record.failure == "CallFailed: the call stopped on RuntimeError"
    assert len(run.repo.holds) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("arm", ["packed", "hand", "langgraph"])
async def test_a_cancelled_turn_keeps_its_hold(kit: Any, arm: Arm) -> None:
    sent = asyncio.Event()

    class NeverAnswers(ScriptedAgentModel):
        async def turn(self, request: Any) -> Any:
            sent.set()
            await asyncio.Event().wait()

    repo = FakeUsageRepository()
    budget = HandoffBudget(
        UsageLedger(repo, Decimal(5)), _estimate("0.01"), lambda _: NeverAnswers([])
    )
    run = asyncio.create_task(
        kit.run(arm, [], "SB-01", model_for=budget.model_for, handoff_ended=budget.handoff_ended)
    )
    await sent.wait()
    run.cancel()  # from outside, as Ctrl-C does

    with pytest.raises(asyncio.CancelledError):
        await run

    assert repo.log == ["hold 0.05"]
    assert budget.kept_holds == 1


class _NoRecords(FakeUsageRepository):
    async def record(self, job_id: Any, generation: Any, at: Any) -> None:
        raise ConnectionError("password=hunter2")


@pytest.mark.asyncio
async def test_a_failed_usage_write_keeps_the_answer_and_sends_nothing_more(kit: Any) -> None:
    run = _Run(kit, _ok(kit), "0.01", "0.01", repo=_NoRecords())

    results = await run.go()

    stopped = "stopped: the usage ledger failed (ConnectionError)"
    assert results.records[0].draft is not None
    assert results.records[1].failure == f"NotSent: {stopped}"
    assert run.sent == 1
    assert len(run.repo.holds) == 1  # its cost is in no row yet
    assert run.budget.spend().stopped == stopped


@pytest.mark.asyncio
@pytest.mark.parametrize("arm", ["hand", "langgraph"])
async def test_a_failed_usage_write_stops_an_agent_before_its_next_turn(kit: Any, arm: Arm) -> None:
    run = _Run(kit, lambda _: reading_turns(), "0.01", repo=_NoRecords())

    (record,) = (await run.go(arm)).records

    assert run.sent == 1
    assert record.failure == "stopped midway: the usage ledger failed (ConnectionError)"
    assert record.generation is not None


class _NoRelease(FakeUsageRepository):
    async def release(self, hold_id: Any) -> None:
        raise ConnectionError("password=hunter2")


@pytest.mark.asyncio
async def test_a_failed_release_loses_no_record_and_sends_nothing_more(kit: Any) -> None:
    run = _Run(kit, _ok(kit), "0.01", "0.01", repo=_NoRelease())

    results = await run.go()

    assert results.records[0].failure is None
    assert results.records[1].failure == (
        "NotSent: stopped: the usage ledger failed (ConnectionError)"
    )
    assert run.sent == 1
    assert run.budget.spend().needs_a_fresh_ok


@pytest.mark.asyncio
async def test_a_hold_the_cap_refuses_sends_nothing(kit: Any) -> None:
    run = _Run(kit, _ok(kit), "0.01", "0.01", cap="0.04")

    results = await run.go()

    assert run.sent == 0
    assert [r.failure for r in results.records] == [
        "NotSent: stopped: the monthly AI cap would be passed"
    ] * 2
    assert results.records[0].generation is None


class _NoHolds(FakeUsageRepository):
    async def hold(self, *args: Any, **kwargs: Any) -> Any:
        raise ConnectionError("password=hunter2")


@pytest.mark.asyncio
async def test_a_hold_that_cannot_be_placed_names_the_error_only(kit: Any) -> None:
    run = _Run(kit, _ok(kit), "0.01", repo=_NoHolds())

    (record,) = (await run.go()).records

    assert run.sent == 0
    assert record.failure == "NotSent: stopped: the usage ledger failed (ConnectionError)"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "why"),
    [
        (
            AiBudgetReached("the AI usage limit is reached"),
            "stopped: the AI usage limit is reached",
        ),
        (
            RecordingNotSaved("the answer could not be saved"),
            "stopped: an answer could not be saved",
        ),
    ],
)
async def test_the_account_limit_or_an_unsaved_answer_stops_the_run(
    kit: Any, error: Exception, why: str
) -> None:
    if isinstance(error, RecordingNotSaved):
        error.generation = kit.generation()
    run = _Run(kit, lambda _: [error], "0.01", "0.01")

    results = await run.go()

    assert run.sent == 1
    assert results.records[1].failure == f"NotSent: {why}"
    assert run.budget.billed == (Decimal("0.001") if "saved" in why else Decimal(0))


_SLOW = ProviderUnavailable("the AI service did not answer in time")


def _outcomes(kit: Any, pattern: str) -> Callable[[HandoffSlot], Sequence[Any]]:
    """One handoff per letter: s is a timeout, o an answer."""
    return lambda slot: [_SLOW if pattern[slot.repeat - 1] == "s" else kit.answer()]


@pytest.mark.asyncio
async def test_three_handoffs_in_a_row_with_no_known_bill_stop_the_run(kit: Any) -> None:
    run = _Run(kit, _outcomes(kit, "sssoo"), *["0.001"] * 5)

    results = await run.go()

    why = "stopped: 3 handoffs in a row ended with no known bill"
    assert [r.failure for r in results.records][3:] == [f"NotSent: {why}"] * 2
    assert run.sent == 3
    assert run.budget.spend().stopped == why
    assert run.budget.held == Decimal("0.15")


@pytest.mark.asyncio
async def test_a_known_bill_starts_the_count_again(kit: Any) -> None:
    pattern = "ssoss"
    run = _Run(kit, _outcomes(kit, pattern), *["0.001"] * 5)

    await run.go()

    assert run.sent == 5
    assert run.budget.spend().stopped is None
    assert run.budget.held == Decimal("0.20")


@pytest.mark.asyncio
async def test_the_third_unknown_bill_stops_the_run_even_on_the_last_handoff(kit: Any) -> None:
    run = _Run(kit, _outcomes(kit, "sss"), *["0.001"] * 3)

    await run.go()

    assert run.budget.spend().needs_a_fresh_ok


@pytest.mark.asyncio
async def test_each_handoff_holds_what_the_estimate_says_it_can_cost(kit: Any) -> None:
    repo = FakeUsageRepository()
    item = Priced("SB-01-r1", Decimal("0.1"), Decimal("0.67"))
    got = Estimate(1, item.usd_expected, item.usd_worst, (item,))
    budget = HandoffBudget(
        UsageLedger(repo, Decimal(5)), got, lambda _: ScriptedAgentModel([kit.answer()])
    )

    await kit.run(
        "packed", [], "SB-01", model_for=budget.model_for, handoff_ended=budget.handoff_ended
    )

    assert repo.log[0] == "hold 0.67"
