"""The shapes an agent's run is made of: a turn, a run and its limits."""

from decimal import Decimal
from typing import Any

import pytest
from nursing_core.domain.agent import AgentLimits, AgentRequest, AgentRun, AgentTurn
from pydantic import ValidationError

GENERATION = {
    "provider": "fake",
    "model": "fake",
    "prompt_version": "handoff-v1",
    "input_tokens": 1,
    "output_tokens": 1,
    "cost_usd": "0",
    "latency_ms": 0,
}
EMPTY_DRAFT: dict[str, Any] = {
    "situation": [],
    "background": [],
    "assessment": [],
    "recommendation": [],
}
CALL: dict[str, Any] = {"id": "t1", "name": "allergies", "arguments": {}}


def test_a_turn_either_calls_tools_or_holds_the_draft() -> None:
    both = {"blocks": [{"type": "text", "text": "x"}], "generation": GENERATION}
    AgentTurn.model_validate({**both, "tool_calls": [CALL], "output": None})
    AgentTurn.model_validate({**both, "tool_calls": [], "output": EMPTY_DRAFT})
    for calls, output in (([CALL], EMPTY_DRAFT), ([], None)):
        with pytest.raises(ValidationError, match="either calls tools or holds the draft"):
            AgentTurn.model_validate({**both, "tool_calls": calls, "output": output})


@pytest.mark.parametrize("stop", ["step_cap", "token_cap", "cost_cap", "deadline"])
def test_a_run_stopped_by_a_limit_has_no_draft(stop: str) -> None:
    run: dict[str, Any] = {"steps": 1, "tool_calls": [], "docs": [], "generation": GENERATION}
    AgentRun.model_validate({**run, "stop": stop, "output": None})
    AgentRun.model_validate({**run, "stop": "done", "output": EMPTY_DRAFT})
    for wrong_stop, output in ((stop, EMPTY_DRAFT), ("done", None)):
        with pytest.raises(ValidationError, match="only a finished run"):
            AgentRun.model_validate({**run, "stop": wrong_stop, "output": output})


def test_a_run_never_prints_the_original_words() -> None:
    doc = {"id": "n1", "kind": "note", "title": "1800", "text": "Perpetua weak"}
    run = AgentRun.model_validate(
        {
            "stop": "step_cap",
            "output": None,
            "steps": 8,
            "tool_calls": [],
            "docs": [doc],
            "generation": GENERATION,
        }
    )
    assert "Perpetua" not in repr(run)


def test_the_default_limits_fit_a_worker_and_the_budget() -> None:
    limits = AgentLimits()
    assert limits.deadline_s < 120  # the worker's own time limit
    assert limits.max_cost_usd == Decimal("0.05")
    assert limits.max_steps == 8
    for wrong in ({"max_steps": 0}, {"max_cost_usd": "0"}, {"deadline_s": 0}):
        with pytest.raises(ValidationError):
            AgentLimits.model_validate(wrong)


def test_a_request_needs_a_message_and_knows_its_tools() -> None:
    message = {"role": "user", "blocks": [{"type": "text", "text": "x"}]}
    request = {"prompt_version": "handoff-v1", "messages": [message]}
    assert AgentRequest.model_validate(request).tools == ()
    refused: list[dict[str, Any]] = [{"messages": []}, {"tools": ["delete_note"]}]
    for wrong in refused:
        with pytest.raises(ValidationError):
            AgentRequest.model_validate({**request, **wrong})
