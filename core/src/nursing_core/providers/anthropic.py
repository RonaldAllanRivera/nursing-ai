"""The live provider: asks Claude for a structured FDAR draft.

The SDK's own retries are off. This provider retries only a call that was never billed (a
connection that failed, a 429 or a 5xx), never a timeout (the server may have finished and billed
an answer the client stopped waiting for) or a spend limit, and never lets the key, the note or
the model's words into an error message. One draft has one deadline (100 s): a retry happens only
while at least 20 s would be left after its wait, and each call gets at most what is left.

`request_params` is the exact body a draft sends and `result_from_message` reads an answer, so a
Message Batches run sends the same bytes and prices each result at the batch rate.
"""

import asyncio
import json
import random
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from functools import cache
from time import perf_counter
from typing import Any, Literal, cast

import anthropic
import httpx2
from pydantic import SecretStr, ValidationError

from nursing_core.domain.errors import (
    AiBudgetReached,
    InvalidModelOutput,
    ModelRefused,
    NoteUnsendable,
    ProviderUnavailable,
)
from nursing_core.domain.frame_tags import holds_frame_tag
from nursing_core.domain.glossary import GlossaryContext
from nursing_core.domain.model_output import DraftRequest, ModelFdarDraft, ProviderResult
from nursing_core.domain.notes import GenerationInfo
from nursing_core.prompts import GLOSSARY_PROMPTS, load_prompt
from nursing_core.providers.pricing import cost_usd

MAX_OUTPUT_TOKENS = 16000  # the ceiling on one answer; the budget guard reads it too
DEADLINE_S = 100.0  # one draft's whole time, retries and waits included
MIN_CALL_S = 20.0  # a retry that would leave less than this for its call isn't made
Effort = Literal["low", "medium", "high"]
_MAX_RETRIES = 2  # three attempts in all
_MAX_BACKOFF_SECONDS = 8
_MAX_RETRY_AFTER_SECONDS = 30
_JITTER_SECONDS = 0.5


def output_schema() -> dict[str, Any]:
    """The JSON schema sent with every request, so its size can be counted before a call."""
    return anthropic.transform_schema(ModelFdarDraft)


@cache
def _schema() -> dict[str, Any]:
    return output_schema()


def _is_spend_limit(error: anthropic.APIStatusError) -> bool:
    if isinstance(error, anthropic.EnforcedSpendLimitReachedError):
        return True
    return isinstance(error, anthropic.BadRequestError) and "api usage limits" in (
        error.message.lower()
    )


def _is_transient(error: anthropic.APIStatusError) -> bool:
    return error.status_code == 429 or error.status_code >= 500


def _retry_after(response: httpx2.Response) -> float | None:
    try:
        seconds = float(response.headers["retry-after"])
    except (KeyError, ValueError):
        return None
    return min(max(seconds, 0.0), _MAX_RETRY_AFTER_SECONDS)


def _backoff(attempt: int) -> float:
    jitter = random.uniform(0, _JITTER_SECONDS)  # noqa: S311 - spreads retries, not a secret
    return min(2**attempt, _MAX_BACKOFF_SECONDS) + jitter


def _user_text(request: DraftRequest) -> str:
    return (
        f"Note format: {request.note_format.value}\n"
        f"Locale: {request.locale.value}\n\n"
        f"<rough_note>\n{request.redacted_text}\n</rough_note>"
    )


# The tags that mark the note and the glossary as data in prompt v2.
_FRAME_TAGS = frozenset({"rough_note", "glossary"})


def glossary_text(entries: list[GlossaryContext]) -> str:
    """One JSON line per entry, sorted, so the same entries are always the same bytes (a stable
    prefix is what lets a cached glossary be read again)."""
    lines = sorted(
        json.dumps(entry.model_dump(mode="json"), sort_keys=True, ensure_ascii=False)
        # Escaped, an entry's own "</glossary>" stays valid JSON but can't close the block.
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        for entry in entries
    )
    return "<glossary>\n" + "\n".join(lines) + "\n</glossary>"


def user_content(request: DraftRequest) -> str | list[dict[str, Any]]:
    """The user message. A prompt without a glossary (v1) gets the note as text, byte for byte as
    the demo's recordings were asked; v2 gets the glossary block (its own cache breakpoint when it
    is the whole glossary) and then the note. Raises ValueError for a glossary on a prompt that
    takes none, and NoteUnsendable for a v2 note holding a tag that frames it."""
    note = _user_text(request)
    if request.prompt_version not in GLOSSARY_PROMPTS:
        if request.glossary or request.glossary_whole:
            raise ValueError("this prompt version takes no glossary")
        return note
    if holds_frame_tag(request.redacted_text, _FRAME_TAGS):
        raise NoteUnsendable("a note for prompt v2 can't contain the tags that frame it")
    blocks: list[dict[str, Any]] = []
    if request.glossary:
        block: dict[str, Any] = {"type": "text", "text": glossary_text(request.glossary)}
        if request.glossary_whole:
            block["cache_control"] = {"type": "ephemeral"}
        blocks.append(block)
    blocks.append({"type": "text", "text": note})
    return blocks


