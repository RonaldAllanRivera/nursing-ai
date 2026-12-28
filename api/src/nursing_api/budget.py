"""The monthly AI spend cap: a live call first holds its worst case against it."""

import json
from decimal import Decimal
from uuid import UUID

from nursing_core.agent.loop import add_generations
from nursing_core.domain.agent import AgentRequest, AgentTurn
from nursing_core.domain.errors import BilledError
from nursing_core.domain.model_output import DraftRequest, ProviderResult
from nursing_core.domain.notes import GenerationInfo
from nursing_core.ports import AgentModel, Clock, LlmProvider
from nursing_core.prompts import load_prompt
from nursing_core.providers.anthropic import MAX_OUTPUT_TOKENS, output_schema, user_content
from nursing_core.providers.anthropic_agent import agent_request_params
from nursing_core.providers.pricing import cost_usd
from nursing_core.storage.repositories import PgUsageRepository

# The schema is sent with every request, so it counts as input (the same one-token-per-character).
SCHEMA_CHARS = len(json.dumps(output_schema()))


def _glossary_chars(request: DraftRequest) -> int:
    """The size of the glossary block the request carries (the user message's first block, ahead
    of the note); nothing for a request with no glossary."""
    if not request.glossary:
        return 0
    content = user_content(request)
    return len(content[0]["text"]) if isinstance(content, list) else 0


class BudgetGuard:
    """Wraps a provider: a call that could take the month past the cap never starts.

    The estimate is the worst case of one call: one token per character of the system prompt, the
    redacted note, the glossary block the request carries and the output schema (never fewer tokens
    than that), plus the largest answer
    the provider allows.
    The worst case is held against the cap under a lock (see `PgUsageRepository.hold`), so two
    calls at the same moment can't both pass it. Recording the call's usage releases the hold.
    """

    def __init__(
        self,
        inner: LlmProvider,
        usage: PgUsageRepository,
        clock: Clock,
        cap_usd: Decimal,
        model: str,
        job_id: UUID | None = None,
    ) -> None:
        self._inner = inner
        self._usage = usage
        self._clock = clock
        self._cap = cap_usd
        self._model = model
        self._job_id = job_id

    async def draft_fdar(self, request: DraftRequest) -> ProviderResult:
        input_chars = (
            len(load_prompt(request.prompt_version))
            + len(request.redacted_text)
            + _glossary_chars(request)
            + SCHEMA_CHARS
        )
        worst_case = cost_usd(self._model, input_chars, MAX_OUTPUT_TOKENS)
        await self._usage.hold(self._job_id, worst_case, self._cap, self._clock.now())
        return await self._inner.draft_fdar(request)


class AgentUsageRecorder:
    """Core's `AgentModel` around another: one `ai_usage` row (no job id) for every answered turn,
    a billed failure's included. With a `cap` (live only) each turn first holds its worst case
    against the monthly cap, and the hold is released once the turn's usage is recorded.

    `model` is the one the worst case is priced at; it is passed in because `providers`, which
    knows the live model, imports this module. The worst case is one token per character of the
    whole request body, plus the largest answer. The usage is recorded BEFORE the hold is
    released, so the turn's cost is never counted by neither.

    The hold is released only once the turn's outcome is recorded: after an answer, or after a
    failure that carries what it was billed. Any other failure (a timeout, an outage, a missing
    recording, a failure with no usage) leaves the hold in place until it expires, because a call
    that failed on our side may still have been billed, and its worst case must keep counting
    (the note path's guard works the same way). `cost_usd` and `generation` are what
    this recorder has recorded so far: the spend metric, and what a failed run was billed.
    """

    def __init__(
        self,
        inner: AgentModel,
        usage: PgUsageRepository,
        clock: Clock,
        *,
        cap: Decimal | None = None,
        model: str,
    ) -> None:
        self._inner = inner
        self._usage = usage
        self._clock = clock
        self._cap = cap
        self._model = model
        self.cost_usd = Decimal(0)
        self.generation: GenerationInfo | None = None

    def _worst_case(self, request: AgentRequest) -> Decimal:
        params = agent_request_params(request, model=self._model, effort="medium")
        body_chars = len(json.dumps(params, ensure_ascii=False))
        return cost_usd(self._model, body_chars, MAX_OUTPUT_TOKENS)

    async def _record(self, generation: GenerationInfo) -> None:
        await self._usage.record(None, generation, self._clock.now())
        self.cost_usd += generation.cost_usd
        self.generation = (
            generation if self.generation is None else add_generations(self.generation, generation)
        )

    async def turn(self, request: AgentRequest) -> AgentTurn:
        hold_id = None
        if self._cap is not None:
            hold_id = await self._usage.hold(
                None, self._worst_case(request), self._cap, self._clock.now()
            )
        try:
            answer = await self._inner.turn(request)
        except BilledError as error:
            # A billed answer that failed inside the model still counts; the error goes on.
            if error.generation is not None:
                await self._record(error.generation)
                await self._release(hold_id)
            raise
        await self._record(answer.generation)
        await self._release(hold_id)
        return answer

    async def _release(self, hold_id: UUID | None) -> None:
        if hold_id is not None:
            await self._usage.release(hold_id)
