"""The handoff agent's live model, driven only through a mock transport: no network, no real key."""

import copy
import json
from decimal import Decimal
from typing import Any

import anthropic
import httpx2
import pytest
from nursing_core.agent.tools import AGENT_TOOLS, TOOL_SPECS, ToolName
from nursing_core.domain.agent import AgentMessage, AgentRequest
from nursing_core.domain.errors import InvalidModelOutput, ModelRefused, ProviderUnavailable
from nursing_core.domain.facility import Locale, NoteFormat
from nursing_core.domain.model_output import DraftRequest
from nursing_core.ports import AgentModel
from nursing_core.prompts import HANDOFF_PROMPT_VERSION, load_prompt
from nursing_core.providers.anthropic import MAX_OUTPUT_TOKENS, result_from_message
from nursing_core.providers.anthropic_agent import (
    AnthropicAgentModel,
    agent_request_params,
    handoff_output_schema,
    tool_definitions,
    turn_from_message,
)
from pydantic import SecretStr

KEY = "test-key"
MODEL = "claude-haiku-5-5"

DRAFT = {
    "situation": [
        {
            "text": "Pain 6/10 at 08:00",
            "sources": [{"source_id": "n1", "quote": "pain 6/10"}],
            "own_wording": False,
        }
    ],
    "background": [],
    "assessment": [],
    "recommendation": [],
}
USAGE = {
    "input_tokens": 100,
    "output_tokens": 20,
    "cache_creation_input_tokens": 30,
    "cache_read_input_tokens": 400,
}
THINKING = {"type": "thinking", "thinking": "plan", "signature": "sig-abc=="}
TOOL_USE: dict[str, Any] = {"type": "tool_use", "id": "toolu_1", "name": "shift_notes", "input": {}}


def _answer(content: list[dict[str, Any]], stop_reason: str = "end_turn") -> httpx2.Response:
    return httpx2.Response(
        200,
        json={
            "id": "msg_synthetic",
            "type": "message",
            "role": "assistant",
            "model": MODEL,
            "content": content,
            "stop_reason": stop_reason,
            "stop_sequence": None,
            "usage": USAGE,
        },
    )


def _text(value: object) -> list[dict[str, Any]]:
    return [{"type": "text", "text": value if isinstance(value, str) else json.dumps(value)}]


class _Server:
    def __init__(self, *responses: httpx2.Response) -> None:
        self.responses = list(responses)
        self.bodies: list[dict[str, Any]] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.bodies.append(json.loads(request.content))
        return self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]


def _model(server: _Server) -> AnthropicAgentModel:
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(server))
    return AnthropicAgentModel(SecretStr(KEY), http_client=client)


def _request(tools: tuple[ToolName, ...] = AGENT_TOOLS) -> AgentRequest:
    return AgentRequest(
        prompt_version=HANDOFF_PROMPT_VERSION,
        messages=(AgentMessage(role="user", blocks=[{"type": "text", "text": "Bed 4, Mr. Test"}]),),
        tools=tools,
    )


def test_the_model_satisfies_the_port() -> None:
    model: AgentModel = AnthropicAgentModel(SecretStr(KEY))
    assert model is not None


def test_a_price_unknown_model_fails_at_construction() -> None:
    with pytest.raises(ValueError, match="model"):
        AnthropicAgentModel(SecretStr(KEY), model="claude-nonexistent-9")


def test_the_key_is_not_in_the_repr() -> None:
    assert KEY not in repr(AnthropicAgentModel(SecretStr(KEY)).__dict__)


def test_the_schema_is_the_handoffs_and_the_same_object_each_time() -> None:
    schema = handoff_output_schema()
    assert schema == anthropic.transform_schema(
        __import__("nursing_core.domain.handoff", fromlist=["x"]).ModelHandoffDraft
    )
    assert handoff_output_schema() is schema


def test_tool_definitions_are_strict_and_in_the_requests_order() -> None:
    names = (ToolName.LOOKUP_TERM, ToolName.ALLERGIES)
    definitions = tool_definitions(names)
    assert [d["name"] for d in definitions] == ["lookup_term", "allergies"]
    for definition, name in zip(definitions, names, strict=True):
        spec = TOOL_SPECS[name]
        assert definition == {
            "name": spec.name.value,
            "description": spec.description,
            "input_schema": spec.input_schema(),
            "strict": True,
        }


