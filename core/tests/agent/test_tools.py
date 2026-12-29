"""The chart tools' names, descriptions and arguments: what a model and an MCP client are told."""

import re
from typing import Any

import pytest
from nursing_core.agent.tools import AGENT_TOOLS, PACKED_TOOLS, TOOL_SPECS, ToolName, ToolSpec
from nursing_core.glossary.seed import wording_problems
from pydantic import ValidationError

SPECS = [pytest.param(spec, id=name.value) for name, spec in TOOL_SPECS.items()]
# A reading or a fact is listed with its time. What it means is the nurse's to say.
JUDGEMENT = re.compile(
    r"\b(?:ab)?normal\b|\b(?:rising|falling|worsening|improving|worse|better|urgent|critical"
    r"|should|recommend\w*|notify|refer|call the (?:doctor|physician))\b",
    re.IGNORECASE,
)
# The keywords Claude takes in a strict tool's schema; a length or range limit there is a 400.
STRICT_KEYWORDS = {"type", "properties", "required", "additionalProperties", "description"}


def keywords(schema: dict[str, Any]) -> set[str]:
    """Every keyword used in the schema, at any depth; property names are not keywords."""
    found = set(schema)
    for prop in schema.get("properties", {}).values():
        found |= keywords(prop)
    return found


def test_every_tool_has_one_spec_under_its_own_name() -> None:
    assert list(TOOL_SPECS) == list(ToolName)
    assert all(spec.name is name for name, spec in TOOL_SPECS.items())


def test_no_tool_takes_a_patient_argument() -> None:
    taken = {name: list(spec.input_schema()["properties"]) for name, spec in TOOL_SPECS.items()}
    assert taken.pop(ToolName.LOOKUP_TERM) == ["term"]
    assert all(arguments == [] for arguments in taken.values())


@pytest.mark.parametrize("spec", SPECS)
def test_every_schema_refuses_extra_arguments(spec: ToolSpec) -> None:
    schema = spec.input_schema()
    assert schema["type"] == "object"
    assert schema["additionalProperties"] is False
    assert schema["required"] == list(schema["properties"])
    good = {"term": "hilo"} if spec.name is ToolName.LOOKUP_TERM else {}
    spec.arguments.model_validate(good)
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        spec.arguments.model_validate({**good, "encounter_id": "another patient's"})


@pytest.mark.parametrize("spec", SPECS)
def test_every_schema_is_one_a_strict_tool_accepts(spec: ToolSpec) -> None:
    assert keywords(spec.input_schema()) <= STRICT_KEYWORDS


def test_a_term_is_one_to_80_characters() -> None:
    lookup = TOOL_SPECS[ToolName.LOOKUP_TERM].arguments
    lookup.model_validate({"term": "x" * 80})
    for term in ("", "x" * 81):
        with pytest.raises(ValidationError):
            lookup.model_validate({"term": term})


@pytest.mark.parametrize("spec", SPECS)
def test_tool_descriptions_give_no_advice(spec: ToolSpec) -> None:
    properties = spec.input_schema()["properties"].values()
    for text in (spec.description, *(prop["description"] for prop in properties)):
        assert wording_problems(text) == []
        assert JUDGEMENT.search(text) is None


def test_the_agent_is_never_offered_a_handoff_draft() -> None:
    # A handoff is never written from an earlier AI draft.
    assert set(ToolName) - set(AGENT_TOOLS) == {ToolName.LATEST_HANDOFF_DRAFT}


def test_a_packed_request_reads_all_the_agent_may_but_the_word_list() -> None:
    # The glossary is sent whole there, so nothing is looked up.
    assert set(AGENT_TOOLS) - set(PACKED_TOOLS) == {ToolName.LOOKUP_TERM}
