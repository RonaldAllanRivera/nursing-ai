"""Batched runs at half price: a batch is two passes through the same pipeline.

Pass 1 runs the pipeline with a provider that only keeps each request and stops. The requests go
to the Message Batches API, each under its draft's custom id. Pass 2 runs the pipeline again with
a provider that answers each draft from its batch result, so a batched draft is built, checked and
recorded exactly as a synchronous one is. Results arrive in any order and are matched by custom id,
never by position.

The results file is saved with each batch's id right after the batch is created, before anything
polls, so a closed terminal loses nothing: `resume` finishes the chunks that are not yet recorded.
A batch can take up to a day. This module's tests never reach the network or the Batches API.
"""

import asyncio
import hashlib
import json
import random
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Final, Literal, Protocol, TypedDict, cast

import anthropic
from nursing_core.domain.errors import AiBudgetReached, BilledError, ProviderUnavailable
from nursing_core.domain.model_output import DraftRequest, ProviderResult, request_payload
from nursing_core.domain.notes import GenerationInfo
from nursing_core.ports import GlossaryRetriever
from nursing_core.providers.anthropic import (
    Effort,
    read_message,
    request_params,
    result_from_message,
)
from nursing_core.providers.pricing import cost_usd

from nursing_evals.cases import GoldCase
from nursing_evals.judge.anthropic import (
    JUDGE_MODEL,
    judge_bill,
    judge_from_message,
    judge_request_params,
)
from nursing_evals.judge.models import JUDGE_PROMPT_VERSION, JudgedRun, JudgeFailure, JudgeResult
from nursing_evals.judge.port import judge_fingerprint, judge_prompt_sha256, judgeable
from nursing_evals.money import (
    STOPPED,
    Estimate,
    UsageLedger,
    chunk_plan,
    passed_the_estimate,
    price_collected,
    price_judge_requests,
)
from nursing_evals.recordings import RecordingProvider
from nursing_evals.results import (
    BatchChunk,
    DraftRecord,
    DraftSlot,
    RunConfig,
    RunResults,
    load_results,
    save_results,
)
from nursing_evals.runner import (
    _git_commit,  # pyright: ignore[reportPrivateUsage]
    _now,  # pyright: ignore[reportPrivateUsage]
    collect,
    need_retriever,
    run,
)

BatchStatus = Literal["in_progress", "canceling", "ended"]
POLL_INTERVAL_S: Final = 60.0
_CUSTOM_ID: Final = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")

Sleep = Callable[[float], Awaitable[None]]


@dataclass(frozen=True)
class BatchFailure:
    """A request the batch did not answer: it errored, was canceled or ran out of time."""

    kind: Literal["errored", "canceled", "expired"]
    detail: str


class BatchRequest(TypedDict):
    custom_id: str
    params: dict[str, Any]


BatchAnswer = anthropic.types.Message | BatchFailure


class BatchClient(Protocol):
    async def create(self, requests: Sequence[BatchRequest]) -> str:
        """Start a batch and give back its id."""
        ...

    async def status(self, batch_id: str) -> BatchStatus: ...

    async def results(self, batch_id: str) -> dict[str, BatchAnswer]:
        """Every answer of an ended batch, by custom id (in no promised order)."""
        ...


# why a draft or a verdict has no answer ------------------------------


class BatchResultError(Exception):
    """A batched draft has no usable answer. The class name leads the failure text."""


class BatchErrored(BatchResultError): ...


class BatchExpired(BatchResultError): ...


class BatchCanceled(BatchResultError): ...


class BatchMissing(BatchResultError): ...


class BatchNotCreated(ProviderUnavailable):
    """The service refused to create the batch, so none exists. Any other create failure may
    have left a batch that is running."""


class BatchRequestChanged(BatchResultError, BilledError):
    """Carries the cost of the answer it could not use."""


_FAILURES: Final[dict[str, type[BatchResultError]]] = {
    "errored": BatchErrored,
    "expired": BatchExpired,
    "canceled": BatchCanceled,
}


# a client for tests --------------------------------------------------


Answer = Callable[[str, dict[str, Any]], BatchAnswer]


