"""Money guards: every live run is estimated, held against the monthly cap and recorded.

The estimate prices each call from the request's text (about 3.5 characters a token, 30 percent
more on Haiku), its answer at the measured average and, as the worst case, at the output ceiling.
A run is split into chunks whose worst case fits what the cap has left. Before a chunk is sent its
worst case is held; every billed answer, a failed one too, is recorded in the app's usage table;
the hold is released once the chunk's answers are recorded. A run whose billed cost passes one and
a half times the estimate stops before its next chunk.
"""

import json
import math
import os
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_CEILING, Decimal
from functools import cache
from typing import Any, Final, Protocol
from uuid import UUID, uuid4

import anthropic
from nursing_core.domain.errors import AiBudgetReached, BilledError
from nursing_core.domain.model_output import DraftRequest, ProviderResult
from nursing_core.domain.notes import GenerationInfo
from nursing_core.ports import GlossaryRetriever
from nursing_core.providers.anthropic import MAX_OUTPUT_TOKENS, request_params
from nursing_core.providers.pricing import cost_usd
from nursing_core.providers.replay import RECORDINGS_DIR as DEMO_RECORDINGS_DIR
from nursing_core.storage.usage import MonthUsage

from nursing_evals.cases import GoldCase
from nursing_evals.judge.anthropic import JUDGE_MODEL, MAX_JUDGE_TOKENS, JudgeAnswer
from nursing_evals.judge.port import JUDGED_REPEAT, judge_prompt, judged_cases, terms_in_note
from nursing_evals.results import BatchChunk, DraftRecord, DraftSlot, RunConfig, RunResults
from nursing_evals.runner import EvalProvider, collect, need_retriever

HOLD_TTL: Final = timedelta(hours=26)
STOP_FACTOR: Final = Decimal("1.5")
STOPPED: Final = "stopped: spend passed the estimate by half"
HAIKU: Final = "claude-haiku-5-5"
_CHARS_PER_TOKEN: Final = Decimal("3.5")
_HAIKU_FACTOR: Final = Decimal("1.3")
_JUDGE_EXPECTED_OUTPUT: Final = 300  # a verdict list is short
CAP_NAME: Final = "AI_MONTHLY_CAP_USD"
# The exit code of a live run that billed past its estimate or stopped early: going on needs a
# fresh OK of a new estimate.
NEEDS_A_FRESH_OK: Final = 3


class LiveRefused(Exception):
    """A live run is not allowed to start."""


class NotSent(Exception):
    """A synchronous draft that was not sent because the run stopped."""


class LedgerWriteFailed(BilledError):
    """An answer was billed but could not be written to the usage table; it carries its cost."""


@dataclass(frozen=True)
class Priced:
    """One call: its custom id, what it is expected to cost and what it costs at the worst."""

    custom_id: str
    usd_expected: Decimal
    usd_worst: Decimal


@dataclass(frozen=True)
class JudgeLine:
    """What judging the run would add: kept apart, never folded into the drafts' totals."""

    model: str
    calls: int
    usd_expected: Decimal
    usd_worst: Decimal
    items: tuple[Priced, ...] = ()


@dataclass(frozen=True)
class Estimate:
    calls: int
    usd_expected: Decimal
    usd_worst: Decimal
    items: tuple[Priced, ...] = ()
    judge: JudgeLine | None = None
    expected_output_tokens: int = 0


@dataclass(frozen=True)
class Chunk:
    """Calls sent and held together: the hold is `usd_worst`."""

    custom_ids: tuple[str, ...]
    usd_expected: Decimal
    usd_worst: Decimal


@dataclass(frozen=True)
class RunPlan:
    estimate: Estimate
    chunks: tuple[Chunk, ...]


# the estimate -------------------------------------------------------------------------------------


def text_tokens(text: str, model: str) -> int:
    """About 3.5 characters a token; Haiku 5.5's tokenizer counts 30 percent more."""
    tokens = Decimal(len(text)) / _CHARS_PER_TOKEN
    if model == HAIKU:
        tokens *= _HAIKU_FACTOR
    return math.ceil(tokens)


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    return "".join(str(block.get("text", "")) for block in content)


def request_tokens(params: dict[str, Any]) -> int:
    """The input of one request: the system prompt, the user text (a glossary block included) and
    the output schema."""
    schema = json.dumps(params["output_config"]["format"]["schema"], sort_keys=True)
    text = "".join(
        [str(params["system"]), *(_content_text(m["content"]) for m in params["messages"]), schema]
    )
    return text_tokens(text, params["model"])


