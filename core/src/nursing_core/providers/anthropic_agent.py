"""The live agent model: one Messages call per turn, asking Claude for a tool or for the handoff.

It follows `providers/anthropic.py` and shares its parts: the one retry loop (`send_with_retries`)
and the one reader of an answer and its cost (`billed_answer`). What differs is the body, which
carries the chart tools and the handoff schema on every turn, and the answer, which is a list of
tool calls or the draft. An error never holds the model's words, a note's words or the key.
"""

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from functools import cache
from time import perf_counter
from typing import Any, cast

import anthropic
import httpx2
from pydantic import SecretStr, ValidationError

from nursing_core.agent.tools import TOOL_SPECS, ToolName
from nursing_core.domain.agent import AgentRequest, AgentTurn, ToolCall
from nursing_core.domain.errors import InvalidModelOutput
from nursing_core.domain.handoff import ModelHandoffDraft
from nursing_core.domain.notes import GenerationInfo
from nursing_core.prompts import load_prompt
from nursing_core.providers.anthropic import (
    DEADLINE_S,
    MAX_OUTPUT_TOKENS,
    Effort,
    billed_answer,
    new_client,
    send_with_retries,
)
from nursing_core.providers.pricing import cost_usd

_CACHE_MARK = {"type": "ephemeral"}


@cache
def handoff_output_schema() -> dict[str, Any]:
    """The JSON schema sent with every turn, so its size can be counted before a call."""
    return anthropic.transform_schema(ModelHandoffDraft)


def tool_definitions(names: Sequence[ToolName]) -> list[dict[str, Any]]:
    """The tools a turn offers, in the request's order. Strict, so the arguments always match."""
    return [
        {
            "name": TOOL_SPECS[name].name.value,
            "description": TOOL_SPECS[name].description,
            "input_schema": TOOL_SPECS[name].input_schema(),
            "strict": True,
        }
        for name in names
    ]


def _messages(request: AgentRequest) -> list[dict[str, Any]]:
    """The messages as sent. The newest message's last block carries the cache mark, on a copy:
    the request's own dicts go out again on the next turn and must stay as they are."""
    messages: list[dict[str, Any]] = [
        {"role": message.role, "content": list(message.blocks)} for message in request.messages
    ]
    content: list[dict[str, Any]] = messages[-1]["content"]
    if "cache_control" not in content[-1]:
        content[-1] = {**content[-1], "cache_control": dict(_CACHE_MARK)}
    return messages


def agent_request_params(request: AgentRequest, *, model: str, effort: Effort) -> dict[str, Any]:
    """The body one turn sends; the budget guard counts its size. Structured output and strict
    tools work together, so both are on every turn. Tool choice stays automatic because current
    models refuse a forced one, and thinking is left at the model's own adaptive default."""
    params: dict[str, Any] = {
        "model": model,
        "max_tokens": MAX_OUTPUT_TOKENS,
        "system": [
            {
                "type": "text",
                "text": load_prompt(request.prompt_version),
                "cache_control": dict(_CACHE_MARK),
            }
        ],
        "messages": _messages(request),
        "output_config": {
            "effort": effort,
            "format": {"type": "json_schema", "schema": handoff_output_schema()},
        },
    }
    if request.tools:
        params["tools"] = tool_definitions(request.tools)
        params["tool_choice"] = {"type": "auto"}
    return params


def _tool_calls(message: anthropic.types.Message, generation: GenerationInfo) -> list[ToolCall]:
    calls: list[ToolCall] = []
    for block in message.content:
        if block.type != "tool_use":
            continue
        # The SDK doesn't check an answer's shape, so each field is read as an object here.
        call_id = cast("object", getattr(block, "id", None))
        name = cast("object", getattr(block, "name", None))
        arguments = cast("object", getattr(block, "input", None))
        if not isinstance(call_id, str) or not isinstance(name, str):
            raise InvalidModelOutput("a tool call had no usable id or name", generation=generation)
        if not isinstance(arguments, dict):
            raise InvalidModelOutput(
                "a tool call's arguments were not an object", generation=generation
            )
        calls.append(ToolCall(id=call_id, name=name, arguments=cast("dict[str, Any]", arguments)))
    return calls


def turn_from_message(
    request: AgentRequest,
    message: anthropic.types.Message,
    *,
    model: str,
    effort: Effort,
    latency_ms: int,
) -> AgentTurn:
    """The turn and what it cost, from one answer to `agent_request_params(request, ...)`; raises
    what `AnthropicAgentModel.turn` raises for a refusal, a cut-off answer or one that is neither
    tool calls nor a handoff."""
    read, generation = billed_answer(
        message,
        prompt_version=request.prompt_version,
        model=model,
        effort=effort,
        latency_ms=latency_ms,
        batch=False,
    )
    calls = _tool_calls(message, generation)
    blocks = [block.to_dict(mode="json") for block in message.content]
    if calls:
        return AgentTurn(blocks=blocks, tool_calls=calls, output=None, generation=generation)
    try:
        output = ModelHandoffDraft.model_validate_json(read.text)
    except ValidationError:
        raise InvalidModelOutput(
            "the model's answer did not match the handoff schema", generation=generation
        ) from None
    return AgentTurn(blocks=blocks, tool_calls=[], output=output, generation=generation)


class AnthropicAgentModel:
    def __init__(
        self,
        api_key: SecretStr,
        model: str = "claude-haiku-5-5",
        http_client: httpx2.AsyncClient | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        timeout: float | None = None,
        effort: Effort = "medium",
        deadline_s: float = DEADLINE_S,
        clock: Callable[[], float] = perf_counter,
    ) -> None:
        """`timeout` is one call's limit in seconds and `deadline_s` ends the turn, retries
        included, as in `AnthropicProvider`."""
        cost_usd(model, 0, 0)  # an unknown model fails here, not on the first turn
        self.model = model
        self._sleep = sleep
        self._effort: Effort = effort
        self._deadline = deadline_s
        self._clock = clock
        self._call_limit = deadline_s if timeout is None else min(timeout, deadline_s)
        self._client = new_client(api_key, http_client, timeout)

    async def turn(self, request: AgentRequest) -> AgentTurn:
        started = self._clock()
        params = agent_request_params(request, model=self.model, effort=self._effort)
        response = await send_with_retries(
            self._client,
            params,
            started=started,
            deadline_s=self._deadline,
            call_limit_s=self._call_limit,
            clock=self._clock,
            sleep=self._sleep,
        )
        latency_ms = round((self._clock() - started) * 1000)
        return turn_from_message(
            request, response, model=self.model, effort=self._effort, latency_ms=latency_ms
        )