class FakeBatchClient:
    """Answers each request of a batch from `answer(custom_id, params)`, in reverse or shuffled
    order. `polls_before_ended` polls say "in progress" first; `omit` leaves answers out;
    `crash_on_status` stands in for a closed terminal while polling."""

    def __init__(
        self,
        answer: Answer,
        *,
        order: Literal["reversed", "shuffled"] = "reversed",
        omit: frozenset[str] = frozenset(),
        crash_on_status: bool = False,
        on_status: Callable[[str], None] | None = None,
        polls_before_ended: int = 1,
        fail_create_on: int | None = None,
        create_error: BaseException | None = None,
    ) -> None:
        self.create_error = create_error
        self.fail_create_on = fail_create_on
        self.answer = answer
        self.order = order
        self.omit = omit
        self.crash_on_status = crash_on_status
        self.on_status = on_status
        self.polls_before_ended = polls_before_ended
        self.created: list[list[BatchRequest]] = []
        self._polls: dict[str, int] = {}
        self._rng = random.Random(7)  # noqa: S311 - a test shuffle, not a secret

    async def create(self, requests: Sequence[BatchRequest]) -> str:
        if self.fail_create_on == len(self.created) + 1:
            raise self.create_error or ProviderUnavailable("the batch service call failed")
        self.created.append(list(requests))
        batch_id = f"msgbatch_{len(self.created)}"
        self._polls[batch_id] = 0
        return batch_id

    async def status(self, batch_id: str) -> BatchStatus:
        if self.on_status is not None:
            self.on_status(batch_id)
        if self.crash_on_status:
            raise RuntimeError("the terminal closed while polling")
        self._polls[batch_id] += 1
        return "in_progress" if self._polls[batch_id] <= self.polls_before_ended else "ended"

    async def results(self, batch_id: str) -> dict[str, BatchAnswer]:
        requests = self.created[int(batch_id.rsplit("_", 1)[1]) - 1]
        items = [r for r in requests if r["custom_id"] not in self.omit]
        if self.order == "shuffled":
            self._rng.shuffle(items)
        else:
            items.reverse()
        return {r["custom_id"]: self.answer(r["custom_id"], r["params"]) for r in items}


# the real client -----------------------------------------------------


READ_RETRIES: Final = 2


class AnthropicBatchClient:
    """The Batches API through the SDK. A failed call raises a plain ProviderUnavailable: the SDK's
    own message can echo what was sent. A create is never retried, however the SDK client was
    built (a create sent twice could make a second batch); a status or results read is retried
    twice, as reading twice costs nothing."""

    def __init__(self, client: anthropic.AsyncAnthropic) -> None:
        self._create = client.with_options(max_retries=0)
        self._read = client.with_options(max_retries=READ_RETRIES)

    async def create(self, requests: Sequence[BatchRequest]) -> str:
        try:
            batch = await self._create.messages.batches.create(requests=cast("Any", list(requests)))
        except anthropic.APIStatusError as err:
            if err.status_code < 500:
                # The service answered and said no: no batch was made. A server error may have
                # come after the batch was made, so it is treated like a timeout.
                raise BatchNotCreated("the batch service refused the call") from None
            raise ProviderUnavailable("the batch service call failed") from None
        except anthropic.APIError:
            # A timeout or a lost connection: the batch may exist all the same.
            raise ProviderUnavailable("the batch service call failed") from None
        return batch.id

    async def status(self, batch_id: str) -> BatchStatus:
        try:
            batch = await self._read.messages.batches.retrieve(batch_id)
        except anthropic.APIError:
            raise ProviderUnavailable("the batch service call failed") from None
        if batch.processing_status not in ("in_progress", "canceling", "ended"):
            raise ProviderUnavailable("the batch service gave a status that is not known")
        return batch.processing_status

    async def results(self, batch_id: str) -> dict[str, BatchAnswer]:
        found: dict[str, BatchAnswer] = {}
        try:
            decoder = await self._read.messages.batches.results(batch_id)
            async for item in decoder:
                result = item.result
                if result.type == "succeeded":
                    found[item.custom_id] = result.message
                elif result.type == "errored":
                    # The error's type only: its message could carry what was sent.
                    found[item.custom_id] = BatchFailure("errored", result.error.error.type)
                elif result.type == "canceled":
                    found[item.custom_id] = BatchFailure("canceled", "canceled before it ran")
                else:
                    found[item.custom_id] = BatchFailure("expired", "ran out of time")
        except (anthropic.APIError, ValueError):
            raise ProviderUnavailable("the batch service call failed") from None
        return found


# the two passes ------------------------------------------------------


class _NotThisChunk(Exception):
    """Pass 2 skips the drafts that belong to another chunk."""


def _digest(request: DraftRequest, config: RunConfig) -> str:
    params = request_params(request, model=config.model, effort=config.effort)
    text = json.dumps({"payload": request_payload(request), "params": params}, sort_keys=True)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class _Answers:
    """Pass 2's provider: each draft is answered from its batch result."""

    def __init__(
        self, config: RunConfig, chunk: BatchChunk, answers: Mapping[str, BatchAnswer]
    ) -> None:
        self._config = config
        self._chunk = chunk
        self._answers = answers

    async def draft(self, slot: DraftSlot, request: DraftRequest) -> ProviderResult:
        cid = slot.custom_id
        if cid not in self._chunk.custom_ids:
            raise _NotThisChunk
        if _digest(request, self._config) != self._chunk.request_sha256.get(cid):
            billed = _bill_draft(self._answers.get(cid), self._config)
            raise BatchRequestChanged(
                "the request is not the one the batch was sent", generation=billed
            )
        answer = self._answers.get(cid)
        if answer is None:
            raise BatchMissing("the batch ended without an answer for this draft")
        if isinstance(answer, BatchFailure):
            raise _FAILURES[answer.kind](answer.detail)
        return result_from_message(
            request,
            answer,
            model=self._config.model,
            effort=self._config.effort,
            latency_ms=0,  # a batch has no waiting time worth timing
            batch=True,
        )