def _glossary_block(params: dict[str, Any]) -> str | None:
    """The text of the whole-glossary block (the one with a cache breakpoint), if there is one."""
    content = params["messages"][0]["content"]
    if isinstance(content, str):
        return None
    for block in content:
        if "cache_control" in block:
            return str(block["text"])
    return None


def _is_haiku(model: str) -> bool:
    return model.startswith(HAIKU)  # a recording names the snapshot that answered


@cache
def demo_output_tokens() -> Decimal:
    """The mean answer length of the committed demo recordings, in the tokens of a model other
    than Haiku: each recording names the model that wrote it, and Haiku's count is 30 percent
    more for the same answer."""
    counts: list[Decimal] = []
    for path in sorted(DEMO_RECORDINGS_DIR.glob("*.json")):
        generation = json.loads(path.read_text(encoding="utf-8"))["result"]["generation"]
        count = Decimal(int(generation["output_tokens"]))
        counts.append(count / _HAIKU_FACTOR if _is_haiku(str(generation["model"])) else count)
    if not counts:
        raise ValueError("no demo recordings to take an expected answer length from")
    return sum(counts, Decimal(0)) / len(counts)


def default_output_tokens(model: str) -> int:
    mean = demo_output_tokens()
    return round(mean * _HAIKU_FACTOR if _is_haiku(model) else mean)


def price_requests(
    config: RunConfig, requests: dict[str, DraftRequest], *, expected_output_tokens: int
) -> tuple[Priced, ...]:
    """Each request's expected and worst cost. A whole glossary is cached: the expected cost
    writes each distinct block once and reads it after; the worst case writes it every time."""
    written: set[str] = set()
    priced: list[Priced] = []
    for custom_id, request in requests.items():
        params = request_params(request, model=config.model, effort=config.effort)
        total = request_tokens(params)
        block = _glossary_block(params)
        cached = min(text_tokens(block, config.model), total) if block is not None else 0
        fresh = total - cached
        first = block is not None and block not in written
        if block is not None:
            written.add(block)
        expected = cost_usd(
            config.model,
            fresh,
            expected_output_tokens,
            cache_creation_tokens=cached if first else 0,
            cache_read_tokens=0 if first else cached,
            batch=config.batch,
        )
        worst = cost_usd(
            config.model,
            fresh,
            MAX_OUTPUT_TOKENS,
            cache_creation_tokens=cached,
            batch=config.batch,
        )
        priced.append(Priced(custom_id, expected, worst))
    return tuple(priced)


@cache
def _judge_schema_chars() -> int:
    return len(json.dumps(anthropic.transform_schema(JudgeAnswer), sort_keys=True))


def price_judge_requests(
    requests: Mapping[str, dict[str, Any]], model: str, *, batch: bool
) -> tuple[Priced, ...]:
    """Each judge request's expected and worst cost, from its own text."""
    return tuple(
        Priced(
            custom_id,
            cost_usd(model, request_tokens(params), _JUDGE_EXPECTED_OUTPUT, batch=batch),
            cost_usd(model, request_tokens(params), MAX_JUDGE_TOKENS, batch=batch),
        )
        for custom_id, params in requests.items()
    )


def _judge_line(
    config: RunConfig, cases: Sequence[GoldCase], expected_output_tokens: int
) -> JudgeLine:
    chosen = [c for c in cases if not config.case_ids or c.id in config.case_ids]
    items: list[Priced] = []
    fixed = len(judge_prompt()) + _judge_schema_chars()
    # the draft the judge reads is about as long as a draft's answer
    draft_chars = round(expected_output_tokens * _CHARS_PER_TOKEN)
    for case in judged_cases(chosen):
        for index, note in enumerate(case.notes):  # the judge reads the first repeat only
            asked = terms_in_note(case, index)
            if not asked and not case.judge_only:
                continue
            extra = len(json.dumps([t.model_dump(mode="json") for t in asked])) + len(
                json.dumps(case.judge_only)
            )
            chars = fixed + len(note.text) + extra + draft_chars
            tokens = text_tokens("x" * chars, JUDGE_MODEL)
            items.append(
                Priced(
                    f"{case.id}-n{index}-r{JUDGED_REPEAT}",
                    cost_usd(JUDGE_MODEL, tokens, _JUDGE_EXPECTED_OUTPUT, batch=config.batch),
                    cost_usd(JUDGE_MODEL, tokens, MAX_JUDGE_TOKENS, batch=config.batch),
                )
            )
    return JudgeLine(
        JUDGE_MODEL,
        len(items),
        sum((p.usd_expected for p in items), Decimal(0)),
        sum((p.usd_worst for p in items), Decimal(0)),
        tuple(items),
    )


