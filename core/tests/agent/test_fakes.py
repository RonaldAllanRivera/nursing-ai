"""The stand-ins that tests of an agent use: they must refuse what the real ones refuse."""

from decimal import Decimal

import pytest
from nursing_core.agent.fakes import FakeToolbox, ScriptedAgentModel
from nursing_core.agent.tools import TOOL_SPECS, ToolName
from nursing_core.domain.agent import (
    AgentMessage,
    AgentRequest,
    AgentTurn,
    SourceDoc,
    ToolCall,
    ToolError,
    ToolOutcome,
)
from nursing_core.domain.errors import ProviderUnavailable
from nursing_core.domain.notes import GenerationInfo
from nursing_core.ports import AgentModel, Toolbox

NOTES = ToolOutcome(
    text='<source id="n1" title="0510">[PATIENT_1] weak</source>',
    docs=(SourceDoc(id="n1", kind="note", title="0510", text="Perpetua weak"),),
)


@pytest.mark.asyncio
async def test_canned_answers_come_back_and_calls_are_kept_in_order() -> None:
    toolbox: Toolbox = (fake := FakeToolbox({ToolName.SHIFT_NOTES: NOTES}))
    assert await toolbox.call("shift_notes", {}) is NOTES
    assert await toolbox.call("shift_notes", {}) is NOTES
    assert fake.calls == [("shift_notes", {}), ("shift_notes", {})]
    assert toolbox.specs == (TOOL_SPECS[ToolName.SHIFT_NOTES],)


@pytest.mark.asyncio
async def test_a_tool_it_does_not_have_is_an_error_answer() -> None:
    fake = FakeToolbox({ToolName.SHIFT_NOTES: NOTES})
    for name in ("delete_note", "allergies"):
        outcome = await fake.call(name, {})
        assert outcome.error is ToolError.UNKNOWN_TOOL
        assert outcome.docs == ()
    assert [name for name, _ in fake.calls] == ["delete_note", "allergies"]


@pytest.mark.asyncio
async def test_arguments_the_tool_does_not_take_are_an_error_answer() -> None:
    fake = FakeToolbox({ToolName.SHIFT_NOTES: NOTES})
    outcome = await fake.call("shift_notes", {"encounter_id": "another patient's"})
    assert outcome.error is ToolError.BAD_ARGUMENTS
    assert "another patient's" not in outcome.text


def test_an_outcome_never_prints_the_original_words() -> None:
    assert "Perpetua" not in repr(NOTES)
    assert "Perpetua" not in repr(NOTES.docs)


def _turn(call_id: str) -> AgentTurn:
    return AgentTurn(
        blocks=[{"type": "tool_use", "id": call_id, "name": "shift_notes", "input": {}}],
        tool_calls=[ToolCall(id=call_id, name="shift_notes", arguments={})],
        output=None,
        generation=GenerationInfo(
            provider="fake",
            model="fake-model",
            prompt_version="handoff-v1",
            input_tokens=1,
            output_tokens=1,
            cost_usd=Decimal(0),
            latency_ms=0,
        ),
    )


def _request(text: str) -> AgentRequest:
    message = AgentMessage(role="user", blocks=[{"type": "text", "text": text}])
    return AgentRequest(prompt_version="handoff-v1", messages=(message,))


@pytest.mark.asyncio
async def test_a_scripted_model_plays_its_turns_in_order_and_keeps_the_requests() -> None:
    model: AgentModel = (
        fake := ScriptedAgentModel([_turn("t1"), ProviderUnavailable("down"), _turn("t2")])
    )
    assert await model.turn(_request("one")) == _turn("t1")
    with pytest.raises(ProviderUnavailable):
        await model.turn(_request("two"))
    assert await model.turn(_request("three")) == _turn("t2")
    assert fake.requests == [_request("one"), _request("two"), _request("three")]


@pytest.mark.asyncio
async def test_a_script_that_runs_out_fails_the_test_rather_than_the_run() -> None:
    # An agent's code may catch an Exception and end the run "normally". Asking for one turn too
    # many is a mistake in the code under test, so it must not look like a provider's error.
    with pytest.raises(AssertionError, match="no turn left"):
        await ScriptedAgentModel([]).turn(_request("one"))