def _bill_draft(answer: BatchAnswer | None, config: RunConfig) -> GenerationInfo | None:
    """What a succeeded answer cost at the batch price, read from the answer alone (as core reads
    it), even when the draft can't use it; None when nothing was billed or it can't be read."""
    if not isinstance(answer, anthropic.types.Message):
        return None
    read = read_message(answer)
    if read is None:
        return None
    try:
        cost = cost_usd(
            config.model,
            read.input_tokens,
            read.output_tokens,
            read.cache_creation,
            read.cache_read,
            batch=True,
        )
    except ValueError:
        return None
    return GenerationInfo(
        provider="anthropic",
        model=read.model,
        prompt_version=config.prompt_version,
        input_tokens=read.input_tokens + read.cache_creation + read.cache_read,
        output_tokens=read.output_tokens,
        cost_usd=cost,
        latency_ms=0,
        effort=config.effort,
        batch=True,
        cache_read_tokens=read.cache_read,
        cache_creation_tokens=read.cache_creation,
    )


def _billed_anyway(
    record: DraftRecord, answer: BatchAnswer | None, config: RunConfig
) -> DraftRecord:
    """A draft that failed before pass 2 reached its answer still had that answer billed."""
    if record.generation is not None:
        return record
    generation = _bill_draft(answer, config)
    return record if generation is None else record.model_copy(update={"generation": generation})


UNKNOWN: Final = (
    "the outcome of this draft's batch is unknown; check the Anthropic Console's batches"
)


def _failed(slot: DraftSlot, kind: str, reason: str) -> DraftRecord:
    return DraftRecord(
        case_id=slot.case_id,
        note_index=slot.note_index,
        repeat=slot.repeat,
        failure=f"{kind}: {reason}",
        draft=None,
        checklist=[],
        generation=None,
        request_hits=[],
    )


def _mark_unsent(results: RunResults, cases: Sequence[GoldCase]) -> RunResults:
    """A planned draft in no saved batch and with no record was never sent (the run was stopped
    between two creates): it gets a BatchNotSent record, so each planned id ends with one."""
    sent = {cid for b in results.batches for cid in b.custom_ids}
    have = {_record_id(r) for r in results.records}
    lost = [cid for cid in results.planned_ids if cid not in sent and cid not in have]
    if not lost:
        return results
    reason = "the run stopped before this draft's batch was created"
    records = [_failed(_slot_of(cid), "BatchNotSent", reason) for cid in lost]
    return results.model_copy(update={"records": _ordered([*results.records, *records], cases)})


def _slot_of(custom_id: str) -> DraftSlot:
    head, note, repeat = custom_id.rsplit("-", 2)
    return DraftSlot(case_id=head, note_index=int(note[1:]), repeat=int(repeat[1:]))


def _record_id(record: DraftRecord) -> str:
    return DraftSlot(
        case_id=record.case_id, note_index=record.note_index, repeat=record.repeat
    ).custom_id


def _ordered(records: Sequence[DraftRecord], cases: Sequence[GoldCase]) -> list[DraftRecord]:
    """The order a synchronous run keeps: by case, then repeat, then note."""
    position = {c.id: i for i, c in enumerate(cases)}
    return sorted(
        records, key=lambda r: (position.get(r.case_id, len(position)), r.repeat, r.note_index)
    )


def _check_ids(ids: Sequence[str]) -> None:
    seen: set[str] = set()
    for cid in ids:
        if not _CUSTOM_ID.fullmatch(cid):
            msg = f"custom id {cid!r} is not 1 to 64 letters, digits, '_' or '-'"
            raise ValueError(msg)
        if cid in seen:
            msg = f"custom id {cid!r} is used twice in one batch"
            raise ValueError(msg)
        seen.add(cid)


def _plan(ids: Sequence[str], chunks: Sequence[Sequence[str]] | None) -> list[list[str]]:
    if chunks is None:
        return [list(ids)] if ids else []
    planned = [list(group) for group in chunks if group]
    flat = [cid for group in planned for cid in group]
    _check_ids(flat)
    unknown = [cid for cid in flat if cid not in ids]
    if unknown:
        msg = f"chunk names {unknown[0]!r}, which is no draft of this run"
        raise ValueError(msg)
    left_out = [cid for cid in ids if cid not in flat]
    if left_out:
        msg = f"{left_out[0]!r} is in no chunk"
        raise ValueError(msg)
    return planned


async def _wait(client: BatchClient, batch_id: str, sleep: Sleep, poll_interval: float) -> None:
    while await client.status(batch_id) != "ended":
        await sleep(poll_interval)


