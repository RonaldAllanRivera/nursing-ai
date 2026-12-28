"""The budget guard's worst-case estimate: note, prompt and output schema, plus max output."""

import json
from datetime import UTC, datetime
from decimal import Decimal
from typing import cast
from uuid import UUID, uuid4

import pytest
from nursing_api import budget
from nursing_api.budget import AgentUsageRecorder, BudgetGuard
from nursing_core.agent.fakes import ScriptedAgentModel
from nursing_core.agent.tools import ToolName
from nursing_core.clock import FixedClock
from nursing_core.demo import load_demo_cases
from nursing_core.domain.agent import AgentMessage, AgentRequest, AgentTurn, ToolCall
from nursing_core.domain.errors import AiBudgetReached, InvalidModelOutput, ProviderUnavailable
from nursing_core.domain.facility import Locale, NoteFormat
from nursing_core.domain.glossary import GlossaryContext
from nursing_core.domain.model_output import DraftRequest
from nursing_core.domain.notes import GenerationInfo
from nursing_core.prompts import FDAR_PROMPT_VERSION, load_prompt
from nursing_core.providers import anthropic as provider
from nursing_core.providers.anthropic import user_content
from nursing_core.providers.anthropic_agent import agent_request_params
from nursing_core.providers.fake import FakeProvider
from nursing_core.providers.pricing import cost_usd
from nursing_core.storage.repositories import PgUsageRepository

MODEL = "claude-opus-5-5"
NOW = datetime(2026, 11, 16, 12, 0, tzinfo=UTC)


class _Holds:
    """Stands in for the usage repository: refuses a hold that takes the total past the cap."""

    def __init__(self) -> None:
        self.held: list[tuple[UUID | None, Decimal, Decimal, datetime]] = []

    async def hold(
        self, job_id: UUID | None, amount_usd: Decimal, cap_usd: Decimal, now: datetime
    ) -> None:
        if amount_usd > cap_usd:
            raise AiBudgetReached("the monthly AI cap would be passed")
        self.held.append((job_id, amount_usd, cap_usd, now))


def _request() -> DraftRequest:
    return DraftRequest(
        redacted_text="Zorblat note text",
        note_format=next(iter(NoteFormat)),
        locale=Locale.EN_US,
        prompt_version=FDAR_PROMPT_VERSION,
    )


def _guard(cap: Decimal, holds: _Holds | None = None, job_id: UUID | None = None) -> BudgetGuard:
    usage = cast(PgUsageRepository, holds or _Holds())
    return BudgetGuard(
        FakeProvider(load_demo_cases()[0].model_output),
        usage,
        FixedClock(NOW),
        cap,
        MODEL,
        job_id=job_id,
    )


def _estimate(schema_chars: int) -> Decimal:
    request = _request()
    chars = len(load_prompt(request.prompt_version)) + len(request.redacted_text) + schema_chars
    return cost_usd(MODEL, chars, provider.MAX_OUTPUT_TOKENS)


async def _passes(cap: Decimal) -> bool:
    try:
        await _guard(cap).draft_fdar(_request())
    except AiBudgetReached:
        return False
    return True


@pytest.mark.asyncio
async def test_the_estimate_counts_the_schema_the_provider_sends() -> None:
    chars = len(json.dumps(provider.output_schema()))
    assert chars > 0
    exact = _estimate(chars)
    assert await _passes(exact)
    assert not await _passes(exact - Decimal("0.000001"))


@pytest.mark.asyncio
async def test_the_estimate_grows_with_the_schema(monkeypatch: pytest.MonkeyPatch) -> None:
    exact = _estimate(budget.SCHEMA_CHARS)
    monkeypatch.setattr(budget, "SCHEMA_CHARS", budget.SCHEMA_CHARS + 1_000_000)
    assert not await _passes(exact)


def test_the_output_ceiling_is_the_providers_own() -> None:
    assert vars(budget)["MAX_OUTPUT_TOKENS"] == provider.MAX_OUTPUT_TOKENS
    assert provider.MAX_OUTPUT_TOKENS == 16000


