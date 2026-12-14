"""What a chart tool answers, and the documents behind the answer."""

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Literal

from pydantic import Field

from nursing_core.domain import DomainModel


class SourceDoc(DomainModel):
    """One note, or one part of the chart, in its original words. A handoff's quotes are checked
    against these; they never leave the app."""

    id: str  # what the model cites: "n1" for a note, a tool's name for a part of the chart
    kind: Literal["note", "chart"]
    title: str
    text: str = Field(repr=False)


class ToolError(StrEnum):
    UNKNOWN_TOOL = "unknown_tool"
    BAD_ARGUMENTS = "bad_arguments"
    NOT_ALLOWED = "not_allowed"
    NOT_FOUND = "not_found"


@dataclass(frozen=True)
class ToolOutcome:
    """One tool call's answer. A refusal is an answer too, with its `error`, never an exception."""

    text: str  # redacted and framed: the only part that may be sent to a model or a client
    docs: tuple[SourceDoc, ...] = field(default=(), repr=False)  # the original words behind it
    error: ToolError | None = None
