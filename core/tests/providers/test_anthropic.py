"""The live provider, driven only through a mock transport: no network and no real key."""

import asyncio
import json
import time
from collections.abc import Callable
from decimal import Decimal
from typing import Any, NoReturn

import anthropic
import httpx2
import pytest
from anthropic.resources.messages import AsyncMessages
from nursing_core.domain.errors import (
    AiBudgetReached,
    InvalidModelOutput,
    ModelRefused,
    ProviderUnavailable,
)
from nursing_core.domain.facility import Locale, NoteFormat
from nursing_core.domain.model_output import DraftRequest
from nursing_core.ports import LlmProvider
from nursing_core.prompts import load_prompt
from nursing_core.providers.anthropic import (
    AnthropicProvider,
    Effort,
    MessageValues,
    read_message,
    request_params,
    result_from_message,
    send_with_retries,
)
from nursing_core.providers.pricing import cost_usd
from pydantic import SecretStr

KEY = "sk-ant-synthetic-test-key-0000"
MODEL = "claude-opus-5-5"

GOOD_JSON = json.dumps(
    {
        "entries": [
            {
                "focus": {"text": "Pain", "source_quotes": [], "own_wording": True},
                "data": [
                    {"text": "Pain 6/10", "source_quotes": ["pain 6/10"], "own_wording": False}
                ],
                "action": [],
                "response": [],
            }
        ]
    }
)

Responder = Callable[[httpx2.Request], httpx2.Response]


def _message(
    text: str | None = GOOD_JSON,
    stop_reason: str = "end_turn",
    usage: dict[str, Any] | None = None,
    model: str = MODEL,
) -> httpx2.Response:
    return httpx2.Response(
        200,
        json={
            "id": "msg_synthetic",
            "type": "message",
            "role": "assistant",
            "model": model,
            "content": [] if text is None else [{"type": "text", "text": text}],
            "stop_reason": stop_reason,
            "stop_sequence": None,
            "usage": usage
            or {
                "input_tokens": 10,
                "output_tokens": 5,
                "cache_creation_input_tokens": 0,
                "cache_read_input_tokens": 0,
            },
        },
    )


def _error(
    status: int,
    kind: str,
    message: str,
    details: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> httpx2.Response:
    error: dict[str, Any] = {"type": kind, "message": message}
    if details is not None:
        error["details"] = details
    return httpx2.Response(status, json={"type": "error", "error": error}, headers=headers)


class _Server:
    """Answers each request with the next queued response (or the last one, repeated)."""

    def __init__(self, *responses: httpx2.Response | Exception) -> None:
        self.responses = list(responses)
        self.bodies: list[dict[str, Any]] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.bodies.append(json.loads(request.content))
        item = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        if isinstance(item, Exception):
            raise item
        return item


def _provider(server: _Server, delays: list[float] | None = None) -> AnthropicProvider:
    async def sleep(seconds: float) -> None:
        if delays is not None:
            delays.append(seconds)

    client = httpx2.AsyncClient(transport=httpx2.MockTransport(server))
    return AnthropicProvider(SecretStr(KEY), http_client=client, sleep=sleep)


async def _send(server: _Server, delays: list[float]) -> anthropic.types.Message:
    """One request through the shared loop, as the handoff agent's provider sends its turns."""

    async def sleep(seconds: float) -> None:
        delays.append(seconds)

    client = anthropic.AsyncAnthropic(
        api_key=KEY,
        max_retries=0,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(server)),
    )
    params = {"model": MODEL, "max_tokens": 16, "messages": [{"role": "user", "content": "hi"}]}
    return await send_with_retries(
        client, params, started=0.0, deadline_s=90, call_limit_s=60, clock=lambda: 0.0, sleep=sleep
    )


@pytest.mark.asyncio
async def test_any_request_can_use_the_retry_loop_and_its_rules() -> None:
    # A busy server is asked again; the answer comes back as the SDK's message.
    server = _Server(_error(529, "overloaded_error", "Busy"), _message())
    delays: list[float] = []
    message = await _send(server, delays)
    assert message.id == "msg_synthetic"
    assert len(server.bodies) == 2
    assert len(delays) == 1


