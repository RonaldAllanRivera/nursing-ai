"""Stand-ins for tests and evals: a toolbox with canned answers."""

from collections.abc import Mapping
from typing import Any

from pydantic import ValidationError

from nursing_core.agent.tools import TOOL_SPECS, ToolName, ToolSpec
from nursing_core.domain.agent import ToolError, ToolOutcome


class FakeToolbox:
    """Core's `Toolbox` with one canned answer per tool, and every call it got in `calls`.

    It has only the tools it was given answers for, and it refuses an unknown name and wrong
    arguments the way the real one must, so a test can't pass on a call the real one would refuse.
    """

    def __init__(self, answers: Mapping[ToolName, ToolOutcome]) -> None:
        self._answers = dict(answers)
        self.specs: tuple[ToolSpec, ...] = tuple(TOOL_SPECS[name] for name in self._answers)
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call(self, name: str, arguments: Mapping[str, Any]) -> ToolOutcome:
        self.calls.append((name, dict(arguments)))
        spec = next((spec for spec in self.specs if spec.name == name), None)
        if spec is None:
            return ToolOutcome("There is no tool with that name.", error=ToolError.UNKNOWN_TOOL)
        try:
            spec.arguments.model_validate(dict(arguments))
        except ValidationError:
            return ToolOutcome(
                "This tool doesn't take those arguments.", error=ToolError.BAD_ARGUMENTS
            )
        return self._answers[spec.name]