async def _record_chunk(
    results: RunResults,
    chunk: BatchChunk,
    answers: Mapping[str, BatchAnswer],
    cases: Sequence[GoldCase],
    retriever: GlossaryRetriever | None,
    recordings_dir: Path,
) -> list[DraftRecord]:
    """Pass 2 for one chunk: the records of its drafts, each good answer saved as a recording."""
    provider = RecordingProvider(
        _Answers(results.config, chunk, answers), recordings_dir, results.config
    )
    again = await run(
        results.config,
        cases,
        provider=provider,
        retriever=retriever,
        clock=lambda: results.started_at,
        git_commit=lambda: results.git_commit,
    )
    mine = set(chunk.custom_ids)
    return [
        _billed_anyway(r, answers.get(_record_id(r)), results.config)
        for r in again.records
        if _record_id(r) in mine
    ]


async def _bill(ledger: UsageLedger | None, records: Sequence[DraftRecord]) -> None:
    """Every billed result goes in the usage table: the good answers and the failures that were
    billed too, each at its batch price."""
    if ledger is None:
        return
    for record in records:
        if record.generation is not None:
            await ledger.record(record.generation)


def _billed(records: Sequence[DraftRecord]) -> Decimal:
    return sum((r.generation.cost_usd for r in records if r.generation is not None), Decimal(0))


async def _settle_chunk(
    results: RunResults,
    index: int,
    cases: Sequence[GoldCase],
    *,
    client: BatchClient,
    ledger: UsageLedger | None,
    results_dir: Path,
    recordings_dir: Path,
    retriever: GlossaryRetriever | None,
    sleep: Sleep,
    poll_interval: float,
) -> RunResults:
    """Wait for one chunk's batch, record its answers (in the file, in the usage table), then let
    go of its hold. A chunk that is still an intent has no batch id: the service may or may not
    have made the batch, so each draft says its outcome is unknown and the hold stays."""
    chunk = results.batches[index]
    if chunk.batch_id is None:
        fresh = [_failed(_slot_of(cid), "BatchUnknown", UNKNOWN) for cid in chunk.custom_ids]
    else:
        await _wait(client, chunk.batch_id, sleep, poll_interval)
        answers = await client.results(chunk.batch_id)
        fresh = await _record_chunk(results, chunk, answers, cases, retriever, recordings_dir)
        absent = [cid for cid in chunk.custom_ids if cid not in {_record_id(r) for r in fresh}]
        if absent:
            msg = f"these cases can't make the planned draft {absent[0]!r}: nothing was recorded"
            raise ValueError(msg)
        await _bill(ledger, fresh)
        if ledger is not None and chunk.hold_id is not None:
            await ledger.release(chunk.hold_id)
    mine = set(chunk.custom_ids)
    kept = [r for r in results.records if _record_id(r) not in mine]
    batches = list(results.batches)
    batches[index] = chunk.model_copy(update={"recorded": True})
    results = results.model_copy(
        update={"records": _ordered([*kept, *fresh], cases), "batches": batches}
    )
    save_results(results, results_dir)
    return results


def _need_ledger(results: RunResults, ledger: UsageLedger | None) -> None:
    """A saved run that holds money can't be finished without the ledger that releases it."""
    if ledger is not None:
        return
    chunks = [*results.batches, *results.judge_batches]
    if any(c.hold_id is not None and c.batch_id is not None and not c.recorded for c in chunks):
        msg = "this run holds money against the monthly cap: give the usage ledger to finish it"
        raise ValueError(msg)


async def _finish_drafts(
    results: RunResults,
    cases: Sequence[GoldCase],
    *,
    client: BatchClient,
    ledger: UsageLedger | None,
    results_dir: Path,
    recordings_dir: Path,
    retriever: GlossaryRetriever | None,
    sleep: Sleep,
    poll_interval: float,
    clock: Callable[[], datetime],
) -> RunResults:
    for index, chunk in enumerate(results.batches):
        if chunk.recorded:
            continue
        results = await _settle_chunk(
            results,
            index,
            cases,
            client=client,
            ledger=ledger,
            results_dir=results_dir,
            recordings_dir=recordings_dir,
            retriever=retriever,
            sleep=sleep,
            poll_interval=poll_interval,
        )
    have = {_record_id(r) for r in results.records}
    complete = all(cid in have for cid in results.planned_ids)
    if results.finished_at is None and complete and all(b.recorded for b in results.batches):
        results = results.model_copy(update={"finished_at": clock()})
        save_results(results, results_dir)
    return results


def _refused(err: BaseException) -> bool:
    """The service itself said no to the create, so no batch exists. Anything else (a timeout, a
    lost connection, a cancel) may have left a batch that is running and billing."""
    if isinstance(err, anthropic.APIStatusError):
        return err.status_code < 500  # a server error may have come after the batch was made
    return isinstance(err, BatchNotCreated)


