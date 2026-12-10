"""The live judge: Sonnet at medium effort rates one draft with a structured answer.

`judge_request_params` is the exact body one draft sends and `judge_from_message` reads an answer,
so a Message Batches run can send the same bytes and price each answer at the batch rate. The
SDK's own retries are off. Its tests never reach the network.
"""

from collections import Counter
from time import perf_counter
from typing import Any, cast

import anthropic
import httpx2
from nursing_core.domain.errors import InvalidModelOutput, ModelRefused, ProviderUnavailable
from nursing_core.domain.notes import FdarDraft, GenerationInfo
from nursing_core.providers.anthropic import (
    Effort,
    MessageValues,
    read_message,
)
from nursing_core.providers.pricing import cost_usd
from pydantic import BaseModel, SecretStr, ValidationError

from nursing_evals.cases import GoldCase
from nursing_evals.judge.models import JUDGE_PROMPT_VERSION, JudgeResult, TermVerdict
from nursing_evals.judge.port import (
    judge_prompt,
    judge_prompt_sha256,
    judge_user_content,
    terms_in_note,
)
from nursing_evals.results import DraftSlot

JUDGE_MODEL = "claude-sonnet-5-5"
MAX_JUDGE_TOKENS = 4000  # a verdict list is short; this is only a ceiling


class JudgeAnswer(BaseModel):
    """The shape the judge must answer in."""

    terms: list[TermVerdict]
    violated_claims: list[str]


def judge_request_params(
    case: GoldCase,
    note_index: int,
    draft: FdarDraft,
    *,
    model: str = JUDGE_MODEL,
    effort: Effort = "medium",
) -> dict[str, Any]:
    """The body one judgement sends: a batch sends these same params."""
    return {
        "model": model,
        "max_tokens": MAX_JUDGE_TOKENS,
        "system": judge_prompt(),
        "messages": [{"role": "user", "content": judge_user_content(case, note_index, draft)}],
        "output_config": {
            "effort": effort,
            "format": {"type": "json_schema", "schema": anthropic.transform_schema(JudgeAnswer)},
        },
    }


def _generation(
    read: MessageValues, *, model: str, effort: str, batch: bool, latency_ms: int
) -> GenerationInfo:
    created = read.cache_creation
    cached = read.cache_read
    return GenerationInfo(
        provider="anthropic",
        model=read.model,
        prompt_version=JUDGE_PROMPT_VERSION,
        input_tokens=read.input_tokens + created + cached,
        output_tokens=read.output_tokens,
        cost_usd=cost_usd(
            model, read.input_tokens, read.output_tokens, created, cached, batch=batch
        ),
        latency_ms=latency_ms,
        effort=effort,
        batch=batch,
        cache_read_tokens=cached,
        cache_creation_tokens=created,
    )


def _check_names_exactly(answer: JudgeAnswer, case: GoldCase, note_index: int) -> bool:
    """The answer names each asked term once and only the claims it was given."""
    asked = [t.term for t in terms_in_note(case, note_index)]
    named = Counter(t.term for t in answer.terms)
    return named == Counter(asked) and set(answer.violated_claims) <= set(case.judge_only)


def judge_bill(
    message: anthropic.types.Message, *, model: str, effort: str, batch: bool
) -> GenerationInfo | None:
    """What one judge answer cost, from the answer alone (no case needed), or None when the answer
    cannot be read. For a resume whose case changed while the batch was out."""
    read = read_message(message)
    if read is None:
        return None
    return _generation(read, model=model, effort=effort, batch=batch, latency_ms=0)


def judge_from_message(
    message: anthropic.types.Message,
    case: GoldCase,
    note_index: int,
    *,
    model: str,
    effort: str,
    batch: bool,
    latency_ms: int = 0,
) -> JudgeResult:
    """The verdicts and what they cost, from one answer to `judge_request_params`. A refusal, a
    cut-off answer or one that isn't the answer asked for raises, carrying the bill."""
    read = read_message(message)
    if read is None:
        # Raised outside any except, so the unreadable answer isn't kept as the context.
        raise ProviderUnavailable("the AI service call failed") from None
    generation = _generation(read, model=model, effort=effort, batch=batch, latency_ms=latency_ms)
    if read.stop_reason == "refusal":
        raise ModelRefused("the judge declined this request", generation=generation)
    if read.stop_reason == "max_tokens":
        raise InvalidModelOutput("the judge's answer was cut off", generation=generation)
    try:
        answer = JudgeAnswer.model_validate_json(read.text)
    except ValidationError:
        raise InvalidModelOutput(
            "the judge's answer did not match its schema", generation=generation
        ) from None
    if not _check_names_exactly(answer, case, note_index):
        raise InvalidModelOutput(
            "the judge's answer named other terms or claims than it was asked about",
            generation=generation,
        )
    return JudgeResult(
        terms=answer.terms, violated_claims=answer.violated_claims, generation=generation
    )


class AnthropicJudge:
    """A synchronous live judge for tests only: it is not held against the spend cap, and no
    command uses it. The CLI judges through a held batch."""

    def __init__(
        self,
        api_key: SecretStr,
        *,
        model: str = JUDGE_MODEL,
        effort: Effort = "medium",
        http_client: httpx2.AsyncClient | None = None,
    ) -> None:
        cost_usd(model, 0, 0)  # an unknown model fails here, not on the first draft
        self.model = model
        self.effort: str = effort
        self.prompt_version = JUDGE_PROMPT_VERSION
        self.prompt_sha256 = judge_prompt_sha256()
        self._effort: Effort = effort
        extra: dict[str, Any] = {} if http_client is None else {"http_client": http_client}
        self._client = anthropic.AsyncAnthropic(
            api_key=api_key.get_secret_value(), max_retries=0, **extra
        )

    async def judge(self, case: GoldCase, slot: DraftSlot, draft: FdarDraft) -> JudgeResult:
        params = judge_request_params(
            case, slot.note_index, draft, model=self.model, effort=self._effort
        )
        started = perf_counter()
        try:
            response = cast("anthropic.types.Message", await self._client.messages.create(**params))
        except anthropic.APIError:
            # Never the SDK's own message: it can echo the request.
            raise ProviderUnavailable("the AI service call failed") from None
        return judge_from_message(
            response,
            case,
            slot.note_index,
            model=self.model,
            effort=self._effort,
            batch=False,
            latency_ms=round((perf_counter() - started) * 1000),
        )