@pytest.mark.asyncio
async def test_tools_and_schema_are_sent_on_every_turn() -> None:
    server = _Server(_answer([THINKING, TOOL_USE], "tool_use"), _answer(_text(DRAFT)))
    model = _model(server)
    first = _request()
    before = copy.deepcopy(first.model_dump())
    turn_one = await model.turn(first)
    second = AgentRequest(
        prompt_version=HANDOFF_PROMPT_VERSION,
        messages=(
            *first.messages,
            AgentMessage(role="assistant", blocks=turn_one.blocks),
            AgentMessage(
                role="user",
                blocks=[
                    {"type": "tool_result", "tool_use_id": "toolu_1", "content": "no notes"},
                    {"type": "text", "text": "go on"},
                ],
            ),
        ),
        tools=AGENT_TOOLS,
    )
    second_before = copy.deepcopy(second.model_dump())
    await model.turn(second)

    assert len(server.bodies) == 2
    for body in server.bodies:
        assert body["model"] == MODEL
        assert body["max_tokens"] == MAX_OUTPUT_TOKENS
        assert body["tools"] == tool_definitions(AGENT_TOOLS)
        assert all(tool["strict"] is True for tool in body["tools"])
        assert body["tool_choice"] == {"type": "auto"}
        assert body["output_config"] == {
            "effort": "medium",
            "format": {"type": "json_schema", "schema": handoff_output_schema()},
        }
        assert body["system"] == [
            {
                "type": "text",
                "text": load_prompt(HANDOFF_PROMPT_VERSION),
                "cache_control": {"type": "ephemeral"},
            }
        ]
        assert "thinking" not in body
        last = body["messages"][-1]["content"][-1]
        assert last["cache_control"] == {"type": "ephemeral"}
    # Only the newest message's last block carries a mark; earlier ones go out as they are.
    second_body = server.bodies[1]
    assert second_body["messages"][0]["content"] == [{"type": "text", "text": "Bed 4, Mr. Test"}]
    assert second_body["messages"][1]["content"][0] == THINKING
    assert "cache_control" not in second_body["messages"][-1]["content"][0]
    # The request's own dicts are never marked: they go out again on the next turn.
    assert first.model_dump() == before
    assert second.model_dump() == second_before


@pytest.mark.asyncio
async def test_a_block_that_has_a_cache_mark_keeps_it() -> None:
    mark = {"type": "ephemeral", "ttl": "1h"}
    request = AgentRequest(
        prompt_version=HANDOFF_PROMPT_VERSION,
        messages=(
            AgentMessage(
                role="user", blocks=[{"type": "text", "text": "x", "cache_control": mark}]
            ),
        ),
    )
    params = agent_request_params(request, model=MODEL, effort="medium")
    assert params["messages"][0]["content"][0]["cache_control"] == mark


def test_a_request_without_tools_sends_no_tools_or_tool_choice() -> None:
    params = agent_request_params(_request(()), model=MODEL, effort="low")
    assert "tools" not in params
    assert "tool_choice" not in params
    assert params["output_config"]["effort"] == "low"


@pytest.mark.asyncio
async def test_tool_use_answers_give_tool_calls_and_no_output() -> None:
    second = {"type": "tool_use", "id": "toolu_2", "name": "lookup_term", "input": {"term": "SOB"}}
    server = _Server(_answer([THINKING, TOOL_USE, second], "tool_use"))
    turn = await _model(server).turn(_request())
    assert turn.output is None
    assert [(c.id, c.name, c.arguments) for c in turn.tool_calls] == [
        ("toolu_1", "shift_notes", {}),
        ("toolu_2", "lookup_term", {"term": "SOB"}),
    ]
    # The blocks go back unchanged, the thinking block's signature included.
    assert turn.blocks == [THINKING, TOOL_USE, second]
    assert turn.generation.provider == "anthropic"
    assert turn.generation.input_tokens == 530
    assert turn.generation.output_tokens == 20
    assert turn.generation.cache_read_tokens == 400
    assert turn.generation.cache_creation_tokens == 30
    assert turn.generation.cost_usd > Decimal(0)
    assert turn.generation.effort == "medium"
    assert turn.generation.batch is False
    assert turn.generation.prompt_version == HANDOFF_PROMPT_VERSION