def request_params(request: DraftRequest, *, model: str, effort: Effort) -> dict[str, Any]:
    """The body `draft_fdar` sends for this request: a batch sends these same params."""
    return {
        "model": model,
        "max_tokens": MAX_OUTPUT_TOKENS,
        "system": load_prompt(request.prompt_version),
        "messages": [{"role": "user", "content": user_content(request)}],
        "output_config": {
            "effort": effort,
            "format": {"type": "json_schema", "schema": _schema()},
        },
    }


@dataclass(frozen=True)
class MessageValues:
    """What the provider needs from an answer, as plain values."""

    stop_reason: str | None
    text: str
    model: str
    input_tokens: int
    output_tokens: int
    cache_creation: int
    cache_read: int


def _count(value: object, *, optional: bool = False) -> int | None:
    """A token count, or None if it isn't a whole number of zero or more (a missing optional count
    is 0)."""
    if value is None and optional:
        return 0
    return value if type(value) is int and value >= 0 else None


def _word(value: object) -> str | Literal[False] | None:
    """A string field as is, None if it is null, or False if it isn't a string at all."""
    if value is None or isinstance(value, str):
        return value
    return False


def read_message(response: anthropic.types.Message) -> MessageValues | None:
    """Read the answer's fields once, or None if it isn't a message. The SDK builds the answer
    without checking its shape, so each field is read and type-checked here, and only here."""
    try:
        usage = response.usage
        stop_reason = _word(response.stop_reason)
        model = _word(response.model)
        text = "".join(block.text for block in response.content if block.type == "text")
        counts = (
            _count(usage.input_tokens),
            _count(usage.output_tokens),
            _count(usage.cache_creation_input_tokens, optional=True),
            _count(usage.cache_read_input_tokens, optional=True),
        )
    except (AttributeError, TypeError):
        return None
    input_tokens, output_tokens, cache_creation, cache_read = counts
    if (
        input_tokens is None
        or output_tokens is None
        or cache_creation is None
        or cache_read is None
        or not isinstance(model, str)
        or stop_reason is False
    ):
        return None
    return MessageValues(
        stop_reason=stop_reason,
        text=text,
        model=model,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_creation=cache_creation,
        cache_read=cache_read,
    )


def new_client(
    api_key: SecretStr, http_client: httpx2.AsyncClient | None, timeout: float | None
) -> anthropic.AsyncAnthropic:
    """The SDK's client for `send_with_retries`, which does every retry itself. Without a
    `timeout` the SDK's own stays."""
    limits: dict[str, Any] = {} if timeout is None else {"timeout": timeout}
    if http_client is not None:
        limits["http_client"] = http_client
    return anthropic.AsyncAnthropic(api_key=api_key.get_secret_value(), max_retries=0, **limits)


class AnthropicProvider:
    def __init__(
        self,
        api_key: SecretStr,
        model: str = "claude-opus-5-5",
        http_client: httpx2.AsyncClient | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        timeout: float | None = None,
        effort: Effort = "medium",
        deadline_s: float = DEADLINE_S,
        clock: Callable[[], float] = perf_counter,
    ) -> None:
        """`timeout` is one call's limit in seconds (the SDK's own is 600), so the caller can keep
        it below the worker's budget; a slow call then ends as a retryable provider error. The
        whole draft, retries included, ends by `deadline_s`."""
        cost_usd(model, 0, 0)  # an unknown model fails here, not on the first note
        self.model = model
        self._sleep = sleep
        self._effort: Effort = effort
        self._deadline = deadline_s
        self._clock = clock
        self._call_limit = deadline_s if timeout is None else min(timeout, deadline_s)
        self._client = new_client(api_key, http_client, timeout)

    async def draft_fdar(self, request: DraftRequest) -> ProviderResult:
        started = self._clock()
        params = request_params(request, model=self.model, effort=self._effort)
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
        return result_from_message(
            request,
            response,
            model=self.model,
            effort=self._effort,
            latency_ms=latency_ms,
            batch=False,
        )