def _no_commit() -> str:
    return "estimate"


async def estimate(
    config: RunConfig,
    cases: Sequence[GoldCase],
    *,
    expected_output_tokens: int | None = None,
    judge: bool = False,
    retriever: GlossaryRetriever | None = None,
) -> Estimate:
    """What the run would cost, from the requests it would send. `expected_output_tokens` is the
    answer length to expect (default: the demo recordings' mean, 30 percent more on Haiku). With
    `judge`, what judging the drafts would add is a separate line."""
    need_retriever(config, cases, retriever)
    collector, _ = await collect(config, cases, retriever, git_commit=_no_commit)
    if collector.repeated:
        msg = f"custom id {collector.repeated[0]!r} is used twice in one run"
        raise ValueError(msg)
    return price_collected(config, cases, collector.requests, expected_output_tokens, judge=judge)


def price_collected(
    config: RunConfig,
    cases: Sequence[GoldCase],
    requests: dict[str, DraftRequest],
    expected_output_tokens: int | None = None,
    *,
    judge: bool = False,
) -> Estimate:
    """`estimate` for requests that are already built."""
    output = (
        default_output_tokens(config.model)
        if expected_output_tokens is None
        else expected_output_tokens
    )
    items = price_requests(config, requests, expected_output_tokens=output)
    judged = _judge_line(config, cases, output) if judge and not config.latency_sample else None
    return Estimate(
        calls=len(items),
        usd_expected=sum((p.usd_expected for p in items), Decimal(0)),
        usd_worst=sum((p.usd_worst for p in items), Decimal(0)),
        items=items,
        judge=judged,
        expected_output_tokens=output,
    )


def expected_total(got: Estimate) -> Decimal:
    """What the run is expected to cost in all, drafts plus judge: the sum `--approve-usd` must
    cover."""
    return got.usd_expected + (got.judge.usd_expected if got.judge is not None else Decimal(0))


def chunk_plan(estimate: Estimate, cap_left: Decimal) -> list[Chunk]:
    """The calls in slot order, split so each chunk's worst case fits what the cap has left once
    the chunks before it are paid (at their expected cost). Raises AiBudgetReached when a call
    can't be placed, so a run that can't finish inside the cap never starts."""
    chunks: list[Chunk] = []
    before = Decimal(0)
    ids: list[str] = []
    expected = worst = Decimal(0)
    for item in estimate.items:
        if ids and worst + item.usd_worst > cap_left - before:
            chunks.append(Chunk(tuple(ids), expected, worst))
            before += expected
            ids, expected, worst = [], Decimal(0), Decimal(0)
        if worst + item.usd_worst > cap_left - before:
            msg = (
                f"{item.custom_id}: its worst case ${item.usd_worst} does not fit the "
                f"${cap_left - before} the monthly cap leaves for it"
            )
            raise AiBudgetReached(msg)
        ids.append(item.custom_id)
        expected += item.usd_expected
        worst += item.usd_worst
    if ids:
        chunks.append(Chunk(tuple(ids), expected, worst))
    return chunks


def judge_plan(estimate: Estimate, cap_left: Decimal) -> list[Chunk]:
    """The judge's chunks, planned as the drafts are, in what the cap leaves once the drafts are
    paid (at their expected cost). Raises AiBudgetReached when even one call doesn't fit."""
    if estimate.judge is None:
        return []
    judging = Estimate(
        estimate.judge.calls,
        estimate.judge.usd_expected,
        estimate.judge.usd_worst,
        estimate.judge.items,
    )
    try:
        return chunk_plan(judging, cap_left - estimate.usd_expected)
    except AiBudgetReached as err:
        msg = f"the judge does not fit after the drafts: {err}"
        raise AiBudgetReached(msg) from None


def passed_the_estimate(billed: Decimal, expected: Decimal) -> bool:
    """The stop rule: the run has billed more than one and a half times what it was expected to."""
    return billed > expected * STOP_FACTOR


# the stop rule at the end of a run's drafts and of its judge --------------------------------------


FRESH_OK: Final = "this run needs a fresh OK"


