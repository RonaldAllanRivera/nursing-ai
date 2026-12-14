"""The stand-ins that tests of an agent use: they must refuse what the real ones refuse."""

import pytest
from nursing_core.agent.fakes import FakeToolbox
from nursing_core.agent.tools import TOOL_SPECS, ToolName
from nursing_core.domain.agent import SourceDoc, ToolError, ToolOutcome
from nursing_core.ports import Toolbox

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