def _sum_of(chunk_ids: Sequence[str], prices: Mapping[str, Decimal]) -> Decimal:
    """One price (the worst case, or the expected cost) summed over a chunk's calls."""
    return sum((prices[cid] for cid in chunk_ids), Decimal(0))


async def run_batch(
    config: RunConfig,
    cases: Sequence[GoldCase],
    *,
    client: BatchClient,
    results_dir: Path,
    recordings_dir: Path,
    ledger: UsageLedger | None = None,
    retriever: GlossaryRetriever | None = None,
    chunks: Sequence[Sequence[str]] | None = None,
    expected_output_tokens: int | None = None,
    sleep: Sleep = asyncio.sleep,
    poll_interval: float = POLL_INTERVAL_S,
    clock: Callable[[], datetime] = _now,
    git_commit: Callable[[], str] = _git_commit,
    label: str | None = None,
) -> RunResults:
    """Draft every note of every case through one batch per chunk (one chunk of everything by
    default), one chunk after another. With a ledger (a live run needs one) each chunk's worst case
    is held before its batch is created and let go once its answers are recorded; the run stops
    before a chunk when the money is short or the spend has passed the estimate by half. The
    results file keeps each chunk as an intent before its create, and its batch id after."""
    if not config.batch:
        msg = "run_batch needs a config with batch=True"
        raise ValueError(msg)
    if config.provider == "anthropic" and ledger is None:
        raise ValueError("a live batch run needs a usage ledger to hold and record its spend")
    need_retriever(config, cases, retriever)
    collector, first = await collect(
        config, cases, retriever, clock=clock, git_commit=git_commit, label=label
    )
    if collector.repeated:
        msg = f"custom id {collector.repeated[0]!r} is used twice in one batch"
        raise ValueError(msg)
    ids = list(collector.requests)
    _check_ids(ids)
    worst: dict[str, Decimal] = {}
    expected: dict[str, Decimal] = {}
    sent_expected = Decimal(0)
    if ledger is not None:
        priced = price_collected(config, cases, collector.requests, expected_output_tokens)
        worst = {p.custom_id: p.usd_worst for p in priced.items}
        expected = {p.custom_id: p.usd_expected for p in priced.items}
        if chunks is None:  # raises AiBudgetReached before anything is saved or sent
            chunks = [list(c.custom_ids) for c in chunk_plan(priced, await ledger.cap_left())]
    plan = _plan(ids, chunks)
    # Drafts that failed before any request was made keep their failure; the rest wait for answers.
    results = first.model_copy(
        update={
            "records": [r for r in first.records if _record_id(r) not in collector.requests],
            "finished_at": None,
            "planned_ids": ids,
        }
    )
    # the plan is on disk before anything is created; a second run with this id can't replace it
    save_results(results, results_dir, new=True)
    stopped: str | None = None
    for position, group in enumerate(plan):
        if ledger is not None and passed_the_estimate(_billed(results.records), sent_expected):
            stopped = STOPPED
        hold_id = None
        if stopped is None and ledger is not None:
            try:
                hold_id = await ledger.hold(_sum_of(group, worst))
            except AiBudgetReached as err:
                stopped = f"stopped: {err}"
        if stopped is not None:
            unsent = [
                _failed(collector.slots[cid], "BatchNotSent", stopped)
                for rest in plan[position:]
                for cid in rest
            ]
            results = results.model_copy(
                update={"records": _ordered([*results.records, *unsent], cases)}
            )
            save_results(results, results_dir)
            break
        requests = [
            BatchRequest(
                custom_id=cid,
                params=request_params(
                    collector.requests[cid], model=config.model, effort=config.effort
                ),
            )
            for cid in group
        ]
        intent = BatchChunk(
            custom_ids=group,
            hold_id=hold_id,
            request_sha256={cid: _digest(collector.requests[cid], config) for cid in group},
            usd_expected=None if ledger is None else _sum_of(group, expected),
        )
        index = len(results.batches)
        results = results.model_copy(update={"batches": [*results.batches, intent]})
        save_results(results, results_dir)  # the intent is on disk before the create
        try:
            batch_id = await client.create(requests)
        except BaseException as err:
            reason = str(err) or type(err).__name__
            later = [cid for rest in plan[position + 1 :] for cid in rest]
            if _refused(err):
                # No batch exists: let go of the money, and say none of these were sent.
                if ledger is not None and hold_id is not None:
                    await ledger.release(hold_id)
                batches = results.batches[:index]
                lost = [
                    _failed(collector.slots[c], "BatchNotSent", reason) for c in [*group, *later]
                ]
            else:
                # The batch may exist: keep the intent and its hold (the hold's own expiry frees
                # the money), and say the outcome of these drafts is unknown.
                batches = [*results.batches[:index], intent.model_copy(update={"recorded": True})]
                lost = [
                    *(_failed(collector.slots[c], "BatchUnknown", UNKNOWN) for c in group),
                    *(
                        _failed(collector.slots[c], "BatchNotSent", f"an earlier batch: {reason}")
                        for c in later
                    ),
                ]
            results = results.model_copy(
                update={"batches": batches, "records": _ordered([*results.records, *lost], cases)}
            )
            save_results(results, results_dir)
            raise
        sent_expected += sum((expected.get(cid, Decimal(0)) for cid in group), Decimal(0))
        batches = list(results.batches)
        batches[index] = intent.model_copy(update={"batch_id": batch_id})
        results = results.model_copy(update={"batches": batches})
        save_results(results, results_dir)  # the id is safe on disk before anything polls
        results = await _settle_chunk(
            results,
            index,
            cases,
            client=client,
            ledger=ledger,
            results_dir=results_dir,
            recordings_dir=recordings_dir,
            retriever=retriever,
            sleep=sleep,
            poll_interval=poll_interval,
        )
    return await _finish_drafts(
        results,
        cases,
        client=client,
        ledger=ledger,
        results_dir=results_dir,
        recordings_dir=recordings_dir,
        retriever=retriever,
        sleep=sleep,
        poll_interval=poll_interval,
        clock=clock,
    )