@dataclass(frozen=True)
class SpendCheck:
    """One finished part of a live run (its drafts, or its judge): what it billed, what the calls
    it sent were expected to cost, and why it stopped early, if it did. The stop rule only looks
    before a chunk, so a run of one chunk is checked here, once its answers are in."""

    part: str
    billed: Decimal
    expected: Decimal
    stopped: str | None = None

    @property
    def needs_a_fresh_ok(self) -> bool:
        return self.stopped is not None or passed_the_estimate(self.billed, self.expected)

    def lines(self) -> list[str]:
        """What to print when the part needs a fresh OK."""
        return [
            f"{self.part}: billed ${self.billed:.4f} against ${self.expected:.4f} "
            "expected for what was sent",
            f"{self.part}: {self.stopped or STOPPED}",
            FRESH_OK,
        ]


def _first_stop(reasons: Iterable[str | None]) -> str | None:
    """The first "stopped: ..." reason among failures (a draft or a verdict never sent)."""
    for reason in reasons:
        if reason and "stopped:" in reason:
            return reason[reason.index("stopped:") :]
    return None


def _billed(records: Sequence[DraftRecord]) -> Decimal:
    return sum((r.generation.cost_usd for r in records if r.generation is not None), Decimal(0))


def _slot_id(record: DraftRecord) -> str:
    return DraftSlot(
        case_id=record.case_id, note_index=record.note_index, repeat=record.repeat
    ).custom_id


def sync_spend(results: RunResults, plan: Estimate) -> SpendCheck:
    """A synchronous run's drafts: the bill against the estimate of the drafts it sent (a draft
    the run stopped before sending is a NotSent record and was not sent)."""
    sent = {_slot_id(r) for r in results.records if not (r.failure or "").startswith("NotSent")}
    expected = sum((p.usd_expected for p in plan.items if p.custom_id in sent), Decimal(0))
    stopped = _first_stop(r.failure for r in results.records)
    if stopped is None and any(
        (r.failure or "").startswith("LedgerWriteFailed") for r in results.records
    ):
        # On the last draft no later one says "stopped", but a billed answer is missing from the
        # usage table: the run is not a clean one.
        stopped = "stopped: a billed draft was not recorded in the usage table"
    return SpendCheck("drafts", _billed(results.records), expected, stopped)


def _sent_expected(chunks: Sequence[BatchChunk]) -> Decimal | None:
    """What the created batches were expected to cost; None when one of them was not priced."""
    created = [c.usd_expected for c in chunks if c.batch_id is not None]
    if any(price is None for price in created):
        return None
    return sum((price for price in created if price is not None), Decimal(0))


def batch_spend(results: RunResults) -> SpendCheck | None:
    """A batched run's drafts: the bill against what its created batches were expected to cost.
    None for a run whose batches were not priced (a run without a ledger)."""
    expected = _sent_expected(results.batches)
    if expected is None:
        return None
    stopped = _first_stop(r.failure for r in results.records)
    return SpendCheck("drafts", _billed(results.records), expected, stopped)


def judge_spend(results: RunResults) -> SpendCheck | None:
    """The judge's bill against what its created batches were expected to cost; None when the
    run was not judged."""
    if results.judge is None:
        return None
    expected = _sent_expected(results.judge_batches)
    if expected is None:
        return None
    stopped = _first_stop(f.reason for f in results.judge.failures.values())
    return SpendCheck("judge", results.judge.total_cost_usd, expected, stopped)


# what a dry run plans against ---------------------------------------------------------------------


def planning_cap(
    asked: Decimal | None, env_cap: Callable[[], Decimal | str]
) -> tuple[Decimal | None, str] | str:
    """What a dry run plans against and how to say it: `--cap-left`, else the whole monthly cap
    of the environment, else nothing; or what is wrong with that cap."""
    if asked is None and os.environ.get(CAP_NAME):
        cap = env_cap()
        if isinstance(cap, str):
            return cap
        return cap, (
            f"planned against the whole monthly cap (${cap}), not what this month has left: "
            "pass --cap-left to plan against that"
        )
    return asked, f"planned against --cap-left ${asked}"


def approve_amount(total: Decimal) -> Decimal:
    """The amount `--approve-usd` must cover, rounded up to a hundredth of a cent so the printed
    amount always passes."""
    return total.quantize(Decimal("0.0001"), rounding=ROUND_CEILING)


# the ledger ---------------------------------------------------------------------------------------


def _now() -> datetime:
    return datetime.now(UTC)