@pytest.mark.asyncio
async def test_the_shared_loop_never_asks_again_after_a_timeout() -> None:
    # The answer may already be billed: the rule holds for every caller, not only the notes.
    server = _Server(httpx2.ReadTimeout("slow"), _message())
    with pytest.raises(ProviderUnavailable):
        await _send(server, [])
    assert len(server.bodies) == 1


@pytest.mark.asyncio
async def test_the_shared_loop_turns_the_spend_limit_into_budget_reached() -> None:
    limit = _error(400, "invalid_request_error", "You have reached your specified API usage limits")
    with pytest.raises(AiBudgetReached):
        await _send(_Server(limit), [])


def _request(text: str = "[PATIENT_1] has pain 6/10") -> DraftRequest:
    return DraftRequest(
        redacted_text=text,
        note_format=NoteFormat.FDAR,
        locale=Locale.EN_US,
        prompt_version="fdar-v1",
    )


def test_provider_satisfies_the_port_and_hides_its_key() -> None:
    provider: LlmProvider = AnthropicProvider(SecretStr(KEY))
    assert KEY not in repr(provider)
    assert KEY not in str(vars(provider).keys())


def test_unknown_model_fails_at_construction() -> None:
    with pytest.raises(ValueError, match="no price"):
        AnthropicProvider(SecretStr(KEY), model="claude-made-up")


@pytest.mark.asyncio
async def test_a_good_answer_becomes_a_provider_result() -> None:
    server = _Server(_message())
    result = await _provider(server).draft_fdar(_request())
    assert result.output.entries[0].focus.text == "Pain"
    assert result.output.entries[0].data[0].source_quotes == ["pain 6/10"]
    assert result.generation.provider == "anthropic"
    assert result.generation.prompt_version == "fdar-v1"
    assert len(server.bodies) == 1


@pytest.mark.asyncio
async def test_usage_and_cost_recorded() -> None:
    clock = _Clock()  # the answer takes a quarter of a second on the provider's clock
    usage = {
        "input_tokens": 1000,
        "output_tokens": 500,
        "cache_creation_input_tokens": 200,
        "cache_read_input_tokens": 300,
    }
    server = _TimedServer(clock, (0.25, _message(usage=usage, model="claude-opus-5-5")))
    generation = (await _timed(server, clock).draft_fdar(_request())).generation
    assert generation.model == "claude-opus-5-5"
    assert generation.input_tokens == 1500
    assert generation.output_tokens == 500
    assert generation.cost_usd == cost_usd(MODEL, 1000, 500, 200, 300)
    assert generation.cost_usd > Decimal(0)
    assert generation.latency_ms == 250


@pytest.mark.asyncio
async def test_missing_cache_counts_are_zero() -> None:
    usage = {"input_tokens": 40, "output_tokens": 7}
    result = await _provider(_Server(_message(usage=usage))).draft_fdar(_request())
    assert result.generation.input_tokens == 40
    assert result.generation.cost_usd == cost_usd(MODEL, 40, 7)


@pytest.mark.asyncio
async def test_request_carries_schema_effort_and_no_sampling_params() -> None:
    server = _Server(_message())
    await _provider(server).draft_fdar(_request("[PATIENT_1] has pain 6/10"))
    body = server.bodies[0]
    assert body["model"] == MODEL
    assert body["max_tokens"] == 16000
    assert body["system"] == load_prompt("fdar-v1")
    assert body["output_config"]["effort"] == "medium"
    schema_format = body["output_config"]["format"]
    assert schema_format["type"] == "json_schema"
    assert "entries" in schema_format["schema"]["properties"]
    for forbidden in ("thinking", "temperature", "top_p", "top_k", "fallbacks", "stream"):
        assert forbidden not in body
    (message,) = body["messages"]
    assert message["role"] == "user"
    assert message["content"] == (
        "Note format: fdar\nLocale: en-US\n\n<rough_note>\n[PATIENT_1] has pain 6/10\n</rough_note>"
    )


@pytest.mark.asyncio
async def test_two_patients_send_the_same_output_schema() -> None:
    server = _Server(_message())
    provider = _provider(server)
    await provider.draft_fdar(_request("[PATIENT_1] has pain 6/10"))
    await provider.draft_fdar(_request("[PATIENT_2] ate well, BP 120/80 mmHg"))
    first, second = (body["output_config"]["format"] for body in server.bodies)
    assert first == second
    assert "PATIENT" not in json.dumps(first)
    assert "pain" not in json.dumps(first)


