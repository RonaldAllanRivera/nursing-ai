"""The agent loop, driven by a scripted model and a fake toolbox."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from nursing_core.agent.fakes import FakeToolbox, ScriptedAgentModel
from nursing_core.agent.loop import (
    AGENT_OPENING,
    add_generations,
    agent_opening,
    run_agent,
)
from nursing_core.agent.tools import ToolName
from nursing_core.domain.agent import (
    AgentLimits,
    AgentStop,
    AgentTurn,
    SourceDoc,
    ToolCall,
    ToolError,
    ToolOutcome,
)
from nursing_core.domain.errors import InvalidModelOutput, NoteUnsendable
from nursing_core.domain.handoff import ModelHandoffDraft
from nursing_core.domain.notes import GenerationInfo

START = datetime(2026, 12, 1, 6, 0, tzinfo=UTC)
PROMPT = "handoff-v1"


class _Clock:
    """A clock you move by hand."""

    def __init__(self) -> None:
        self.at = START

    def now(self) -> datetime:
        return self.at

    def move(self, seconds: float) -> None:
        self.at += timedelta(seconds=seconds)


def _generation(
    *, input_tokens: int = 10, output_tokens: int = 5, cost: str = "0.001", latency_ms: int = 3
) -> GenerationInfo:
    return GenerationInfo(
        provider="fake",
        model="fake-model",
        prompt_version=PROMPT,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cost_usd=Decimal(cost),
        latency_ms=latency_ms,
    )


def _call(call_id: str, name: str = "shift_notes", **arguments: Any) -> ToolCall:
    return ToolCall(id=call_id, name=name, arguments=arguments)


def _tool_turn(*calls: ToolCall, generation: GenerationInfo | None = None) -> AgentTurn:
    return AgentTurn(
        blocks=[
            {"type": "thinking", "thinking": "let me look", "signature": "sig-abc=="},
            *(
                {"type": "tool_use", "id": c.id, "name": c.name, "input": c.arguments}
                for c in calls
            ),
        ],
        tool_calls=list(calls),
        output=None,
        generation=generation or _generation(),
    )


def _answer_turn(generation: GenerationInfo | None = None) -> AgentTurn:
    return AgentTurn(
        blocks=[{"type": "text", "text": "{}"}],
        tool_calls=[],
        output=ModelHandoffDraft(situation=[], background=[], assessment=[], recommendation=[]),
        generation=generation or _generation(),
    )


def _doc(doc_id: str, kind: str = "note") -> SourceDoc:
    return SourceDoc(id=doc_id, kind=kind, title=doc_id, text=f"{doc_id} text")  # type: ignore[arg-type]


def _toolbox(**errors: ToolError) -> FakeToolbox:
    notes = ToolOutcome("notes text", docs=(_doc("n1"), _doc("n2")))
    allergies = ToolOutcome("allergies text", docs=(_doc("n2"), _doc("allergies", "chart")))
    return FakeToolbox(
        {
            ToolName.SHIFT_NOTES: (
                ToolOutcome("refused", error=errors["notes"]) if "notes" in errors else notes
            ),
            ToolName.ALLERGIES: allergies,
        }
    )


async def _run(
    model: ScriptedAgentModel,
    toolbox: FakeToolbox | None = None,
    limits: AgentLimits | None = None,
    clock: _Clock | None = None,
):
    return await run_agent(
        model,
        toolbox or _toolbox(),
        agent_opening(),
        prompt_version=PROMPT,
        limits=limits or AgentLimits(),
        clock=clock or _Clock(),
    )


def test_the_opening_is_one_user_text_block() -> None:
    message = agent_opening()
    assert message.role == "user"
    assert message.blocks == [{"type": "text", "text": AGENT_OPENING}]
    assert AGENT_OPENING == (
        "Write the handoff draft for this patient's shift. Read what you need with the tools first."
    )


@pytest.mark.asyncio
async def test_two_tool_calls_in_one_turn_get_one_reply() -> None:
    model = ScriptedAgentModel([_tool_turn(_call("t1"), _call("t2", "allergies")), _answer_turn()])
    run = await _run(model)
    reply = model.requests[1].messages[-1]
    assert reply.role == "user"
    assert reply.blocks == [
        {"type": "tool_result", "tool_use_id": "t1", "content": "notes text", "is_error": False},
        {
            "type": "tool_result",
            "tool_use_id": "t2",
            "content": "allergies text",
            "is_error": False,
        },
    ]
    assert run.stop is AgentStop.DONE
    assert run.output is not None
    assert run.steps == 2
    assert [c.id for c in run.tool_calls] == ["t1", "t2"]
    # Two turns of 10 in, 5 out, 0.001 and 3 ms each, summed.
    assert run.generation.input_tokens == 20
    assert run.generation.output_tokens == 10
    assert run.generation.cost_usd == Decimal("0.002")
    assert run.generation.latency_ms == 6


@pytest.mark.asyncio
async def test_blocks_go_back_unchanged() -> None:
    first = _tool_turn(_call("t1"))
    model = ScriptedAgentModel([first, _answer_turn()])
    await _run(model)
    echoed = model.requests[1].messages[1]
    assert echoed.role == "assistant"
    assert echoed.blocks == first.blocks
    assert echoed.blocks[0] == {
        "type": "thinking",
        "thinking": "let me look",
        "signature": "sig-abc==",
    }


@pytest.mark.asyncio
async def test_messages_only_grow() -> None:
    model = ScriptedAgentModel(
        [_tool_turn(_call("t1")), _tool_turn(_call("t2", "allergies")), _answer_turn()]
    )
    await _run(model)
    first, second, third = (r.messages for r in model.requests)
    assert (len(first), len(second), len(third)) == (1, 3, 5)
    assert second[: len(first)] == first
    assert third[: len(second)] == second
    assert all(isinstance(r.messages, tuple) for r in model.requests)
    assert first[0] == agent_opening()


@pytest.mark.asyncio
async def test_every_request_offers_the_toolboxs_tools() -> None:
    model = ScriptedAgentModel([_tool_turn(_call("t1")), _answer_turn()])
    await _run(model)
    assert [r.tools for r in model.requests] == [(ToolName.SHIFT_NOTES, ToolName.ALLERGIES)] * 2
    assert all(r.prompt_version == PROMPT for r in model.requests)


@pytest.mark.asyncio
async def test_a_model_that_never_calls_a_tool_can_still_answer() -> None:
    model = ScriptedAgentModel([_answer_turn()])
    run = await _run(model)
    assert run.stop is AgentStop.DONE
    assert (run.steps, run.tool_calls, run.docs) == (1, [], [])


@pytest.mark.asyncio
async def test_an_unknown_tool_gets_an_error_result_and_the_run_goes_on() -> None:
    model = ScriptedAgentModel([_tool_turn(_call("t1", "make_coffee")), _answer_turn()])
    run = await _run(model)
    block = model.requests[1].messages[-1].blocks[0]
    assert block["is_error"] is True
    assert block["tool_use_id"] == "t1"
    assert run.stop is AgentStop.DONE
    assert run.tool_calls[0].name == "make_coffee"


@pytest.mark.asyncio
async def test_bad_arguments_are_an_error_result_too() -> None:
    model = ScriptedAgentModel([_tool_turn(_call("t1", "shift_notes", extra=1)), _answer_turn()])
    run = await _run(model)
    assert model.requests[1].messages[-1].blocks[0]["is_error"] is True
    assert run.stop is AgentStop.DONE


@pytest.mark.asyncio
async def test_unsendable_notes_stop_the_run() -> None:
    model = ScriptedAgentModel([_tool_turn(_call("t1")), _answer_turn()])
    with pytest.raises(NoteUnsendable):
        await _run(model, _toolbox(notes=ToolError.UNSENDABLE))
    assert len(model.requests) == 1


@pytest.mark.asyncio
async def test_other_errors_for_the_notes_stay_error_results() -> None:
    model = ScriptedAgentModel([_tool_turn(_call("t1")), _answer_turn()])
    run = await _run(model, _toolbox(notes=ToolError.NOT_FOUND))
    assert model.requests[1].messages[-1].blocks[0]["is_error"] is True
    assert run.stop is AgentStop.DONE


@pytest.mark.asyncio
async def test_unsendable_for_another_tool_stays_an_error_result() -> None:
    toolbox = FakeToolbox(
        {
            ToolName.SHIFT_NOTES: ToolOutcome("ok", docs=(_doc("n1"),)),
            ToolName.ALLERGIES: ToolOutcome("held back", error=ToolError.UNSENDABLE),
        }
    )
    model = ScriptedAgentModel([_tool_turn(_call("t1", "allergies")), _answer_turn()])
    run = await _run(model, toolbox)
    assert model.requests[1].messages[-1].blocks[0]["is_error"] is True
    assert run.stop is AgentStop.DONE


@pytest.mark.asyncio
async def test_docs_are_kept_once_by_id_in_order() -> None:
    model = ScriptedAgentModel([_tool_turn(_call("t1"), _call("t2", "allergies")), _answer_turn()])
    run = await _run(model)
    assert [d.id for d in run.docs] == ["n1", "n2", "allergies"]


@pytest.mark.asyncio
async def test_step_cap_ends_without_a_draft() -> None:
    model = ScriptedAgentModel([_tool_turn(_call("t1")), _tool_turn(_call("t2"))])
    run = await _run(model, limits=AgentLimits(max_steps=2))
    assert run.stop is AgentStop.STEP_CAP
    assert run.output is None
    assert run.steps == 2
    assert [c.id for c in run.tool_calls] == ["t1", "t2"]
    assert len(model.requests) == 2


@pytest.mark.asyncio
async def test_token_cap_stops_before_the_next_call() -> None:
    model = ScriptedAgentModel([_tool_turn(_call("t1")), _answer_turn()])
    run = await _run(model, limits=AgentLimits(max_tokens=15))
    assert run.stop is AgentStop.TOKEN_CAP
    assert run.output is None
    assert len(model.requests) == 1
    assert run.generation.input_tokens == 10
    assert run.generation.output_tokens == 5


@pytest.mark.asyncio
async def test_cost_cap_stops_before_the_next_call() -> None:
    model = ScriptedAgentModel([_tool_turn(_call("t1")), _answer_turn()])
    run = await _run(model, limits=AgentLimits(max_cost_usd=Decimal("0.001")))
    assert run.stop is AgentStop.COST_CAP
    assert run.output is None
    assert len(model.requests) == 1
    assert run.generation.cost_usd == Decimal("0.001")


@pytest.mark.asyncio
async def test_tokens_add_up_over_turns_to_the_cap() -> None:
    # Each turn is 15 tokens, under the cap of 30 on its own: only the sum reaches it.
    turns = [_tool_turn(_call("t1")), _tool_turn(_call("t2")), _answer_turn()]
    model = ScriptedAgentModel(turns)
    run = await _run(model, limits=AgentLimits(max_tokens=30))
    assert run.stop is AgentStop.TOKEN_CAP
    assert run.output is None
    assert len(model.requests) == 2
    assert run.generation.input_tokens == 20
    assert run.generation.output_tokens == 10


@pytest.mark.asyncio
async def test_cost_adds_up_over_turns_to_the_cap() -> None:
    # Each turn costs 0.001, under the cap of 0.0015 on its own: only the sum reaches it.
    turns = [_tool_turn(_call("t1")), _tool_turn(_call("t2")), _answer_turn()]
    model = ScriptedAgentModel(turns)
    run = await _run(model, limits=AgentLimits(max_cost_usd=Decimal("0.0015")))
    assert run.stop is AgentStop.COST_CAP
    assert run.output is None
    assert len(model.requests) == 2
    assert run.generation.cost_usd == Decimal("0.002")


@pytest.mark.asyncio
async def test_the_deadline_stops_a_run_whose_clock_moved() -> None:
    clock = _Clock()

    class _SlowToolbox(FakeToolbox):
        async def call(self, name: str, arguments: Any) -> ToolOutcome:
            clock.move(60)
            return await super().call(name, arguments)

    base = _toolbox()
    toolbox = _SlowToolbox({s.name: ToolOutcome("x") for s in base.specs})
    model = ScriptedAgentModel([_tool_turn(_call("t1")), _answer_turn()])
    run = await _run(model, toolbox, AgentLimits(deadline_s=60), clock)
    assert run.stop is AgentStop.DEADLINE
    assert run.output is None
    assert len(model.requests) == 1


@pytest.mark.asyncio
async def test_a_limit_met_before_the_first_call_raises() -> None:
    clock = _Clock()

    class _JumpingClock(_Clock):
        def now(self) -> datetime:
            at = self.at
            self.at += timedelta(seconds=100)
            return at

    model = ScriptedAgentModel([])
    with pytest.raises(InvalidModelOutput, match="before the model was asked") as caught:
        await _run(model, limits=AgentLimits(deadline_s=50), clock=_JumpingClock())
    assert caught.value.generation is None
    assert model.requests == []
    assert clock.at == START


@pytest.mark.asyncio
async def test_limits_are_checked_in_order() -> None:
    # Steps, tokens and cost are all reached together: the step cap is named first.
    model = ScriptedAgentModel([_tool_turn(_call("t1"))])
    limits = AgentLimits(max_steps=1, max_tokens=1, max_cost_usd=Decimal("0.0001"))
    run = await _run(model, limits=limits)
    assert run.stop is AgentStop.STEP_CAP


@pytest.mark.asyncio
async def test_a_toolbox_that_offers_the_ai_draft_is_refused() -> None:
    toolbox = FakeToolbox({ToolName.LATEST_HANDOFF_DRAFT: ToolOutcome("a draft")})
    model = ScriptedAgentModel([_answer_turn()])
    with pytest.raises(ValueError, match="draft"):
        await _run(model, toolbox)
    assert model.requests == []


def test_add_generations_sums_usage_and_keeps_the_first_identity() -> None:
    first = GenerationInfo(
        provider="anthropic",
        model="m1",
        prompt_version="p1",
        input_tokens=10,
        output_tokens=5,
        cost_usd=Decimal("0.01"),
        latency_ms=100,
        effort="low",
        batch=True,
        cache_read_tokens=4,
        cache_creation_tokens=2,
    )
    second = GenerationInfo(
        provider="fake",
        model="m2",
        prompt_version="p2",
        input_tokens=1,
        output_tokens=2,
        cost_usd=Decimal("0.02"),
        latency_ms=7,
        effort="high",
        batch=False,
        cache_read_tokens=3,
        cache_creation_tokens=5,
    )
    total = add_generations(first, second)
    assert (total.provider, total.model, total.prompt_version) == ("anthropic", "m1", "p1")
    assert (total.effort, total.batch) == ("low", True)
    assert (total.input_tokens, total.output_tokens) == (11, 7)
    assert (total.cache_read_tokens, total.cache_creation_tokens) == (7, 7)
    assert total.cost_usd == Decimal("0.03")
    assert total.latency_ms == 107
