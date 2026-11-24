"""Batched runs at half price: a batch is two passes through the same pipeline.

Pass 1 runs the pipeline with a provider that only keeps each request and stops. The requests go
to the Message Batches API, each under its draft's custom id. Pass 2 runs the pipeline again with
a provider that answers each draft from its batch result, so a batched draft is built, checked and
recorded exactly as a synchronous one is. Results arrive in any order and are matched by custom id,
never by position.

The results file is saved with each batch's id right after the batch is created, before anything
polls, so a chat that dies loses nothing: `resume` finishes the chunks that are not yet recorded.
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
from pathlib import Path
from typing import Any, Final, Literal, Protocol, TypedDict, cast

import anthropic
from nursing_core.domain.errors import BilledError, ProviderUnavailable
from nursing_core.domain.model_output import DraftRequest, ProviderResult, request_payload
from nursing_core.domain.notes import GenerationInfo
from nursing_core.ports import GlossaryRetriever
from nursing_core.providers.anthropic import Effort, request_params, result_from_message

from nursing_evals.cases import GoldCase
from nursing_evals.judge.anthropic import JUDGE_MODEL, judge_from_message, judge_request_params
from nursing_evals.judge.models import JUDGE_PROMPT_VERSION, JudgedRun, JudgeFailure, JudgeResult
from nursing_evals.judge.port import judge_fingerprint, judge_prompt_sha256, judgeable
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
from nursing_evals.runner import _git_commit, _now, run  # pyright: ignore[reportPrivateUsage]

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
    `crash_on_status` stands in for a chat that dies while polling."""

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
            raise RuntimeError("the chat died while polling")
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


class AnthropicBatchClient:
    """The Batches API through the SDK. A failed call raises a plain ProviderUnavailable: the SDK's
    own message can echo what was sent."""

    def __init__(self, client: anthropic.AsyncAnthropic) -> None:
        self._client = client

    async def create(self, requests: Sequence[BatchRequest]) -> str:
        try:
            batch = await self._client.messages.batches.create(requests=cast("Any", list(requests)))
        except anthropic.APIError:
            raise ProviderUnavailable("the batch service call failed") from None
        return batch.id

    async def status(self, batch_id: str) -> BatchStatus:
        try:
            batch = await self._client.messages.batches.retrieve(batch_id)
        except anthropic.APIError:
            raise ProviderUnavailable("the batch service call failed") from None
        if batch.processing_status not in ("in_progress", "canceling", "ended"):
            raise ProviderUnavailable("the batch service gave a status that is not known")
        return batch.processing_status

    async def results(self, batch_id: str) -> dict[str, BatchAnswer]:
        found: dict[str, BatchAnswer] = {}
        try:
            decoder = await self._client.messages.batches.results(batch_id)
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


class _Collected(Exception):
    """Pass 1 stops each draft here, once its request is kept."""


class _NotThisChunk(Exception):
    """Pass 2 skips the drafts that belong to another chunk."""


class _Collector:
    def __init__(self) -> None:
        self.requests: dict[str, DraftRequest] = {}
        self.slots: dict[str, DraftSlot] = {}
        self.repeated: list[str] = []

    async def draft(self, slot: DraftSlot, request: DraftRequest) -> ProviderResult:
        if slot.custom_id in self.requests:
            self.repeated.append(slot.custom_id)
        self.requests[slot.custom_id] = request
        self.slots[slot.custom_id] = slot
        raise _Collected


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
            billed = _bill_draft(request, self._answers.get(cid), self._config)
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


def _bill_draft(
    request: DraftRequest, answer: BatchAnswer | None, config: RunConfig
) -> GenerationInfo | None:
    """What a succeeded answer cost, even when it can't be used; None when nothing was billed."""
    if not isinstance(answer, anthropic.types.Message):
        return None
    try:
        return result_from_message(
            request, answer, model=config.model, effort=config.effort, latency_ms=0, batch=True
        ).generation
    except BilledError as err:
        return err.generation
    except Exception:
        return None