@pytest.mark.asyncio
async def test_spend_limit_400_is_budget_reached_and_not_retried() -> None:
    server = _Server(
        _error(400, "invalid_request_error", "You have reached your specified API usage limits.")
    )
    with pytest.raises(AiBudgetReached):
        await _provider(server).draft_fdar(_request())
    assert len(server.bodies) == 1


@pytest.mark.asyncio
async def test_enforced_spend_limit_429_is_budget_reached_and_not_retried() -> None:
    server = _Server(
        _error(
            429,
            "rate_limit_error",
            "Spend limit reached",
            details={"error_code": "enforced_spend_limit_reached"},
        )
    )
    with pytest.raises(AiBudgetReached):
        await _provider(server).draft_fdar(_request())
    assert len(server.bodies) == 1


@pytest.mark.asyncio
async def test_other_429_is_retried_then_succeeds() -> None:
    server = _Server(_error(429, "rate_limit_error", "Slow down"), _message())
    delays: list[float] = []
    result = await _provider(server, delays).draft_fdar(_request())
    assert result.generation.provider == "anthropic"
    assert len(server.bodies) == 2
    assert len(delays) == 1
    assert 1.0 <= delays[0] <= 1.5


@pytest.mark.asyncio
async def test_retry_after_header_sets_the_wait_and_is_capped() -> None:
    delays: list[float] = []
    server = _Server(
        _error(429, "rate_limit_error", "Slow down", headers={"retry-after": "7"}),
        _error(429, "rate_limit_error", "Slow down", headers={"retry-after": "120"}),
        _message(),
    )
    await _provider(server, delays).draft_fdar(_request())
    assert delays == [7.0, 30.0]


@pytest.mark.asyncio
async def test_unreadable_retry_after_falls_back_to_the_backoff() -> None:
    delays: list[float] = []
    server = _Server(
        _error(429, "rate_limit_error", "Slow down", headers={"retry-after": "soon"}),
        _message(),
    )
    await _provider(server, delays).draft_fdar(_request())
    assert 1.0 <= delays[0] <= 1.5


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [500, 503, 529])
async def test_server_errors_retried_twice_then_unavailable(status: int) -> None:
    server = _Server(_error(status, "api_error", "Overloaded"))
    delays: list[float] = []
    with pytest.raises(ProviderUnavailable):
        await _provider(server, delays).draft_fdar(_request())
    assert len(server.bodies) == 3
    assert len(delays) == 2
    assert 1.0 <= delays[0] <= 1.5
    assert 2.0 <= delays[1] <= 2.5


@pytest.mark.asyncio
async def test_connection_errors_are_retried() -> None:
    server = _Server(httpx2.ConnectError("down"), _message())
    delays: list[float] = []
    result = await _provider(server, delays).draft_fdar(_request())
    assert result.generation.provider == "anthropic"
    assert len(server.bodies) == 2
    assert len(delays) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stopped_waiting",
    [
        httpx2.ReadTimeout("slow"),
        httpx2.WriteTimeout("slow"),
        httpx2.ConnectTimeout("slow"),
        httpx2.PoolTimeout("slow"),
    ],
)
async def test_a_timed_out_call_is_never_retried(stopped_waiting: Exception) -> None:
    # The server may have finished, and billed, an answer the client stopped waiting for: a
    # second call could pay twice for one draft, and only one would be recorded.
    server = _Server(stopped_waiting, _message())
    delays: list[float] = []
    with pytest.raises(ProviderUnavailable) as raised:
        await _provider(server, delays).draft_fdar(_request())
    assert len(server.bodies) == 1
    assert delays == []
    assert raised.value.__cause__ is None
    assert raised.value.__suppress_context__
    assert KEY not in str(raised.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "broke_after_sending",
    [
        httpx2.ReadError("cut off"),
        httpx2.WriteError("cut off"),
        httpx2.RemoteProtocolError("closed mid-answer"),
        httpx2.NetworkError("reset"),
        TimeoutError(),  # the deadline fired while the answer was being read
    ],
)
async def test_only_a_failure_to_connect_is_retried(broke_after_sending: Exception) -> None:
    # A request that may have reached the server (a body cut off while it was read) may have been
    # billed: asking again could pay twice for a draft that was held and recorded once.
    server = _Server(broke_after_sending, _message())
    delays: list[float] = []
    with pytest.raises(ProviderUnavailable) as raised:
        await _provider(server, delays).draft_fdar(_request())
    assert len(server.bodies) == 1
    assert delays == []
    assert KEY not in str(raised.value)


