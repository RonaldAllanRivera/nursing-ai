"""Money guards over a real local Postgres (a throwaway database from the test container): the
holds and the rows are read back from the app's own tables. No model and no Batches API."""

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import anthropic
import pytest
import pytest_asyncio
from nursing_core.db import create_engine
from nursing_core.domain.errors import AiBudgetReached
from nursing_core.domain.model_output import DraftRequest, ProviderResult
from nursing_core.domain.notes import GenerationInfo
from nursing_core.providers.pricing import cost_usd
from nursing_core.storage import tables
from nursing_core.storage.testdb import create_template, fresh_database
from nursing_core.storage.usage import PgUsageRepository
from nursing_evals.batches import BatchAnswer, FakeBatchClient, run_batch
from nursing_evals.cases import GoldCase, load_cases
from nursing_evals.echo import EchoProvider
from nursing_evals.money import UsageLedger, plan_run
from nursing_evals.results import DraftSlot, RunConfig
from nursing_evals.runner import run
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine

# The month the usage table is read for: the ledger and the reads share one fixed clock.
NOW = datetime(2026, 11, 24, 9, 0, tzinfo=UTC)
MODEL = "claude-opus-5-5"
DRAFT_JSON = (
    '{"entries":[{"focus":{"text":"Pain","source_quotes":[],"own_wording":true},'
    '"data":[],"action":[],"response":[]}]}'
)


@pytest.fixture(scope="session")
def template_database(postgres_url: str) -> str:
    return asyncio.run(create_template(postgres_url))


@pytest_asyncio.fixture
async def engine(postgres_url: str, template_database: str) -> AsyncIterator[AsyncEngine]:
    async with fresh_database(postgres_url, template_database) as url:
        engine = create_engine(url)
        try:
            yield engine
        finally:
            await engine.dispose()


def _clock() -> datetime:
    return NOW


def _commit() -> str:
    return "abc1234"


async def _no_sleep(seconds: float) -> None:
    return None


async def _open_holds(engine: AsyncEngine) -> int:
    async with engine.begin() as conn:
        count = await conn.scalar(select(func.count()).select_from(tables.ai_spend_hold))
    return int(count or 0)


def _answer(custom_id: str, params: dict[str, Any]) -> BatchAnswer:
    return anthropic.types.Message.model_validate(
        {
            "id": "msg_synthetic",
            "type": "message",
            "role": "assistant",
            "model": MODEL,
            "content": [{"type": "text", "text": DRAFT_JSON}],
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": {"input_tokens": 1000, "output_tokens": 200},
        }
    )


@pytest.fixture(scope="module")
def case() -> GoldCase:
    return next(c for c in load_cases() if c.id == "GC-05")


@pytest.mark.asyncio
async def test_hold_released_when_batch_results_are_recorded(
    engine: AsyncEngine, case: GoldCase, tmp_path: Path
) -> None:
    ledger = UsageLedger(PgUsageRepository(engine), Decimal(5), _clock)
    open_while_polling: list[int] = []
    client = FakeBatchClient(_answer, polls_before_ended=1)
    original = client.status

    async def status(batch_id: str) -> Any:
        open_while_polling.append(await _open_holds(engine))
        return await original(batch_id)

    client.status = status  # type: ignore[method-assign]
    done = await run_batch(
        RunConfig(provider="anthropic", batch=True),
        [case],
        client=client,
        ledger=ledger,
        results_dir=tmp_path / "results",
        recordings_dir=tmp_path / "recordings",
        sleep=_no_sleep,
        clock=_clock,
        git_commit=_commit,
    )
    assert open_while_polling
    assert set(open_while_polling) == {1}  # the chunk's worst case is held while the batch runs
    assert await _open_holds(engine) == 0  # and let go once its results are recorded
    assert done.finished_at == NOW


@pytest.mark.asyncio
async def test_batch_results_recorded_in_ai_usage_at_half_price(
    engine: AsyncEngine, case: GoldCase, tmp_path: Path
) -> None:
    repo = PgUsageRepository(engine)
    ledger = UsageLedger(repo, Decimal(5), _clock)
    done = await run_batch(
        RunConfig(provider="anthropic", batch=True),
        [case],
        client=FakeBatchClient(_answer),
        ledger=ledger,
        results_dir=tmp_path / "results",
        recordings_dir=tmp_path / "recordings",
        sleep=_no_sleep,
        clock=_clock,
        git_commit=_commit,
    )
    notes = len(case.notes)
    full = cost_usd(MODEL, 1000, 200)
    usage = await repo.month_usage(NOW)
    assert (
        usage.calls == usage.billed_calls == notes
    )  # `make spend` counts them as the live model's
    assert usage.cost_usd == full / 2 * notes  # at half price
    assert sum(r.generation.cost_usd for r in done.records if r.generation) == usage.cost_usd
    async with engine.begin() as conn:
        rows = (await conn.execute(select(tables.ai_usage))).all()
    assert {row.provider for row in rows} == {"anthropic"}
    assert {row.model for row in rows} == {MODEL}
    assert all(row.job_id is None for row in rows)


@pytest.mark.asyncio
async def test_a_run_that_cannot_fit_what_the_month_has_left_is_refused_unsent(
    engine: AsyncEngine, case: GoldCase, tmp_path: Path
) -> None:
    repo = PgUsageRepository(engine)
    ledger = UsageLedger(repo, Decimal("0.05"), _clock)
    client = FakeBatchClient(_answer)
    with pytest.raises(AiBudgetReached):
        await run_batch(
            RunConfig(provider="anthropic", batch=True),
            [case],
            client=client,
            ledger=ledger,
            results_dir=tmp_path / "results",
            recordings_dir=tmp_path / "recordings",
            sleep=_no_sleep,
            clock=_clock,
            git_commit=_commit,
        )
    assert client.created == []
    assert await _open_holds(engine) == 0
    assert (await repo.month_usage(NOW)).calls == 0


class _Billing:
    async def draft(self, slot: DraftSlot, request: DraftRequest) -> ProviderResult:
        echoed = await EchoProvider().draft_fdar(request)
        generation = GenerationInfo(
            provider="anthropic",
            model=MODEL,
            prompt_version="fdar-v1",
            input_tokens=1000,
            output_tokens=200,
            cost_usd=Decimal("0.02"),
            latency_ms=5,
        )
        return ProviderResult(output=echoed.output, generation=generation)


@pytest.mark.asyncio
async def test_a_synchronous_live_run_is_held_and_recorded_in_the_same_table(
    engine: AsyncEngine, case: GoldCase
) -> None:
    repo = PgUsageRepository(engine)
    ledger = UsageLedger(repo, Decimal(5), _clock)
    config = RunConfig(provider="anthropic", latency_sample=2)
    plan = await plan_run(config, [case], cap_left=await ledger.cap_left())
    done = await run(
        config,
        [case],
        provider=_Billing(),
        ledger=ledger,
        plan=plan,
        clock=_clock,
        git_commit=_commit,
    )
    usage = await repo.month_usage(NOW)
    assert [r.failure for r in done.records] == [None, None]
    assert (usage.calls, usage.billed_calls, usage.cost_usd) == (2, 2, Decimal("0.04"))
    assert await _open_holds(engine) == 0