# the judge's batch ---------------------------------------------------


def _failure(reason: str, err: Exception | None = None) -> JudgeFailure:
    generation = err.generation if isinstance(err, BilledError) else None
    return JudgeFailure(reason=reason, generation=generation)


def _bill_judge(
    answer: BatchAnswer | None, case: GoldCase, slot: DraftSlot, model: str, effort: str
) -> GenerationInfo | None:
    """What a succeeded judge answer cost, even when it can't be used."""
    if not isinstance(answer, anthropic.types.Message):
        return None
    try:
        return judge_from_message(
            answer, case, slot.note_index, model=model, effort=effort, batch=True
        ).generation
    except BilledError as err:
        return err.generation
    except Exception:
        return None


def _judged(
    results: RunResults,
    chunk: BatchChunk,
    cases: Sequence[GoldCase],
    answers: Mapping[str, BatchAnswer],
) -> JudgedRun:
    model = chunk.model or JUDGE_MODEL
    effort = chunk.effort or "medium"
    verdicts: dict[str, JudgeResult] = {}
    failures: dict[str, JudgeFailure] = {}
    mine = set(chunk.custom_ids)
    seen: set[str] = set()
    for case, slot, draft in judgeable(results, cases):
        cid = slot.custom_id
        if cid not in mine:
            continue
        seen.add(cid)
        fingerprint = judge_fingerprint(case, slot.note_index, draft)
        answer = answers.get(cid)
        if fingerprint != chunk.request_sha256.get(cid):
            billed = _bill_judge(answer, case, slot, model, effort)
            failures[cid] = JudgeFailure(
                reason="JudgeChanged: what was judged is not what was sent", generation=billed
            )
        elif answer is None:
            failures[cid] = _failure("BatchMissing: the batch ended without an answer")
        elif isinstance(answer, BatchFailure):
            failures[cid] = _failure(f"{_FAILURES[answer.kind].__name__}: {answer.detail}")
        else:
            try:
                verdict = judge_from_message(
                    answer, case, slot.note_index, model=model, effort=effort, batch=True
                )
            except Exception as err:
                failures[cid] = _failure(f"{type(err).__name__}: {err}", err)
            else:
                verdicts[cid] = verdict.model_copy(update={"fingerprint": fingerprint})
    # An answer whose draft can no longer be judged (its case was edited or deleted while the
    # batch was out) is still billed, from the answer alone, and becomes a failure.
    for cid in chunk.custom_ids:
        if cid in seen:
            continue
        answer = answers.get(cid)
        billed = None
        if isinstance(answer, anthropic.types.Message):
            billed = judge_bill(answer, model=model, effort=effort, batch=True)
        failures[cid] = JudgeFailure(
            reason="JudgeChanged: the case changed since the batch was sent", generation=billed
        )
    return JudgedRun(
        model=model,
        effort=effort,
        prompt_version=chunk.prompt_version or JUDGE_PROMPT_VERSION,
        prompt_sha256=chunk.prompt_sha256 or judge_prompt_sha256(),  # as sent, not as read
        verdicts=verdicts,
        failures=failures,
    )


def _unknown_judged(chunk: BatchChunk) -> JudgedRun:
    """A judge batch whose create may or may not have happened: every verdict is unknown."""
    reason = f"BatchUnknown: {UNKNOWN}"
    return JudgedRun(
        model=chunk.model or JUDGE_MODEL,
        effort=chunk.effort or "medium",
        prompt_version=chunk.prompt_version or JUDGE_PROMPT_VERSION,
        prompt_sha256=chunk.prompt_sha256 or judge_prompt_sha256(),
        failures={cid: JudgeFailure(reason=reason) for cid in chunk.custom_ids},
    )