@pytest.mark.asyncio
async def test_a_final_answer_is_the_validated_draft() -> None:
    ticks = [10.0]

    def clock() -> float:
        # The first reading starts the turn; every later one is 250 ms on.
        return ticks.pop(0) if ticks else 10.25

    client = httpx2.AsyncClient(transport=httpx2.MockTransport(_Server(_answer(_text(DRAFT)))))
    model = AnthropicAgentModel(SecretStr(KEY), http_client=client, clock=clock)
    turn = await model.turn(_request())
    assert turn.tool_calls == []
    assert turn.output is not None
    assert turn.output.situation[0].text == "Pain 6/10 at 08:00"
    assert turn.generation.latency_ms == 250


@pytest.mark.asyncio
async def test_a_refusal_is_model_refused() -> None:
    server = _Server(_answer(_text(""), "refusal"))
    with pytest.raises(ModelRefused) as caught:
        await _model(server).turn(_request())
    assert caught.value.generation is not None
    assert caught.value.generation.output_tokens == 20


@pytest.mark.asyncio
async def test_an_answer_cut_at_the_token_limit_is_invalid_output() -> None:
    server = _Server(_answer(_text('{"situation": ['), "max_tokens"))
    with pytest.raises(InvalidModelOutput, match="cut off") as caught:
        await _model(server).turn(_request())
    assert caught.value.generation is not None


@pytest.mark.asyncio
async def test_text_that_is_not_a_handoff_is_invalid_output_with_its_generation() -> None:
    private = "the model said something private"
    server = _Server(_answer(_text(private)))
    with pytest.raises(InvalidModelOutput) as caught:
        await _model(server).turn(_request())
    assert caught.value.generation is not None
    assert private not in str(caught.value)
    assert caught.value.__suppress_context__ is True


@pytest.mark.asyncio
async def test_a_tool_input_that_is_not_an_object_is_invalid_output() -> None:
    bad = {"type": "tool_use", "id": "toolu_1", "name": "shift_notes", "input": ["x"]}
    server = _Server(_answer([bad], "tool_use"))
    with pytest.raises(InvalidModelOutput) as caught:
        await _model(server).turn(_request())
    assert caught.value.generation is not None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fields",
    [
        {"id": "toolu_1", "name": 5},
        {"name": "shift_notes"},
        {"id": None, "name": "shift_notes"},
    ],
    ids=["name-not-a-string", "id-missing", "id-null"],
)
async def test_a_malformed_tool_call_is_invalid_output_with_its_generation(
    fields: dict[str, Any],
) -> None:
    bad = {"type": "tool_use", "input": {"term": "private words"}, **fields}
    server = _Server(_answer([bad], "tool_use"))
    with pytest.raises(InvalidModelOutput) as caught:
        await _model(server).turn(_request())
    assert caught.value.generation is not None
    assert caught.value.generation.output_tokens == 20
    assert "private words" not in str(caught.value)


def test_the_refusal_bill_matches_the_note_providers() -> None:
    # Drift guard: this module copies how `result_from_message` prices an answer. If the two
    # ever differ, the integrator's shared version must make them equal again.
    message = anthropic.types.Message.model_validate(
        {
            "id": "msg_synthetic",
            "type": "message",
            "role": "assistant",
            "model": MODEL,
            "content": [],
            "stop_reason": "refusal",
            "stop_sequence": None,
            "usage": USAGE,
        }
    )
    note = DraftRequest(
        redacted_text="pain 6/10",
        note_format=NoteFormat.FDAR,
        locale=Locale.EN_US,
        prompt_version=HANDOFF_PROMPT_VERSION,
    )
    with pytest.raises(ModelRefused) as note_error:
        result_from_message(note, message, model=MODEL, effort="medium", latency_ms=7, batch=False)
    with pytest.raises(ModelRefused) as agent_error:
        turn_from_message(_request(), message, model=MODEL, effort="medium", latency_ms=7)
    assert note_error.value.generation is not None
    assert agent_error.value.generation == note_error.value.generation


def test_an_unreadable_message_is_provider_unavailable() -> None:
    message = anthropic.types.Message.model_construct(content=None, usage=None)
    with pytest.raises(ProviderUnavailable, match="call failed"):
        turn_from_message(_request(), message, model=MODEL, effort="medium", latency_ms=1)