async def send_with_retries(
    client: anthropic.AsyncAnthropic,
    params: Mapping[str, Any],
    *,
    started: float,
    deadline_s: float,
    call_limit_s: float,
    clock: Callable[[], float],
    sleep: Callable[[float], Awaitable[None]],
) -> anthropic.types.Message:
    """One Messages call, asked again only when nothing can have been billed: a 429 or 5xx, or a
    failure to connect. Every call and wait ends by `started + deadline_s` (by `clock`), and one
    call by `call_limit_s`. Raises AiBudgetReached at the account's spend limit and
    ProviderUnavailable for anything else, never with the service's own words."""
    attempt = 0
    while True:
        wait: float | None = None
        unreadable = False
        left = deadline_s - (clock() - started)
        try:
            # The params are a plain dict (a batch sends the same one), so the SDK's overloads
            # can't see that this is the non-streaming call.
            # httpx's timeout is per phase (connect, write, read); this bounds the whole call.
            async with asyncio.timeout(left):
                return cast(
                    "anthropic.types.Message",
                    await client.with_options(timeout=min(call_limit_s, left)).messages.create(
                        **params
                    ),
                )
        except anthropic.APIStatusError as error:
            if _is_spend_limit(error):
                raise AiBudgetReached("the AI usage limit is reached") from None
            if not _is_transient(error):
                raise ProviderUnavailable("the AI service rejected the request") from None
            wait = _retry_after(error.response)
        except (anthropic.APITimeoutError, TimeoutError):
            # The server may have finished, and billed, an answer the client stopped waiting
            # for: asking again could pay twice for a draft whose usage is recorded once.
            raise ProviderUnavailable("the AI service did not answer in time") from None
        except anthropic.APIConnectionError as error:
            # Only a failure to connect is retried: the request never reached the server, so
            # nothing was billed. Any other break (a body cut off while it was being read, a
            # reset after the request went out) may have been billed, and a retry could pay
            # twice for a draft that was held and recorded once. The SDK keeps the transport's
            # own error as the cause.
            if not isinstance(error.__cause__, httpx2.ConnectError):
                raise ProviderUnavailable("the AI service call failed") from None
        except (json.JSONDecodeError, UnicodeDecodeError):
            unreadable = True  # a 200 body that isn't JSON text; never retried
        except anthropic.APIError:
            # Anything else from the SDK, such as an answer it couldn't read; never retried.
            raise ProviderUnavailable("the AI service call failed") from None
        if unreadable:
            raise ProviderUnavailable("the AI service call failed") from None
        if attempt >= _MAX_RETRIES:
            raise ProviderUnavailable("the AI service is unavailable")
        delay = _backoff(attempt) if wait is None else wait
        if deadline_s - (clock() - started) - delay < MIN_CALL_S:
            raise ProviderUnavailable("the AI service is unavailable")
        await sleep(delay)
        attempt += 1


def billed_answer(
    message: anthropic.types.Message,
    *,
    prompt_version: str,
    model: str,
    effort: Effort,
    latency_ms: int,
    batch: bool,
) -> tuple[MessageValues, GenerationInfo]:
    """An answer's fields and what it cost, for a note draft and a handoff's turn alike. Raises
    ProviderUnavailable for one that can't be read, and ModelRefused or InvalidModelOutput, with
    the cost, for a refusal or a cut-off answer."""
    read = read_message(message)
    if read is None:
        # Raised outside any except, so the unreadable answer isn't kept as the context.
        raise ProviderUnavailable("the AI service call failed") from None
    generation = GenerationInfo(
        provider="anthropic",
        model=read.model,
        prompt_version=prompt_version,
        input_tokens=read.input_tokens + read.cache_creation + read.cache_read,
        output_tokens=read.output_tokens,
        cost_usd=cost_usd(
            model,
            read.input_tokens,
            read.output_tokens,
            read.cache_creation,
            read.cache_read,
            batch=batch,
        ),
        latency_ms=latency_ms,
        effort=effort,
        batch=batch,
        cache_read_tokens=read.cache_read,
        cache_creation_tokens=read.cache_creation,
    )
    # From here the answer was billed, so each failure carries its cost.
    if read.stop_reason == "refusal":
        raise ModelRefused("the model declined this request", generation=generation)
    if read.stop_reason == "max_tokens":
        raise InvalidModelOutput("the model's answer was cut off", generation=generation)
    return read, generation


def result_from_message(
    request: DraftRequest,
    message: anthropic.types.Message,
    *,
    model: str,
    effort: Effort,
    latency_ms: int,
    batch: bool,
) -> ProviderResult:
    """The draft and what it cost, from one answer to `request_params(request, model=model, ...)`;
    raises what `draft_fdar` raises for a refusal, a cut-off answer or one that isn't a draft."""
    read, generation = billed_answer(
        message,
        prompt_version=request.prompt_version,
        model=model,
        effort=effort,
        latency_ms=latency_ms,
        batch=batch,
    )
    try:
        output = ModelFdarDraft.model_validate_json(read.text)
    except ValidationError:
        raise InvalidModelOutput(
            "the model's answer did not match the draft schema", generation=generation
        ) from None
    return ProviderResult(output=output, generation=generation)