class UsageRepository(Protocol):
    """What the ledger needs of the app's usage repository (`PgUsageRepository` has it)."""

    async def hold(
        self,
        job_id: UUID | None,
        amount_usd: Decimal,
        cap_usd: Decimal,
        now: datetime,
        ttl: timedelta = ...,
    ) -> UUID: ...

    async def release(self, hold_id: UUID) -> None: ...

    async def record(
        self, job_id: UUID | None, generation: GenerationInfo, at: datetime
    ) -> None: ...

    async def month_usage(self, now: datetime) -> MonthUsage: ...


class UsageLedger:
    """An eval run's money: holds against the monthly cap and a row for every billed answer, in
    the table the app's own spend report reads."""

    def __init__(
        self, repo: UsageRepository, cap_usd: Decimal, clock: Callable[[], datetime] = _now
    ) -> None:
        self.repo = repo
        self.cap_usd = cap_usd
        self.clock = clock

    async def cap_left(self) -> Decimal:
        usage = await self.repo.month_usage(self.clock())
        return max(self.cap_usd - usage.cost_usd, Decimal(0))

    async def hold(self, amount_usd: Decimal) -> UUID:
        return await self.repo.hold(None, amount_usd, self.cap_usd, self.clock(), HOLD_TTL)

    async def record(self, generation: GenerationInfo) -> None:
        await self.repo.record(None, generation, self.clock())

    async def release(self, hold_id: UUID) -> None:
        await self.repo.release(hold_id)

    def held(self, provider: EvalProvider, plan: RunPlan) -> "HeldProvider":
        return HeldProvider(provider, self, plan)


def guard_live(
    config: RunConfig,
    *,
    ai_mode: str,
    ledger: UsageLedger | None,
    estimate: Estimate,
    cap_left: Decimal,
) -> list[Chunk]:
    """The chunks a live run may send, or a refusal: live mode, a ledger, and a plan whose every
    call fits under what the cap has left."""
    if ai_mode != "live":
        msg = f"a live {config.model} run needs AI_MODE=live"
        raise LiveRefused(msg)
    if ledger is None:
        raise LiveRefused("a live run needs a usage ledger to hold and record its spend")
    chunks = chunk_plan(estimate, cap_left)
    judge_plan(estimate, cap_left)  # a judge that can't fit is refused before any draft is sent
    return chunks


async def plan_run(
    config: RunConfig,
    cases: Sequence[GoldCase],
    *,
    cap_left: Decimal,
    expected_output_tokens: int | None = None,
    judge: bool = False,
    retriever: GlossaryRetriever | None = None,
) -> RunPlan:
    """The estimate and the chunks for a run; raises AiBudgetReached when it can't fit."""
    got = await estimate(
        config,
        cases,
        expected_output_tokens=expected_output_tokens,
        judge=judge,
        retriever=retriever,
    )
    return RunPlan(got, tuple(chunk_plan(got, cap_left)))


# a synchronous live run ---------------------------------------------------------------------------


class HeldProvider:
    """Wraps an eval provider for a synchronous live run: it holds each chunk's worst case before
    the chunk's first call, records every billed answer (a failed one too) as it arrives, releases
    the hold when the next chunk starts or the run ends, and stops the run, with a NotSent for
    each later draft, when the money runs out or the spend passes the estimate by half."""

    def __init__(self, inner: EvalProvider, ledger: UsageLedger, plan: RunPlan) -> None:
        self._inner = inner
        self._ledger = ledger
        self._plan = plan
        self._chunk_of = {cid: i for i, c in enumerate(plan.chunks) for cid in c.custom_ids}
        self._open: int | None = None
        self._hold: UUID | None = None
        self._stopped: str | None = None
        self.billed = Decimal(0)

    async def _release(self) -> None:
        if self._hold is not None:
            hold, self._hold = self._hold, None
            await self._ledger.release(hold)

    async def close(self) -> None:
        await self._release()

    async def _start(self, index: int) -> None:
        """Begin a chunk: the chunk counts as open only once its hold is placed, so a draft is
        never sent without one."""
        await self._release()
        sent = sum((c.usd_expected for c in self._plan.chunks[:index]), Decimal(0))
        if passed_the_estimate(self.billed, sent):
            self._stopped = STOPPED
            raise NotSent(STOPPED)
        try:
            self._hold = await self._ledger.hold(self._plan.chunks[index].usd_worst)
        except AiBudgetReached as err:
            self._stopped = f"stopped: {err}"
            raise NotSent(self._stopped) from None
        except Exception as err:
            self._stopped = f"stopped: the usage ledger failed ({type(err).__name__})"
            raise NotSent(self._stopped) from None
        self._open = index

    async def _record(self, generation: GenerationInfo) -> bool:
        """Write one bill; when the ledger can't, the run stops (nothing more is sent)."""
        self.billed += generation.cost_usd
        try:
            await self._ledger.record(generation)
        except Exception as err:
            self._stopped = f"stopped: the usage ledger failed ({type(err).__name__})"
            return False
        return True

    async def draft(self, slot: DraftSlot, request: DraftRequest) -> ProviderResult:
        if self._stopped is not None:
            raise NotSent(self._stopped)
        index = self._chunk_of.get(slot.custom_id)
        if index is None:
            raise NotSent("this draft is in no chunk of the plan")
        if index != self._open:
            await self._start(index)
        try:
            result = await self._inner.draft(slot, request)
        except BilledError as err:
            if err.generation is not None:
                await self._record(err.generation)  # a failed write keeps the error as it is
            raise
        if not await self._record(result.generation):
            msg = "the answer was billed but could not be written to the usage table"
            raise LedgerWriteFailed(msg, generation=result.generation)
        return result


