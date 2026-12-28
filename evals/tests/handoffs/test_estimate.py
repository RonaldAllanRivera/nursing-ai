"""The estimate of a live handoff run: the requests the run would send, priced from their text."""

from collections.abc import Sequence
from decimal import Decimal
from typing import Any

import pytest
from nursing_core.agent.fakes import ScriptedAgentModel
from nursing_core.domain.agent import AgentLimits, AgentRequest, AgentTurn
from nursing_core.domain.errors import AiBudgetReached
from nursing_evals.handoffs.money import (
    AGENT_ANSWER_TOKENS,
    PACKED_ANSWER_TOKENS,
    check_plan,
    describe_handoffs,
    estimate_handoffs,
    price_handoff,
    reading_turns,
)
from nursing_evals.handoffs.results import Arm, HandoffConfig, HandoffSlot
from nursing_evals.money import Estimate, Priced

ARMS: tuple[Arm, ...] = ("notes", "packed", "hand", "langgraph")


def _config(arm: Arm, *case_ids: str, repeats: int = 1) -> HandoffConfig:
    return HandoffConfig(provider="anthropic", arm=arm, repeats=repeats, case_ids=case_ids)


async def _sent(kit: Any, arm: Arm, case_id: str) -> list[AgentRequest]:
    """The requests a real run of the arm makes when the model reads the chart as the estimate
    assumes it does."""

    def script(slot: HandoffSlot) -> Sequence[AgentTurn]:
        return reading_turns() if arm in ("hand", "langgraph") else [kit.answer()]

    await kit.run(arm, script, case_id)
    return kit.models[-1].requests


@pytest.mark.asyncio
@pytest.mark.parametrize("arm", ARMS)
async def test_the_estimate_prices_the_requests_a_run_really_makes(kit: Any, arm: Arm) -> None:
    config = _config(arm, "SB-01")
    requests = await _sent(kit, arm, "SB-01")

    got = await estimate_handoffs(config, list(kit.cases.values()))

    assert len(requests) == (4 if arm in ("hand", "langgraph") else 1)
    tokens = AGENT_ANSWER_TOKENS if arm in ("hand", "langgraph") else PACKED_ANSWER_TOKENS
    assert [item.custom_id for item in got.items] == ["SB-01-r1"]
    assert got.items[0].usd_expected == price_handoff(config, requests, tokens, set())
    assert got.calls == len(requests)
    assert got.expected_output_tokens == tokens


@pytest.mark.asyncio
@pytest.mark.parametrize("arm", ARMS)
async def test_every_slot_is_priced_and_held_at_the_run_limit(kit: Any, arm: Arm) -> None:
    got = await estimate_handoffs(_config(arm, repeats=3), list(kit.cases.values()))

    assert len(got.items) == 21
    assert [item.custom_id for item in got.items][:4] == [
        "SB-01-r1",
        "SB-01-r2",
        "SB-01-r3",
        "SB-02-r1",
    ]
    assert {item.usd_worst for item in got.items} == {AgentLimits().max_cost_usd}
    assert got.usd_worst == 21 * AgentLimits().max_cost_usd
    assert got.usd_expected == sum((i.usd_expected for i in got.items), Decimal(0))


@pytest.mark.asyncio
async def test_a_packed_arm_writes_the_glossary_once_and_reads_it_after(kit: Any) -> None:
    got = await estimate_handoffs(_config("notes", "SB-01", repeats=2), list(kit.cases.values()))

    first, second = got.items
    assert second.usd_expected < first.usd_expected


@pytest.mark.asyncio
async def test_an_agent_arm_prices_every_prompt_as_a_cache_write(kit: Any) -> None:
    got = await estimate_handoffs(_config("hand", "SB-01", repeats=2), list(kit.cases.values()))

    first, second = got.items
    assert second.usd_expected == first.usd_expected


@pytest.mark.asyncio
async def test_the_answer_length_can_be_given(kit: Any) -> None:
    cases = list(kit.cases.values())
    default = await estimate_handoffs(_config("hand", "SB-01"), cases)

    longer = await estimate_handoffs(_config("hand", "SB-01"), cases, expected_output_tokens=7000)

    assert longer.expected_output_tokens == 7000
    assert longer.usd_expected > default.usd_expected


def _planned(*expected: str) -> Estimate:
    items = tuple(
        Priced(f"SB-0{i}-r1", Decimal(e), Decimal("0.05")) for i, e in enumerate(expected, 1)
    )
    return Estimate(
        len(items),
        sum((i.usd_expected for i in items), Decimal(0)),
        sum((i.usd_worst for i in items), Decimal(0)),
        items,
    )


def test_a_plan_fits_when_each_hold_fits_after_the_ones_before_it() -> None:
    check_plan(_planned("0.01", "0.01", "0.01"), Decimal("0.07"))


@pytest.mark.parametrize(("cap_left", "refused"), [("0.049", "SB-01-r1"), ("0.069", "SB-03-r1")])
def test_a_plan_with_a_hold_that_does_not_fit_is_refused(cap_left: str, refused: str) -> None:
    with pytest.raises(AiBudgetReached, match=refused):
        check_plan(_planned("0.01", "0.01", "0.01"), Decimal(cap_left))


@pytest.mark.asyncio
async def test_the_description_holds_the_counts_and_the_amounts(kit: Any) -> None:
    config = _config("packed", repeats=3)
    got = await estimate_handoffs(config, list(kit.cases.values()))

    text = "\n".join(describe_handoffs(config, got))

    assert "arm: packed (claude-haiku-5-5, effort medium)" in text
    assert "handoffs: 21" in text
    assert "calls: 21" in text
    assert "expected answer: 2200 tokens a handoff" in text
    assert f"expected: ${got.usd_expected:.4f}" in text
    assert "worst case: $1.0500" in text
    assert "held before each handoff: $0.0500" in text


def test_the_reading_is_four_turns_as_the_agent_would_make_them() -> None:
    turns = reading_turns()
    assert [[c.name for c in t.tool_calls] for t in turns] == [
        ["shift_notes"],
        ["patient_summary", "vitals_trend", "meds_due", "pending_tests", "allergies"],
        ["lookup_term", "lookup_term"],
        [],
    ]
    assert turns[-1].output is not None
    ScriptedAgentModel(turns)