@pytest.mark.asyncio
async def test_connection_errors_exhaust_into_unavailable() -> None:
    server = _Server(httpx2.ConnectError("down"))
    with pytest.raises(ProviderUnavailable):
        await _provider(server).draft_fdar(_request())
    assert len(server.bodies) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "kind", "message"),
    [
        (401, "authentication_error", "invalid x-api-key"),
        (403, "permission_error", "not allowed"),
        (404, "not_found_error", "model: nope"),
        (400, "invalid_request_error", "messages: bad shape"),
    ],
)
async def test_other_api_errors_are_unavailable_without_retry(
    status: int, kind: str, message: str
) -> None:
    server = _Server(_error(status, kind, message))
    with pytest.raises(ProviderUnavailable) as caught:
        await _provider(server).draft_fdar(_request())
    assert len(server.bodies) == 1
    assert KEY not in str(caught.value)
    assert message not in str(caught.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("text", [None, "I can't help with that."])
async def test_refusal_is_model_refused(text: str | None) -> None:
    server = _Server(_message(text=text, stop_reason="refusal"))
    with pytest.raises(ModelRefused):
        await _provider(server).draft_fdar(_request())
    assert len(server.bodies) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "stop_reason"),
    [
        (GOOD_JSON, "max_tokens"),
        ('{"entries": [{"focus": {"text": "Pa', "max_tokens"),
        ("this is not json", "end_turn"),
        ('{"entries": 3}', "end_turn"),
        (None, "end_turn"),
    ],
)
async def test_max_tokens_or_invalid_json_is_invalid_output(
    text: str | None, stop_reason: str
) -> None:
    server = _Server(_message(text=text, stop_reason=stop_reason))
    with pytest.raises(InvalidModelOutput) as caught:
        await _provider(server).draft_fdar(_request())
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None or caught.value.__suppress_context__
    assert "this is not json" not in str(caught.value)


@pytest.mark.asyncio
async def test_a_thinking_block_before_the_answer_is_ignored() -> None:
    body = json.loads(_message().content)
    body["content"].insert(
        0, {"type": "thinking", "thinking": "Reading the note first.", "signature": "c3lu"}
    )
    server = _Server(httpx2.Response(200, json=body))
    result = await _provider(server).draft_fdar(_request())
    assert result.output.entries[0].data[0].text == "Pain 6/10"
    assert result.output.entries[0].data[0].source_quotes == ["pain 6/10"]


_LEAKY = "the note says [PATIENT_1] has pain"


def _unreadable_answer(request: httpx2.Request) -> anthropic.APIError:
    return anthropic.APIResponseValidationError(
        response=httpx2.Response(200, request=request), body={"text": _LEAKY}, message=_LEAKY
    )


def _plain_api_error(request: httpx2.Request) -> anthropic.APIError:
    return anthropic.APIError(_LEAKY, request, body={"text": _LEAKY})


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [_unreadable_answer, _plain_api_error])
async def test_any_other_sdk_error_is_unavailable_without_retry_or_its_text(
    monkeypatch: pytest.MonkeyPatch, error: Callable[[httpx2.Request], anthropic.APIError]
) -> None:
    calls: list[dict[str, object]] = []

    async def create(self: AsyncMessages, **kwargs: object) -> NoReturn:
        calls.append(kwargs)
        raise error(httpx2.Request("POST", "https://api.anthropic.com/v1/messages"))

    monkeypatch.setattr(AsyncMessages, "create", create)
    raised: BaseException | None = None
    try:
        await _provider(_Server(_message())).draft_fdar(_request())
    except Exception as caught:  # the test is that only ProviderUnavailable comes out
        raised = caught
    assert isinstance(raised, ProviderUnavailable)
    assert len(calls) == 1
    assert _LEAKY not in str(raised)
    assert raised.__cause__ is None
    assert raised.__suppress_context__