@pytest.mark.asyncio
async def test_the_guard_holds_the_worst_case_for_its_job() -> None:
    holds, job_id = _Holds(), uuid4()
    cap = Decimal(5)

    await _guard(cap, holds, job_id).draft_fdar(_request())

    assert holds.held == [(job_id, _estimate(budget.SCHEMA_CHARS), cap, NOW)]


@pytest.mark.asyncio
async def test_budget_counts_the_glossary_block() -> None:
    entries = [
        GlossaryContext(
            term="MS", meanings=("morphine sulfate", "magnesium sulfate"), ambiguous=True
        ),
        GlossaryContext(term="c/o", meanings=("complains of",), ambiguous=False),
    ]
    with_glossary = _request().model_copy(update={"prompt_version": "fdar-v2", "glossary": entries})
    without = with_glossary.model_copy(update={"glossary": []})
    block = cast(list[dict[str, str]], user_content(with_glossary))[0]["text"]
    base = len(load_prompt("fdar-v2")) + len(with_glossary.redacted_text) + budget.SCHEMA_CHARS

    async def held(request: DraftRequest) -> Decimal:
        holds = _Holds()
        guard = BudgetGuard(
            FakeProvider(load_demo_cases()[0].model_output),
            cast(PgUsageRepository, holds),
            FixedClock(NOW),
            Decimal(5),
            MODEL,
        )
        await guard.draft_fdar(request)
        return holds.held[0][1]

    plain, glossed = await held(without), await held(with_glossary)
    assert plain == cost_usd(MODEL, base, provider.MAX_OUTPUT_TOKENS)
    assert glossed == cost_usd(MODEL, base + len(block), provider.MAX_OUTPUT_TOKENS)
    assert glossed > plain


class _Ledger:
    """Stands in for the usage repository and writes down what happened, in order."""

    def __init__(self, cap: Decimal | None = None) -> None:
        self.events: list[str] = []
        self.recorded: list[tuple[UUID | None, GenerationInfo]] = []
        self.held: list[tuple[UUID | None, Decimal, Decimal]] = []
        self._cap = cap

    async def hold(
        self, job_id: UUID | None, amount_usd: Decimal, cap_usd: Decimal, now: datetime
    ) -> UUID:
        del now
        if self._cap is not None and amount_usd > self._cap:
            raise AiBudgetReached("the monthly AI cap would be passed")
        self.events.append("hold")
        self.held.append((job_id, amount_usd, cap_usd))
        return HOLD_ID

    async def record(self, job_id: UUID | None, generation: GenerationInfo, at: datetime) -> None:
        del at
        self.events.append("record")
        self.recorded.append((job_id, generation))

    async def release(self, hold_id: UUID) -> None:
        assert hold_id == HOLD_ID
        self.events.append("release")


HOLD_ID = uuid4()


def _generation(cost: str = "0.01", model: str = MODEL) -> GenerationInfo:
    return GenerationInfo(
        provider="anthropic",
        model=model,
        prompt_version="handoff-v1",
        input_tokens=100,
        output_tokens=50,
        cost_usd=Decimal(cost),
        latency_ms=10,
    )


def _tool_turn(generation: GenerationInfo) -> AgentTurn:
    call = ToolCall(id="t1", name="shift_notes", arguments={})
    return AgentTurn(
        blocks=[{"type": "tool_use", "id": "t1", "name": "shift_notes", "input": {}}],
        tool_calls=[call],
        output=None,
        generation=generation,
    )


def _agent_request() -> AgentRequest:
    return AgentRequest(
        prompt_version="handoff-v1",
        messages=(AgentMessage(role="user", blocks=[{"type": "text", "text": "Zorblat chart"}]),),
        tools=(ToolName.SHIFT_NOTES,),
    )


def _recorder(
    script: list[AgentTurn | Exception], ledger: _Ledger, cap: Decimal | None = None
) -> tuple[AgentUsageRecorder, ScriptedAgentModel]:
    model = ScriptedAgentModel(script)
    recorder = AgentUsageRecorder(
        model, cast(PgUsageRepository, ledger), FixedClock(NOW), cap=cap, model=MODEL
    )
    return recorder, model