# a usage table for tests --------------------------------------------------------------------------


class FakeUsageRepository:
    """An in-memory usage table for tests that don't need a database. It keeps the cap rule (a
    hold that would pass the cap is refused) but not the month's edges or a hold's expiry."""

    def __init__(self, spent: Decimal = Decimal(0)) -> None:
        self.spent = spent
        self.holds: dict[UUID, Decimal] = {}
        self.ttls: list[timedelta] = []
        self.recorded: list[tuple[GenerationInfo, datetime]] = []
        self.log: list[str] = []

    async def hold(
        self,
        job_id: UUID | None,
        amount_usd: Decimal,
        cap_usd: Decimal,
        now: datetime,
        ttl: timedelta = timedelta(minutes=15),
    ) -> UUID:
        if self.spent + sum(self.holds.values(), Decimal(0)) + amount_usd > cap_usd:
            raise AiBudgetReached("the monthly AI cap would be passed")
        hold_id = uuid4()
        self.holds[hold_id] = amount_usd
        self.ttls.append(ttl)
        self.log.append(f"hold {amount_usd}")
        return hold_id

    async def release(self, hold_id: UUID) -> None:
        self.holds.pop(hold_id, None)
        self.log.append("release")

    async def record(self, job_id: UUID | None, generation: GenerationInfo, at: datetime) -> None:
        self.spent += generation.cost_usd
        self.recorded.append((generation, at))
        self.log.append(f"record {generation.cost_usd}")

    async def month_usage(self, now: datetime) -> MonthUsage:
        return MonthUsage(
            cost_usd=self.spent, calls=len(self.recorded), billed_calls=len(self.recorded)
        )


# what the dry run prints --------------------------------------------------------------------------


def describe(
    config: RunConfig,
    got: Estimate,
    chunks: Sequence[Chunk] | None,
    judge_chunks: Sequence[Chunk] = (),
) -> list[str]:
    """The estimate as lines to print: calls, expected and worst dollars, the judge apart, and the
    chunk plan (when there is a cap to plan against)."""
    kind = "batch (half price)" if config.batch else "synchronous"
    lines = [
        f"model: {config.model} ({kind})",
        f"calls: {got.calls}",
        f"expected answer: {got.expected_output_tokens} tokens",
        f"expected: ${got.usd_expected:.4f}",
        f"worst case: ${got.usd_worst:.4f}",
    ]
    if got.judge is not None:
        lines.append(
            f"judge ({got.judge.model}), kept apart: {got.judge.calls} calls, "
            f"expected ${got.judge.usd_expected:.4f}, worst case ${got.judge.usd_worst:.4f}"
        )
    if chunks is None:
        lines.append("chunks: not planned (no cap given: use --cap-left)")
    else:
        lines.append(f"chunks: {len(chunks)}")
        lines.extend(
            f"  chunk {i}: {len(c.custom_ids)} calls, expected ${c.usd_expected:.4f}, "
            f"held ${c.usd_worst:.4f}"
            for i, c in enumerate(chunks, start=1)
        )
        lines.extend(
            f"  judge chunk {i}: {len(c.custom_ids)} calls, expected ${c.usd_expected:.4f}, "
            f"held ${c.usd_worst:.4f}"
            for i, c in enumerate(judge_chunks, start=1)
        )
    return lines