def _merge(base: JudgedRun | None, add: JudgedRun) -> JudgedRun:
    """One judgement from the judge's chunks: a verdict replaces an earlier failure of its draft."""
    if base is None:
        return add
    verdicts = {**base.verdicts, **add.verdicts}
    failures = {c: f for c, f in {**base.failures, **add.failures}.items() if c not in verdicts}
    return base.model_copy(update={"verdicts": verdicts, "failures": failures})


def _not_sent_judged(ids: Sequence[str], reason: str, like: JudgedRun) -> JudgedRun:
    failures = {cid: JudgeFailure(reason=f"BatchNotSent: {reason}") for cid in ids}
    return like.model_copy(update={"verdicts": {}, "failures": failures})


def _pending_judged(ids: Sequence[str], batch_id: str, like: JudgedRun) -> JudgedRun:
    reason = (
        f"BatchPending: judge batch {batch_id} created, verdicts not read yet; resume to finish"
    )
    failures = {cid: JudgeFailure(reason=reason) for cid in ids}
    return like.model_copy(update={"verdicts": {}, "failures": failures})


def _judge_billed(judged: JudgedRun | None) -> Decimal:
    return judged.total_cost_usd if judged is not None else Decimal(0)


async def _bill_judged(ledger: UsageLedger | None, judged: JudgedRun) -> None:
    if ledger is None:
        return
    for item in (*judged.verdicts.values(), *judged.failures.values()):
        if item.generation is not None:
            await ledger.record(item.generation)


async def _settle_judge_chunk(
    results: RunResults,
    index: int,
    cases: Sequence[GoldCase],
    *,
    client: BatchClient,
    ledger: UsageLedger | None,
    results_dir: Path,
    sleep: Sleep,
    poll_interval: float,
) -> RunResults:
    chunk = results.judge_batches[index]
    if chunk.batch_id is None:  # an intent whose create may have happened: the hold stays
        judged = _unknown_judged(chunk)
    else:
        await _wait(client, chunk.batch_id, sleep, poll_interval)
        judged = _judged(results, chunk, cases, await client.results(chunk.batch_id))
        await _bill_judged(ledger, judged)
        if ledger is not None and chunk.hold_id is not None:
            await ledger.release(chunk.hold_id)
    batches = list(results.judge_batches)
    batches[index] = chunk.model_copy(update={"recorded": True})
    results = results.model_copy(
        update={"judge": _merge(results.judge, judged), "judge_batches": batches}
    )
    save_results(results, results_dir)
    return results


async def _finish_judge(
    results: RunResults,
    cases: Sequence[GoldCase],
    *,
    client: BatchClient,
    ledger: UsageLedger | None,
    results_dir: Path,
    sleep: Sleep,
    poll_interval: float,
) -> RunResults:
    for index, chunk in enumerate(results.judge_batches):
        if chunk.recorded:
            continue
        results = await _settle_judge_chunk(
            results,
            index,
            cases,
            client=client,
            ledger=ledger,
            results_dir=results_dir,
            sleep=sleep,
            poll_interval=poll_interval,
        )
    return results