def _message_with(**changes: Any) -> str:
    body = json.loads(_message().content)
    for key, value in changes.items():
        if key.startswith("usage_"):
            body["usage"][key.removeprefix("usage_")] = value
        else:
            body[key] = value
    return json.dumps(body)


_UNREADABLE_BODIES = [
    "not json",
    "[]",
    '"text"',
    "null",
    "42",
    "{}",
    '{"content": 5, "stop_reason": "end_turn", "note": "SYNTHETIC-LEAK"}',
    '{"content": [5], "stop_reason": "end_turn", "note": "SYNTHETIC-LEAK"}',
    '{"content": [], "stop_reason": "end_turn", "model": "SYNTHETIC-LEAK"}',
    _message_with(usage_input_tokens=None),
    _message_with(usage_input_tokens="12"),
    _message_with(usage_output_tokens=True),
    _message_with(usage_input_tokens=-5),
    _message_with(usage_cache_read_input_tokens=-1),
    _message_with(model=None),
    _message_with(stop_reason=5),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("body", _UNREADABLE_BODIES)
async def test_an_unreadable_200_answer_is_unavailable_without_retry_or_its_text(
    body: str,
) -> None:
    server = _Server(
        httpx2.Response(200, content=body, headers={"content-type": "application/json"})
    )
    raised: BaseException | None = None
    try:
        await _provider(server).draft_fdar(_request())
    except Exception as caught:  # the test is that only ProviderUnavailable comes out
        raised = caught
    assert type(raised) is ProviderUnavailable
    assert str(raised) == "the AI service call failed"
    assert len(server.bodies) == 1
    for shown in (str(raised), repr(raised)):
        assert body not in shown
        assert "SYNTHETIC-LEAK" not in shown
    assert raised.__cause__ is None
    assert raised.__context__ is None
    assert raised.__suppress_context__


@pytest.mark.asyncio
async def test_a_message_without_usage_is_unavailable() -> None:
    response = _message()
    body = json.loads(response.content)
    del body["usage"]
    server = _Server(httpx2.Response(200, json=body))
    with pytest.raises(ProviderUnavailable, match="the AI service call failed"):
        await _provider(server).draft_fdar(_request())
    assert len(server.bodies) == 1


@pytest.mark.asyncio
async def test_an_invalid_utf8_200_body_is_unavailable_without_retry() -> None:
    server = _Server(
        httpx2.Response(200, content=b"\xff\xfe", headers={"content-type": "application/json"})
    )
    with pytest.raises(ProviderUnavailable, match="the AI service call failed"):
        await _provider(server).draft_fdar(_request())
    assert len(server.bodies) == 1


@pytest.mark.asyncio
async def test_an_unknown_prompt_version_is_not_reported_as_an_outage() -> None:
    server = _Server(_message())
    request = _request().model_copy(update={"prompt_version": "nope"})
    with pytest.raises(ValueError, match="prompt") as caught:
        await _provider(server).draft_fdar(request)
    assert not isinstance(caught.value, ProviderUnavailable)
    assert len(server.bodies) == 0


_BILLED_USAGE = {
    "input_tokens": 1000,
    "output_tokens": 500,
    "cache_creation_input_tokens": 200,
    "cache_read_input_tokens": 300,
}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error_type", "text", "stop_reason"),
    [
        (ModelRefused, "I can't help with that.", "refusal"),
        (InvalidModelOutput, GOOD_JSON, "max_tokens"),
        (InvalidModelOutput, "this is not json", "end_turn"),
        (InvalidModelOutput, '{"entries": 3}', "end_turn"),
    ],
)
async def test_a_billed_failure_carries_what_the_answer_cost(
    error_type: type[ModelRefused | InvalidModelOutput], text: str, stop_reason: str
) -> None:
    server = _Server(_message(text=text, stop_reason=stop_reason, usage=_BILLED_USAGE))
    with pytest.raises(error_type) as caught:
        await _provider(server).draft_fdar(_request())
    generation = caught.value.generation
    assert generation is not None
    assert generation.provider == "anthropic"
    assert generation.model == MODEL
    assert generation.prompt_version == "fdar-v1"
    assert generation.input_tokens == 1500
    assert generation.output_tokens == 500
    assert generation.cost_usd == cost_usd(MODEL, 1000, 500, 200, 300)
    assert text not in str(caught.value)


