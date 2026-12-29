"""The registry of chart tools: names, descriptions and arguments. No bodies here.

Every place that offers the tools (our own agent, the MCP server) lists these specs, so a model
reads the same words everywhere. No tool takes a patient: the caller decides that. A description
says what the tool reads, never what a reading means or what care to give.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Annotated, Any, Final

from pydantic import Field, StringConstraints

from nursing_core.domain import DomainModel


class ToolName(StrEnum):
    PATIENT_SUMMARY = "patient_summary"
    SHIFT_NOTES = "shift_notes"
    VITALS_TREND = "vitals_trend"
    MEDS_DUE = "meds_due"
    PENDING_TESTS = "pending_tests"
    ALLERGIES = "allergies"
    LATEST_HANDOFF_DRAFT = "latest_handoff_draft"
    LOOKUP_TERM = "lookup_term"


class NoArguments(DomainModel):
    pass


class LookupTermArguments(DomainModel):
    # The length limit is said in words too, because the listed schema can't carry it (below).
    term: Annotated[str, StringConstraints(min_length=1, max_length=80)] = Field(
        description="One word or abbreviation as the note writes it, at most 80 characters."
    )


# Claude refuses a strict tool whose schema limits a string's length, so the listed schema leaves
# these out and the arguments' own model checks them on every call. "title" only repeats the name.
_UNLISTED: Final = frozenset({"title", "minLength", "maxLength"})


@dataclass(frozen=True)
class ToolSpec:
    name: ToolName
    description: str
    arguments: type[DomainModel]

    def input_schema(self) -> dict[str, Any]:
        """The arguments' JSON schema, the same for every client: every field is required and no
        other is taken."""
        fields: dict[str, dict[str, Any]] = self.arguments.model_json_schema().get("properties", {})
        return {
            "type": "object",
            "properties": {
                name: {key: value for key, value in schema.items() if key not in _UNLISTED}
                for name, schema in fields.items()
            },
            "required": list(fields),
            "additionalProperties": False,
        }


_SPECS: Final = (
    ToolSpec(
        ToolName.PATIENT_SUMMARY,
        "This patient's age, sex, ward and bed, code status, lines and tubes, and fall-risk score,"
        " as the chart holds them. The patient is fixed, so it takes no arguments.",
        NoArguments,
    ),
    ToolSpec(
        ToolName.SHIFT_NOTES,
        "The rough notes nurses typed for this patient on this shift, oldest first, each with its"
        " time and its own source id. Never a draft written by an AI.",
        NoArguments,
    ),
    ToolSpec(
        ToolName.VITALS_TREND,
        "This patient's charted vital signs, oldest first, each reading with its time. It lists"
        " the readings and doesn't interpret them.",
        NoArguments,
    ),
    ToolSpec(
        ToolName.MEDS_DUE,
        "The medicines the chart lists as due for this patient, each with the dose, route and due"
        " time written there.",
        NoArguments,
    ),
    ToolSpec(
        ToolName.PENDING_TESTS,
        "The tests the chart lists as pending for this patient, each with the time it was sent, if"
        " there is one.",
        NoArguments,
    ),
    ToolSpec(
        ToolName.ALLERGIES,
        "The allergies in this patient's chart. It says when the chart records that there are none"
        " known, and when it holds no allergy record at all.",
        NoArguments,
    ),
    ToolSpec(
        ToolName.LATEST_HANDOFF_DRAFT,
        "The newest handoff draft for this patient, if there is one. It is an unsigned draft"
        " written by an AI, not part of the record. This never starts a new draft.",
        NoArguments,
    ),
    ToolSpec(
        ToolName.LOOKUP_TERM,
        "What a ward abbreviation or a Taglish word means, from the app's own word list. A word"
        " with more than one meaning lists them all. It explains words only, and never care.",
        LookupTermArguments,
    ),
)
TOOL_SPECS: Final[Mapping[ToolName, ToolSpec]] = {spec.name: spec for spec in _SPECS}

# What our own agent may call. A handoff is never written from an earlier AI draft.
AGENT_TOOLS: Final[tuple[ToolName, ...]] = tuple(
    name for name in ToolName if name is not ToolName.LATEST_HANDOFF_DRAFT
)

# What code reads for the model when it is asked only once: every agent tool but the word lookup,
# as the glossary is sent whole.
PACKED_TOOLS: Final[tuple[ToolName, ...]] = tuple(
    name for name in AGENT_TOOLS if name is not ToolName.LOOKUP_TERM
)