def _not_sent(slot: DraftSlot, reason: str) -> DraftRecord:
    return DraftRecord(
        case_id=slot.case_id,
        note_index=slot.note_index,
        repeat=slot.repeat,
        failure=f"BatchNotSent: {reason}",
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
    records = [_not_sent(_slot_of(cid), reason) for cid in lost]
    return results.model_copy(update={"records": _ordered([*results.records, *records], cases)})


def _slot_of(custom_id: str) -> DraftSlot:
    head, note, repeat = custom_id.rsplit("-", 2)
    return DraftSlot(case_id=head, note_index=int(note[1:]), repeat=int(repeat[1:]))


def _need_retriever(
    config: RunConfig, cases: Sequence[GoldCase], retriever: GlossaryRetriever | None
) -> None:
    """A retrieved arm builds its requests with the retriever; without one the glossary would
    silently go missing and the requests would not be the ones that were sent."""
    if config.glossary != "retrieved" or retriever is not None:
        return
    chosen = [c for c in cases if not config.case_ids or c.id in config.case_ids]
    if any(c.glossary_fixture is None for c in chosen):
        msg = "a retrieved glossary arm needs its retriever, here and when it is resumed"
        raise ValueError(msg)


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
    return [r for r in again.records if _record_id(r) in mine]


async def _finish_drafts(
    results: RunResults,
    cases: Sequence[GoldCase],
    *,
    client: BatchClient,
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
        await _wait(client, chunk.batch_id, sleep, poll_interval)
        answers = await client.results(chunk.batch_id)
        fresh = await _record_chunk(results, chunk, answers, cases, retriever, recordings_dir)
        absent = [cid for cid in chunk.custom_ids if cid not in {_record_id(r) for r in fresh}]
        if absent:
            msg = f"these cases can't make the planned draft {absent[0]!r}: nothing was recorded"
            raise ValueError(msg)
        mine = set(chunk.custom_ids)
        kept = [r for r in results.records if _record_id(r) not in mine]
        batches = list(results.batches)
        batches[index] = chunk.model_copy(update={"recorded": True})
        results = results.model_copy(
            update={"records": _ordered([*kept, *fresh], cases), "batches": batches}
        )
        # EV5: the chunk's money hold is settled here, after its answers are recorded.
        save_results(results, results_dir)
    have = {_record_id(r) for r in results.records}
    complete = all(cid in have for cid in results.planned_ids)
    if results.finished_at is None and complete and all(b.recorded for b in results.batches):
        results = results.model_copy(update={"finished_at": clock()})
        save_results(results, results_dir)
    return results


async def run_batch(
    config: RunConfig,
    cases: Sequence[GoldCase],
    *,
    client: BatchClient,
    results_dir: Path,
    recordings_dir: Path,
    retriever: GlossaryRetriever | None = None,
    chunks: Sequence[Sequence[str]] | None = None,
    sleep: Sleep = asyncio.sleep,
    poll_interval: float = POLL_INTERVAL_S,
    clock: Callable[[], datetime] = _now,
    git_commit: Callable[[], str] = _git_commit,
) -> RunResults:
    """Draft every note of every case through one batch per chunk (one chunk of everything by
    default). The results file is saved after each batch is created, before any polling."""
    if not config.batch:
        msg = "run_batch needs a config with batch=True"
        raise ValueError(msg)
    _need_retriever(config, cases, retriever)
    collector = _Collector()
    first = await run(
        config, cases, provider=collector, retriever=retriever, clock=clock, git_commit=git_commit
    )
    if collector.repeated:
        msg = f"custom id {collector.repeated[0]!r} is used twice in one batch"
        raise ValueError(msg)
    ids = list(collector.requests)
    _check_ids(ids)
    plan = _plan(ids, chunks)
    # Drafts that failed before any request was made keep their failure; the rest wait for answers.
    results = first.model_copy(
        update={
            "records": [r for r in first.records if _record_id(r) not in collector.requests],
            "finished_at": None,
            "planned_ids": ids,
        }
    )
    save_results(results, results_dir)  # the plan is on disk before anything is created
    for position, group in enumerate(plan):
        try:
            # EV5: the chunk's money hold is placed here, before the batch is created.
            requests = [
                BatchRequest(
                    custom_id=cid,
                    params=request_params(
                        collector.requests[cid], model=config.model, effort=config.effort
                    ),
                )
                for cid in group
            ]
            batch_id = await client.create(requests)
        except Exception as err:
            # This chunk and every later one will never be sent: say so in a record per draft,
            # so none is dropped and the run can't look finished.
            reason = str(err) or type(err).__name__
            unsent = [
                _not_sent(collector.slots[cid], reason) for rest in plan[position:] for cid in rest
            ]
            results = results.model_copy(
                update={"records": _ordered([*results.records, *unsent], cases)}
            )
            save_results(results, results_dir)
            raise
        chunk = BatchChunk(
            batch_id=batch_id,
            custom_ids=group,
            request_sha256={cid: _digest(collector.requests[cid], config) for cid in group},
        )
        results = results.model_copy(update={"batches": [*results.batches, chunk]})
        save_results(results, results_dir)  # the id is safe on disk before anything polls
    return await _finish_drafts(
        results,
        cases,
        client=client,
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
    for case, slot, draft in judgeable(results, cases):
        cid = slot.custom_id
        if cid not in mine:
            continue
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
    return JudgedRun(
        model=model,
        effort=effort,
        prompt_version=chunk.prompt_version or JUDGE_PROMPT_VERSION,
        prompt_sha256=chunk.prompt_sha256 or judge_prompt_sha256(),  # as sent, not as read
        verdicts=verdicts,
        failures=failures,
    )


async def _finish_judge(
    results: RunResults,
    cases: Sequence[GoldCase],
    *,
    client: BatchClient,
    results_dir: Path,
    sleep: Sleep,
    poll_interval: float,
) -> RunResults:
    for index, chunk in enumerate(results.judge_batches):
        if chunk.recorded:
            continue
        await _wait(client, chunk.batch_id, sleep, poll_interval)
        judged = _judged(results, chunk, cases, await client.results(chunk.batch_id))
        batches = list(results.judge_batches)
        batches[index] = chunk.model_copy(update={"recorded": True})
        results = results.model_copy(update={"judge": judged, "judge_batches": batches})
        save_results(results, results_dir)
    return results


async def judge_batch(
    results: RunResults,
    cases: Sequence[GoldCase],
    *,
    client: BatchClient,
    results_dir: Path,
    model: str = JUDGE_MODEL,
    effort: Effort = "medium",
    sleep: Sleep = asyncio.sleep,
    poll_interval: float = POLL_INTERVAL_S,
) -> JudgedRun:
    """Judge every draft `judge_run` would, in one batch at half price. The batch id is saved in
    the results file before polling, and the judgement is saved there once it is read."""
    items = judgeable(results, cases)
    ids = [slot.custom_id for _, slot, _ in items]
    _check_ids(ids)
    if not items:
        empty = JudgedRun(
            model=model,
            effort=effort,
            prompt_version=JUDGE_PROMPT_VERSION,
            prompt_sha256=judge_prompt_sha256(),
        )
        save_results(results.model_copy(update={"judge": empty}), results_dir)
        return empty
    requests = [
        BatchRequest(
            custom_id=slot.custom_id,
            params=judge_request_params(case, slot.note_index, draft, model=model, effort=effort),
        )
        for case, slot, draft in items
    ]
    batch_id = await client.create(requests)
    chunk = BatchChunk(
        batch_id=batch_id,
        custom_ids=ids,
        request_sha256={
            slot.custom_id: judge_fingerprint(case, slot.note_index, draft)
            for case, slot, draft in items
        },
        model=model,
        effort=effort,
        prompt_version=JUDGE_PROMPT_VERSION,
        prompt_sha256=judge_prompt_sha256(),
    )
    pending = results.model_copy(update={"judge_batches": [*results.judge_batches, chunk]})
    save_results(pending, results_dir)
    done = await _finish_judge(
        pending,
        cases,
        client=client,
        results_dir=results_dir,
        sleep=sleep,
        poll_interval=poll_interval,
    )
    assert done.judge is not None  # noqa: S101 - the chunk was just made, so it was read
    return done.judge


async def resume(
    run_id: str,
    *,
    client: BatchClient,
    results_dir: Path,
    recordings_dir: Path,
    cases: Sequence[GoldCase],
    retriever: GlossaryRetriever | None = None,
    sleep: Sleep = asyncio.sleep,
    poll_interval: float = POLL_INTERVAL_S,
    clock: Callable[[], datetime] = _now,
) -> RunResults:
    """Finish a saved run: every draft chunk, then any judge batch, that is not yet recorded.
    Give it the same cases, and the same retriever, as the run had."""
    results = load_results(results_dir / f"{run_id}.json")
    if not all(b.recorded for b in results.batches):
        _need_retriever(results.config, cases, retriever)
    results = _mark_unsent(results, cases)
    results = await _finish_drafts(
        results,
        cases,
        client=client,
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
        results_dir=results_dir,
        sleep=sleep,
        poll_interval=poll_interval,
    )