def test_an_error_without_a_billed_answer_has_no_generation() -> None:
    assert ModelRefused("x").generation is None
    assert InvalidModelOutput("x").generation is None


@pytest.mark.asyncio
async def test_a_failure_without_an_answer_carries_no_generation() -> None:
    server = _Server(_error(500, "api_error", "boom"))
    with pytest.raises(ProviderUnavailable) as caught:
        await _provider(server).draft_fdar(_request())
    assert not hasattr(caught.value, "generation")


def test_the_call_limit_is_the_callers_and_defaults_to_the_sdks() -> None:
    limited = AnthropicProvider(SecretStr(KEY), timeout=80)
    assert limited._client.timeout == 80  # pyright: ignore[reportPrivateUsage]
    default = AnthropicProvider(SecretStr(KEY))
    assert default._client.timeout != 80  # pyright: ignore[reportPrivateUsage]


class _Clock:
    """A clock the mock server and the provider's sleep move forward."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class _TimedServer:
    """Each step is (seconds the call takes, the answer or an exception). It records the read
    timeout every call was given."""

    def __init__(self, clock: _Clock, *steps: tuple[float, httpx2.Response | Exception]) -> None:
        self.clock = clock
        self.steps = list(steps)
        self.timeouts: list[float] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        timeout = request.extensions["timeout"]["read"]
        self.timeouts.append(timeout)
        took, answer = self.steps.pop(0)
        if isinstance(answer, httpx2.TimeoutException):
            self.clock.now += timeout  # the call waited its whole timeout
            raise answer
        self.clock.now += took
        if isinstance(answer, Exception):
            raise answer
        return answer


def _timed(server: _TimedServer, clock: _Clock, **options: Any) -> AnthropicProvider:
    async def sleep(seconds: float) -> None:
        clock.now += seconds

    client = httpx2.AsyncClient(transport=httpx2.MockTransport(server))
    return AnthropicProvider(
        SecretStr(KEY), http_client=client, sleep=sleep, clock=clock, timeout=80, **options
    )


def _busy(seconds: str) -> httpx2.Response:
    return _error(529, "overloaded_error", "busy", headers={"retry-after": seconds})


@pytest.mark.asyncio
async def test_retry_after_an_early_5xx_still_gets_a_full_call() -> None:
    clock = _Clock()
    server = _TimedServer(clock, (10, _busy("1")), (5, _message()))
    result = await _timed(server, clock).draft_fdar(_request())
    assert server.timeouts == [80, 80]  # 89 s were left, and one call never gets more than 80
    assert result.generation.latency_ms == 16_000


@pytest.mark.asyncio
async def test_late_5xx_gets_a_short_retry_then_gives_up_at_the_deadline() -> None:
    clock = _Clock()
    server = _TimedServer(clock, (78, _busy("1")), (0, httpx2.ReadTimeout("slow")))
    with pytest.raises(ProviderUnavailable):
        await _timed(server, clock).draft_fdar(_request())
    assert server.timeouts[0] == 80
    assert server.timeouts[1] == pytest.approx(21)  # 100 - 78 - 1
    assert clock.now == pytest.approx(100)


@pytest.mark.asyncio
async def test_no_retry_when_under_twenty_seconds_remain() -> None:
    clock = _Clock()
    server = _TimedServer(clock, (79.5, _busy("1")), (1, _message()))
    with pytest.raises(ProviderUnavailable):
        await _timed(server, clock).draft_fdar(_request())
    assert len(server.timeouts) == 1


@pytest.mark.asyncio
async def test_long_retry_waits_shrink_the_later_calls() -> None:
    # Two 429s asking for 30 s each: the third call gets only what is left of the 100 s.
    clock = _Clock()
    rate_limited = _error(429, "rate_limit_error", "slow down", headers={"retry-after": "30"})
    server = _TimedServer(clock, (1, rate_limited), (1, rate_limited), (2, _message()))
    await _timed(server, clock).draft_fdar(_request())
    assert server.timeouts == [80, 69, pytest.approx(38)]


@pytest.mark.asyncio
@pytest.mark.parametrize("effort", ["low", "medium", "high"])
async def test_effort_is_sent_and_recorded(effort: Effort) -> None:
    server = _Server(_message())
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(server))
    provider = AnthropicProvider(SecretStr(KEY), http_client=client, effort=effort)
    result = await provider.draft_fdar(_request())
    assert server.bodies[0]["output_config"]["effort"] == effort
    assert result.generation.effort == effort
    assert result.generation.batch is False


def test_effort_defaults_to_medium() -> None:
    params = request_params(_request(), model=MODEL, effort="medium")
    assert params["output_config"]["effort"] == "medium"


@pytest.mark.asyncio
async def test_request_params_equal_what_draft_fdar_sends() -> None:
    # A batch sends these params for each note, so they must be the very body a draft sends.
    server = _Server(_message())
    await _provider(server).draft_fdar(_request())
    params = request_params(_request(), model=MODEL, effort="medium")
    assert server.bodies[0] == json.loads(json.dumps(params))


@pytest.mark.asyncio
async def test_cache_tokens_are_priced_and_recorded() -> None:
    usage = {
        "input_tokens": 1200,
        "output_tokens": 800,
        "cache_creation_input_tokens": 1000,
        "cache_read_input_tokens": 5000,
    }
    result = await _provider(_Server(_message(usage=usage))).draft_fdar(_request())
    generation = result.generation
    assert (generation.cache_creation_tokens, generation.cache_read_tokens) == (1000, 5000)
    assert generation.input_tokens == 7200  # every prompt token, cached or not
    assert generation.cost_usd == cost_usd(MODEL, 1200, 800, 1000, 5000)


def _sdk_message(**fields: Any) -> anthropic.types.Message:
    return anthropic.types.Message.model_validate(json.loads(_message(**fields).content))


def test_read_message_gives_an_answers_fields_as_plain_values() -> None:
    usage = {
        "input_tokens": 1200,
        "output_tokens": 800,
        "cache_creation_input_tokens": 1000,
        "cache_read_input_tokens": None,
    }
    read = read_message(_sdk_message(usage=usage))
    assert read == MessageValues(
        stop_reason="end_turn",
        text=GOOD_JSON,
        model=MODEL,
        input_tokens=1200,
        output_tokens=800,
        cache_creation=1000,
        cache_read=0,  # a missing cache count is 0
    )


def test_read_message_refuses_an_answer_that_is_not_a_message() -> None:
    malformed = _sdk_message().model_copy(update={"usage": None})
    assert read_message(malformed) is None
    assert read_message(_sdk_message(usage={"input_tokens": -1, "output_tokens": 5})) is None


def test_a_batch_result_is_priced_at_half_and_marked() -> None:
    result = result_from_message(
        _request(), _sdk_message(), model=MODEL, effort="medium", latency_ms=0, batch=True
    )
    assert result.generation.batch is True
    assert result.generation.cost_usd == cost_usd(MODEL, 10, 5, batch=True)
    assert result.output.entries[0].focus.text == "Pain"


def test_a_refused_batch_result_raises_with_its_cost() -> None:
    message = _sdk_message(text=None, stop_reason="refusal")
    with pytest.raises(ModelRefused) as raised:
        result_from_message(
            _request(), message, model=MODEL, effort="medium", latency_ms=0, batch=True
        )
    assert raised.value.generation is not None
    assert raised.value.generation.cost_usd == cost_usd(MODEL, 10, 5, batch=True)


@pytest.mark.asyncio
async def test_the_deadline_bounds_the_whole_call_even_when_the_transport_hangs() -> None:
    # httpx's timeout is per phase (connect, write, read), so only a total bound holds the 100 s.
    async def hangs(request: httpx2.Request) -> httpx2.Response:
        await asyncio.sleep(5)
        return _message()

    client = httpx2.AsyncClient(transport=httpx2.MockTransport(hangs))
    provider = AnthropicProvider(SecretStr(KEY), http_client=client, deadline_s=0.2)
    started = time.perf_counter()
    with pytest.raises(ProviderUnavailable, match="in time"):
        await provider.draft_fdar(_request())
    assert time.perf_counter() - started < 2
