"""An agent's run: what a chart tool answers, the documents behind the answer, and the turns
between the model and the tools."""

from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Any, Literal, Self

from pydantic import Field, NonNegativeInt, PositiveInt, model_validator

from nursing_core.agent.tools import ToolName
from nursing_core.domain import DomainModel
from nursing_core.domain.handoff import ModelHandoffDraft
from nursing_core.domain.notes import GenerationInfo


class SourceDoc(DomainModel):
    """One note, or one part of the chart, in its original words. A handoff's quotes are checked
    against these; they never leave the app."""

    # What the model cites: "n1" for a note, a tool's name for a part of the chart, and for the
    # word list "lookup_term", then "lookup_term-2" and so on, one for each lookup.
    id: str
    kind: Literal["note", "chart"]
    title: str
    text: str = Field(repr=False)


class ToolError(StrEnum):
    UNKNOWN_TOOL = "unknown_tool"
    BAD_ARGUMENTS = "bad_arguments"
    NOT_ALLOWED = "not_allowed"
    NOT_FOUND = "not_found"
    # A source holds a tag that frames the data, or one of the run's tokens typed by hand, so it
    # can't be sent. A run that gets this for the shift's notes ends as `note_unsendable`.
    UNSENDABLE = "unsendable"


@dataclass(frozen=True)
class ToolOutcome:
    """One tool call's answer. A refusal is an answer too, with its `error`, never an exception."""

    text: str  # redacted and framed: the only part that may be sent to a model or a client
    docs: tuple[SourceDoc, ...] = field(default=(), repr=False)  # the original words behind it
    error: ToolError | None = None


class AgentMessage(DomainModel):
    """One message of a run, as the API's own content blocks. An answer's blocks go back to the
    model exactly as they came (its thinking blocks are only valid unchanged)."""

    role: Literal["user", "assistant"]
    blocks: list[dict[str, Any]] = Field(min_length=1)


class AgentRequest(DomainModel):
    """One call to the model: every message so far, and the tools it may ask for."""

    prompt_version: str
    messages: tuple[AgentMessage, ...] = Field(min_length=1)
    tools: tuple[ToolName, ...] = ()


class ToolCall(DomainModel):
    id: str
    name: str  # as the model wrote it, so it may name no real tool
    arguments: dict[str, Any]


class AgentTurn(DomainModel):
    """The model's answer to one request: it calls tools, or it writes the draft, never both."""

    blocks: list[dict[str, Any]]
    tool_calls: list[ToolCall]
    output: ModelHandoffDraft | None
    generation: GenerationInfo

    @model_validator(mode="after")
    def _calls_tools_or_answers(self) -> Self:
        if bool(self.tool_calls) == (self.output is not None):
            raise ValueError("a turn either calls tools or holds the draft")
        return self


class AgentLimits(DomainModel):
    """Where a run stops, checked before each call to the model."""

    max_steps: PositiveInt = 8  # calls to the model
    max_tokens: PositiveInt = 60_000  # in and out, over the whole run
    max_cost_usd: Annotated[Decimal, Field(gt=0)] = Decimal("0.05")
    deadline_s: Annotated[float, Field(gt=0)] = 90


class AgentStop(StrEnum):
    """Why a run ended. A run that stopped at a limit is a failed handoff (`invalid_output`)."""

    DONE = "done"
    STEP_CAP = "step_cap"
    TOKEN_CAP = "token_cap"  # noqa: S105 - a reason to stop, not a secret
    COST_CAP = "cost_cap"
    DEADLINE = "deadline"


class AgentRun(DomainModel):
    """A finished run. One that stopped at a limit has no draft: half a handoff is never shown."""

    stop: AgentStop
    output: ModelHandoffDraft | None
    steps: NonNegativeInt
    tool_calls: list[ToolCall]
    docs: list[SourceDoc] = Field(repr=False)  # every document a tool returned, once, in order
    generation: GenerationInfo  # tokens, cost and time summed over the turns

    @model_validator(mode="after")
    def _only_a_finished_run_has_a_draft(self) -> Self:
        if (self.stop is AgentStop.DONE) != (self.output is not None):
            raise ValueError("a finished run, and only a finished run, has a draft")
        return self
