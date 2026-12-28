"""What the handoff tests share: the cases, and a model that plays a script for each handoff."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from nursing_core.agent.fakes import ScriptedAgentModel
from nursing_core.clock import FixedClock
from nursing_core.domain.agent import AgentTurn, ToolCall
from nursing_core.domain.handoff import ModelHandoffDraft, ModelHandoffLine, ModelSourceQuote
from nursing_core.domain.notes import GenerationInfo
from nursing_evals.cases import HandoffCase, load_handoff_cases
from nursing_evals.handoffs.results import Arm, HandoffConfig, HandoffResults, HandoffSlot
from nursing_evals.handoffs.runner import run_handoffs

NOW = datetime(2026, 11, 30, 9, 0, tzinfo=UTC)

type Step = AgentTurn | Exception
type Script = Sequence[Step] | Callable[[HandoffSlot], Sequence[Step]]


@dataclass
class Kit:
    cases: dict[str, HandoffCase]
    models: list[ScriptedAgentModel] = field(default_factory=list[ScriptedAgentModel])

    def generation(self, **changes: Any) -> GenerationInfo:
        usage = {
            "provider": "anthropic",
            "model": "claude-haiku-5-5",
            "prompt_version": "handoff-v1",
            "input_tokens": 100,
            "output_tokens": 10,
            "cost_usd": Decimal("0.001"),
            "latency_ms": 100,
        }
        return GenerationInfo.model_validate({**usage, **changes})

    def line(self, text: str, *quotes: tuple[str, str], own: bool = False) -> ModelHandoffLine:
        return ModelHandoffLine(
            text=text,
            sources=[ModelSourceQuote(source_id=s, quote=q) for s, q in quotes],
            own_wording=own,
        )

    def answer(self, *lines: ModelHandoffLine, **generation: Any) -> AgentTurn:
        draft = ModelHandoffDraft(
            situation=list(lines), background=[], assessment=[], recommendation=[]
        )
        return AgentTurn(
            blocks=[{"type": "text", "text": draft.model_dump_json()}],
            tool_calls=[],
            output=draft,
            generation=self.generation(**generation),
        )

    def calls(self, *asked: tuple[str, Mapping[str, Any]], **generation: Any) -> AgentTurn:
        calls = [
            ToolCall(id=f"call-{i}", name=name, arguments=dict(arguments))
            for i, (name, arguments) in enumerate(asked)
        ]
        return AgentTurn(
            blocks=[{"type": "tool_use", **c.model_dump(exclude={"arguments"})} for c in calls],
            tool_calls=calls,
            output=None,
            generation=self.generation(**generation),
        )

    async def run(
        self, arm: Arm, script: Script, *case_ids: str, repeats: int = 1, **options: Any
    ) -> HandoffResults:
        """Runs the arm over the named cases (all of them when none is named). Each handoff's
        model is kept in `models`."""

        def model_for(slot: HandoffSlot) -> ScriptedAgentModel:
            model = ScriptedAgentModel(script(slot) if callable(script) else script)
            self.models.append(model)
            return model

        return await run_handoffs(
            HandoffConfig(provider="scripted", arm=arm, repeats=repeats, case_ids=case_ids),
            list(self.cases.values()),
            model_for=options.pop("model_for", model_for),
            clock=FixedClock(NOW),
            git_commit=lambda: "abc123",
            **options,
        )


@pytest.fixture
def kit() -> Kit:
    return Kit({c.id: c for c in load_handoff_cases()})