async def judge_batch(
    results: RunResults,
    cases: Sequence[GoldCase],
    *,
    client: BatchClient,
    results_dir: Path,
    ledger: UsageLedger | None = None,
    chunks: Sequence[Sequence[str]] | None = None,
    model: str = JUDGE_MODEL,
    effort: Effort = "medium",
    sleep: Sleep = asyncio.sleep,
    poll_interval: float = POLL_INTERVAL_S,
) -> JudgedRun:
    """Judge every draft `judge_run` would, in batches at half price, planned and run like the
    drafts: chunks that each fit the cap, one after another, each held before it is created (its
    intent saved first), recorded and released, and stopped when the spend passes the estimate by
    half. The id is saved before polling and each chunk's verdicts once they are read."""
    if ledger is None:
        raise ValueError("a judge batch is live: it needs a usage ledger to hold its spend")
    items = judgeable(results, cases)
    ids = [slot.custom_id for _, slot, _ in items]
    _check_ids(ids)
    empty = JudgedRun(
        model=model,
        effort=effort,
        prompt_version=JUDGE_PROMPT_VERSION,
        prompt_sha256=judge_prompt_sha256(),
    )
    if not items:
        save_results(results.model_copy(update={"judge": empty}), results_dir)
        return empty
    requests = {
        slot.custom_id: judge_request_params(
            case, slot.note_index, draft, model=model, effort=effort
        )
        for case, slot, draft in items
    }
    fingerprints = {
        slot.custom_id: judge_fingerprint(case, slot.note_index, draft)
        for case, slot, draft in items
    }
    priced = price_judge_requests(requests, model, batch=True)
    expected = {p.custom_id: p.usd_expected for p in priced}
    worst = {p.custom_id: p.usd_worst for p in priced}
    if chunks is None:  # raises AiBudgetReached before anything is saved or sent
        whole = Estimate(
            len(priced),
            sum(expected.values(), Decimal(0)),
            sum(worst.values(), Decimal(0)),
            priced,
        )
        chunks = [list(c.custom_ids) for c in chunk_plan(whole, await ledger.cap_left())]
    plan = _plan(ids, chunks)
    # Every planned draft starts as a failure that says it was never sent; a verdict or a later
    # real failure replaces it, so a chunk that never runs can't drop out of the denominators.
    placeholder = _not_sent_judged(
        ids, "the run stopped before this draft's judge batch was created", empty
    )
    results = results.model_copy(update={"judge": placeholder})
    sent_expected = Decimal(0)
    stopped: str | None = None
    for position, group in enumerate(plan):
        if passed_the_estimate(_judge_billed(results.judge), sent_expected):
            stopped = STOPPED
        hold_id = None
        if stopped is None:
            try:
                hold_id = await ledger.hold(_sum_of(group, worst))
            except AiBudgetReached as err:
                stopped = f"stopped: {err}"
            except Exception as err:
                stopped = f"stopped: the usage ledger failed ({type(err).__name__})"
        if stopped is not None:
            rest = [cid for later in plan[position:] for cid in later]
            results = results.model_copy(
                update={"judge": _merge(results.judge, _not_sent_judged(rest, stopped, empty))}
            )
            save_results(results, results_dir)
            break
        intent = BatchChunk(
            custom_ids=group,
            hold_id=hold_id,
            request_sha256={cid: fingerprints[cid] for cid in group},
            usd_expected=_sum_of(group, expected),
            model=model,
            effort=effort,
            prompt_version=JUDGE_PROMPT_VERSION,
            prompt_sha256=judge_prompt_sha256(),
        )
        index = len(results.judge_batches)
        results = results.model_copy(update={"judge_batches": [*results.judge_batches, intent]})
        save_results(results, results_dir)  # the intent is on disk before the create
        try:
            batch_id = await client.create(
                [BatchRequest(custom_id=cid, params=requests[cid]) for cid in group]
            )
        except BaseException as err:
            reason = str(err) or type(err).__name__
            later = [cid for rest in plan[position + 1 :] for cid in rest]
            if _refused(err):
                if hold_id is not None:
                    await ledger.release(hold_id)
                batches = results.judge_batches[:index]
                lost = _not_sent_judged([*group, *later], reason, empty)
            else:
                batches = [
                    *results.judge_batches[:index],
                    intent.model_copy(update={"recorded": True}),
                ]
                lost = _merge(
                    _unknown_judged(intent),
                    _not_sent_judged(later, f"an earlier batch: {reason}", empty),
                )
            results = results.model_copy(
                update={"judge_batches": batches, "judge": _merge(results.judge, lost)}
            )
            save_results(results, results_dir)
            raise
        sent_expected += sum((expected[cid] for cid in group), Decimal(0))
        batches = list(results.judge_batches)
        batches[index] = intent.model_copy(update={"batch_id": batch_id})
        # Its drafts were sent: until the verdicts are read they say so, not "never created".
        waiting = _pending_judged(group, batch_id, empty)
        results = results.model_copy(
            update={"judge_batches": batches, "judge": _merge(results.judge, waiting)}
        )
        save_results(results, results_dir)  # the id is safe on disk before anything polls
        results = await _settle_judge_chunk(
            results,
            index,
            cases,
            client=client,
            ledger=ledger,
            results_dir=results_dir,
            sleep=sleep,
            poll_interval=poll_interval,
        )
    assert results.judge is not None  # noqa: S101 - at least one chunk was sent or refused
    return results.judge


async def resume(
    run_id: str,
    *,
    client: BatchClient,
    results_dir: Path,
    recordings_dir: Path,
    cases: Sequence[GoldCase],
    ledger: UsageLedger | None = None,
    retriever: GlossaryRetriever | None = None,
    sleep: Sleep = asyncio.sleep,
    poll_interval: float = POLL_INTERVAL_S,
    clock: Callable[[], datetime] = _now,
) -> RunResults:
    """Finish a saved run: every draft chunk, then any judge batch, that is not yet recorded.
    Give it the same cases, and the same retriever, as the run had. A chunk that is still only an
    intent is not retried: its drafts say their outcome is unknown and its hold stays."""
    results = load_results(results_dir / f"{run_id}.json")
    _need_ledger(results, ledger)
    if not all(b.recorded for b in results.batches):
        need_retriever(results.config, cases, retriever)
    results = _mark_unsent(results, cases)
    results = await _finish_drafts(
        results,
        cases,
        client=client,
        ledger=ledger,
        results_dir=results_dir,
        recordings_dir=recordings_dir,
        retriever=retriever,
        sleep=sleep,
        poll_interval=poll_interval,
        clock=clock,
    )
    return await _finish_judge(
        results,
        cases,
        client=client,
        ledger=ledger,
        results_dir=results_dir,
        sleep=sleep,
        poll_interval=poll_interval,
    )