@pytest.mark.asyncio
async def test_a_turn_is_recorded_with_no_job_id_and_summed_into_the_generation() -> None:
    ledger = _Ledger()
    recorder, _ = _recorder(
        [_tool_turn(_generation("0.01")), _tool_turn(_generation("0.02"))], ledger
    )

    await recorder.turn(_agent_request())
    await recorder.turn(_agent_request())

    assert [job_id for job_id, _ in ledger.recorded] == [None, None]
    assert recorder.cost_usd == Decimal("0.03")
    assert recorder.generation is not None
    assert (recorder.generation.cost_usd, recorder.generation.input_tokens) == (
        Decimal("0.03"),
        200,
    )
    assert ledger.held == []  # no cap, nothing held


@pytest.mark.asyncio
async def test_without_a_turn_nothing_is_recorded() -> None:
    recorder, _ = _recorder([], _Ledger())
    assert (recorder.cost_usd, recorder.generation) == (Decimal(0), None)


@pytest.mark.asyncio
async def test_a_billed_failure_is_recorded_then_raised() -> None:
    ledger = _Ledger()
    failure = InvalidModelOutput("bad", generation=_generation("0.04"))
    recorder, _ = _recorder([failure], ledger)

    with pytest.raises(InvalidModelOutput):
        await recorder.turn(_agent_request())

    assert recorder.cost_usd == Decimal("0.04")
    assert [generation.cost_usd for _, generation in ledger.recorded] == [Decimal("0.04")]


@pytest.mark.asyncio
async def test_a_failure_with_no_usage_records_nothing() -> None:
    ledger = _Ledger()
    recorder, _ = _recorder([ProviderUnavailable("down")], ledger)

    with pytest.raises(ProviderUnavailable):
        await recorder.turn(_agent_request())

    assert (ledger.recorded, recorder.generation) == ([], None)


def _worst_case(request: AgentRequest) -> Decimal:
    body = json.dumps(
        agent_request_params(request, model=MODEL, effort="medium"), ensure_ascii=False
    )
    return cost_usd(MODEL, len(body), provider.MAX_OUTPUT_TOKENS)


@pytest.mark.asyncio
async def test_a_capped_turn_holds_its_worst_case_and_releases_after_recording() -> None:
    ledger, cap = _Ledger(), Decimal(5)
    recorder, _ = _recorder([_tool_turn(_generation())], ledger, cap)

    await recorder.turn(_agent_request())

    assert ledger.held == [(None, _worst_case(_agent_request()), cap)]
    # The record comes before the release, so the turn's cost is never counted by neither.
    assert ledger.events == ["hold", "record", "release"]


@pytest.mark.asyncio
async def test_a_turn_that_fails_unbilled_keeps_its_hold() -> None:
    # A timed-out call may still be billed: its hold keeps counting until it expires.
    ledger = _Ledger()
    recorder, _ = _recorder([ProviderUnavailable("down")], ledger, Decimal(5))

    with pytest.raises(ProviderUnavailable):
        await recorder.turn(_agent_request())

    assert ledger.events == ["hold"]
    assert ledger.recorded == []


@pytest.mark.asyncio
async def test_a_billed_failure_under_a_cap_is_recorded_then_released_then_raised() -> None:
    ledger = _Ledger()
    failure = InvalidModelOutput("bad", generation=_generation("0.04"))
    recorder, _ = _recorder([failure], ledger, Decimal(5))

    with pytest.raises(InvalidModelOutput):
        await recorder.turn(_agent_request())

    assert ledger.events == ["hold", "record", "release"]
    assert [generation.cost_usd for _, generation in ledger.recorded] == [Decimal("0.04")]


@pytest.mark.asyncio
async def test_a_billed_failure_with_no_generation_keeps_its_hold() -> None:
    ledger = _Ledger()
    recorder, _ = _recorder([InvalidModelOutput("bad")], ledger, Decimal(5))

    with pytest.raises(InvalidModelOutput):
        await recorder.turn(_agent_request())

    assert ledger.events == ["hold"]


@pytest.mark.asyncio
async def test_a_cap_too_small_refuses_the_turn_before_the_model_is_asked() -> None:
    ledger = _Ledger(cap=Decimal("0.0001"))
    recorder, model = _recorder([_tool_turn(_generation())], ledger, Decimal("0.0001"))

    with pytest.raises(AiBudgetReached):
        await recorder.turn(_agent_request())

    assert (model.requests, ledger.events) == ([], [])
