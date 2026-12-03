"""The runner: drafts every note of every gold case through the app's own pipeline.

A failed draft is a record with its failure, never a crash, so one bad answer can't lose a run.
The glossary arm is added to each request here, next to the provider, until the pipeline takes a
retriever itself.
"""

import re
import subprocess
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Final, Protocol, cast

import anthropic
from nursing_core.demo import DEMO_FACILITIES
from nursing_core.domain.errors import BilledError
from nursing_core.domain.facility import Locale, StoredFacility
from nursing_core.domain.glossary import (
    GlossaryContext,
    GlossaryEntry,
    GlossaryFile,
    GlossaryMatch,
    normal_form,
)
from nursing_core.domain.model_output import DraftRequest, ProviderResult, request_payload
from nursing_core.glossary.seed import load_glossary, load_glossary_unchecked
from nursing_core.pipeline.fdar import run_fdar_pipeline
from nursing_core.ports import GlossaryRetriever, LlmProvider
from nursing_core.prompts import prompt_sha256

from nursing_evals.cases import GoldCase, to_patient_record, to_rough_notes
from nursing_evals.results import (
    DraftRecord,
    DraftSlot,
    RunConfig,
    RunResults,
    make_run_id,
)

if TYPE_CHECKING:
    from nursing_evals.money import RunPlan, UsageLedger

FIXTURES_DIR: Final = Path(__file__).resolve().parents[2] / "fixtures"


class EvalProvider(Protocol):
    async def draft(self, slot: DraftSlot, request: DraftRequest) -> ProviderResult:
        """Like `LlmProvider.draft_fdar`, and told which draft it is for."""
        ...


class _Plain:
    def __init__(self, provider: LlmProvider) -> None:
        self._provider = provider

    async def draft(self, slot: DraftSlot, request: DraftRequest) -> ProviderResult:
        return await self._provider.draft_fdar(request)


def plain(provider: LlmProvider) -> EvalProvider:
    """A core provider as an eval provider: it ignores which draft it is for."""
    return _Plain(provider)


def facility_for(key: str) -> StoredFacility:
    profile = next(f for f in DEMO_FACILITIES if f.key == key)
    return StoredFacility(profile=profile, version=1)


def glossary_for(case: GoldCase) -> GlossaryFile:
    """The seed glossary, or the case's own file (a prompt-injection case's poisoned entry)."""
    if case.glossary_fixture is None:
        return load_glossary()
    return load_glossary_unchecked(FIXTURES_DIR / case.glossary_fixture)


def _context(entry: GlossaryEntry, locale: Locale) -> GlossaryContext | None:
    meanings = entry.meanings_for(locale)
    if not meanings:
        return None
    return GlossaryContext(
        term=entry.term,
        meanings=tuple(m.text for m in meanings),
        ambiguous=entry.is_ambiguous_for(locale),
    )


def _contexts(entries: Sequence[GlossaryEntry], locale: Locale) -> list[GlossaryContext]:
    return [c for e in entries if (c := _context(e, locale)) is not None]


class _FixtureRetriever:
    """Finds the fixture's entries whose term or a variant is written in the note, whole word."""

    def __init__(self, glossary: GlossaryFile) -> None:
        self._glossary = glossary

    async def retrieve(self, redacted_text: str, locale: Locale) -> list[GlossaryMatch]:
        text = redacted_text.casefold()
        matches: list[GlossaryMatch] = []
        for entry in self._glossary.terms:
            if not entry.meanings_for(locale):
                continue
            spans = tuple(
                (m.start(), m.end())
                for form in entry.forms
                for m in re.finditer(rf"(?<!\w){re.escape(normal_form(form))}(?!\w)", text)
            )
            if spans:
                matches.append(
                    GlossaryMatch(entry=entry, legs=frozenset({"exact"}), score=1.0, spans=spans)
                )
        return matches


class _Bound:
    """The provider one draft uses: adds the glossary arm, and keeps what it sent and got."""

    def __init__(
        self,
        provider: EvalProvider,
        slot: DraftSlot,
        arm: str,
        glossary: GlossaryFile | None,
        retriever: GlossaryRetriever | None,
    ) -> None:
        self._provider = provider
        self._slot = slot
        self._arm = arm
        self._glossary = glossary
        self._retriever = retriever
        self.request: DraftRequest | None = None
        self.result: ProviderResult | None = None

    async def _with_glossary(self, request: DraftRequest) -> DraftRequest:
        if self._arm == "whole" and self._glossary is not None:
            entries = _contexts(self._glossary.terms, request.locale)
            return request.model_copy(update={"glossary": entries, "glossary_whole": True})
        if self._arm == "retrieved" and self._retriever is not None:
            found = await self._retriever.retrieve(request.redacted_text, request.locale)
            # A hit only the vector search found never reaches the prompt.
            kept = [m.entry for m in found if m.legs & {"exact", "trigram"}]
            return request.model_copy(update={"glossary": _contexts(kept, request.locale)})
        return request

    async def draft_fdar(self, request: DraftRequest) -> ProviderResult:
        self.request = await self._with_glossary(request)
        self.result = await self._provider.draft(self._slot, self.request)
        return self.result


def _identifiers(case: GoldCase) -> list[str]:
    patient = case.patient
    names = [
        *patient.names_in_notes,
        patient.given_name,
        patient.family_name,
        *(r.name for r in patient.relatives),
        patient.record_number,
    ]
    return list(dict.fromkeys(names))


def _hits(identifiers: Sequence[str], text: str) -> list[str]:
    folded = text.casefold()
    return [
        name
        for name in identifiers
        if re.search(rf"(?<!\w){re.escape(name.casefold())}(?!\w)", folded)
    ]


def _strings(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for v in cast("dict[str, object]", value).values() for s in _strings(v)]
    if isinstance(value, list):
        return [s for v in cast("list[object]", value) for s in _strings(v)]
    return []


def _sent_text(request: DraftRequest) -> str:
    """Every string the request carries, decoded, one per line: a name after a line break or a
    tab still has a word edge before it."""
    return "\n".join(_strings(request_payload(request)))


def _output_text(result: ProviderResult) -> str:
    lines = [
        line
        for entry in result.output.entries
        for line in (entry.focus, *entry.data, *entry.action, *entry.response)
    ]
    return "\n".join(part for line in lines for part in (line.text, *line.source_quotes))


class Collected(Exception):
    """A collecting provider stops each draft here, once its request is kept."""


class Collector:
    """An eval provider that only keeps each request (by custom id) and stops the draft: running
    the pipeline with it shows what a run would send, without sending anything."""

    def __init__(self) -> None:
        self.requests: dict[str, DraftRequest] = {}
        self.slots: dict[str, DraftSlot] = {}
        self.repeated: list[str] = []

    async def draft(self, slot: DraftSlot, request: DraftRequest) -> ProviderResult:
        if slot.custom_id in self.requests:
            self.repeated.append(slot.custom_id)
        self.requests[slot.custom_id] = request
        self.slots[slot.custom_id] = slot
        raise Collected


def need_retriever(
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


def _now() -> datetime:
    return datetime.now(UTC)


def _git_commit() -> str:
    try:
        done = subprocess.run(
            ["git", "rev-parse", "HEAD"],  # noqa: S607
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
            cwd=Path(__file__).parent,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    return done.stdout.strip() or "unknown"


async def run(
    config: RunConfig,
    cases: Sequence[GoldCase],
    *,
    provider: EvalProvider,
    retriever: GlossaryRetriever | None = None,
    clock: Callable[[], datetime] = _now,
    git_commit: Callable[[], str] = _git_commit,
    ledger: "UsageLedger | None" = None,
    plan: "RunPlan | None" = None,
) -> RunResults:
    """Draft every note of every case. A synchronous live run (the `anthropic` provider, not a
    batch) must come with the usage ledger and the plan its estimate made: each chunk of the plan
    is held before it is sent and each billed answer is recorded as it arrives. A batch's own
    passes only build or read requests, so they need neither."""
    live = config.provider == "anthropic" and not config.batch
    if live and (ledger is None or plan is None):
        msg = "a live run needs a usage ledger and its plan, so its spend is held and recorded"
        raise ValueError(msg)
    if ledger is None or plan is None:
        return await _draft_all(config, cases, provider, retriever, clock, git_commit)
    held = ledger.held(provider, plan)
    try:
        results = await _draft_all(config, cases, held, retriever, clock, git_commit)
    except BaseException:
        await held.close()
        raise
    try:
        await held.close()
    except Exception as err:
        raise HoldNotReleased(results) from err  # the drafts and their costs go with it
    return results


class HoldNotReleased(Exception):
    """A synchronous live run drafted every note, but its last hold could not be let go (the hold
    expires on its own). It carries the run's results, so no billed answer is lost."""

    def __init__(self, results: RunResults) -> None:
        super().__init__("the run's last hold could not be released; it expires on its own")
        self.results = results


async def collect(
    config: RunConfig,
    cases: Sequence[GoldCase],
    retriever: GlossaryRetriever | None = None,
    *,
    clock: Callable[[], datetime] = _now,
    git_commit: Callable[[], str] = _git_commit,
) -> tuple[Collector, RunResults]:
    """Build every request the run would send, and send none: the pipeline runs with a provider
    that keeps each request and stops. Also gives the run's results so far (a draft that failed
    before it made a request keeps its failure)."""
    collector = Collector()
    first = await _draft_all(config, cases, collector, retriever, clock, git_commit)
    return collector, first


async def _draft_all(
    config: RunConfig,
    cases: Sequence[GoldCase],
    provider: EvalProvider,
    retriever: GlossaryRetriever | None,
    clock: Callable[[], datetime],
    git_commit: Callable[[], str],
) -> RunResults:
    started = clock()
    chosen = [c for c in cases if not config.case_ids or c.id in config.case_ids]
    records: list[DraftRecord] = []
    budget = config.latency_sample or None  # a timing sample: the first N slots, repeat 1 only
    for case in chosen:
        facility = facility_for(case.facility_key)
        patient = to_patient_record(case, facility)
        notes = to_rough_notes(case, facility)
        glossary = glossary_for(case) if config.glossary != "none" else None
        case_retriever = retriever
        if glossary is not None and case.glossary_fixture is not None:
            case_retriever = _FixtureRetriever(glossary)
        identifiers = _identifiers(case)
        for repeat in range(1, (1 if budget else config.repeats) + 1):
            for index, note in enumerate(notes):
                if budget is not None and len(records) >= budget:
                    break
                slot = DraftSlot(case_id=case.id, note_index=index, repeat=repeat)
                bound = _Bound(provider, slot, config.glossary, glossary, case_retriever)
                failure: str | None = None
                draft = None
                checklist = []
                generation = None
                try:
                    done = await run_fdar_pipeline(
                        note, patient, notes[:index], bound, config.prompt_version
                    )
                    draft, checklist, generation = done.draft, done.checklist, done.generation
                except Exception as err:
                    failure = f"{type(err).__name__}: {err}"
                    if isinstance(err, BilledError):
                        generation = err.generation
                    if generation is None and bound.result is not None:
                        # The provider answered and billed; the pipeline then rejected the draft.
                        generation = bound.result.generation
                records.append(
                    DraftRecord(
                        case_id=case.id,
                        note_index=index,
                        repeat=repeat,
                        failure=failure,
                        draft=draft,
                        checklist=checklist,
                        generation=generation,
                        request_hits=_hits(identifiers, _sent_text(bound.request))
                        if bound.request
                        else [],
                        output_hits=_hits(identifiers, _output_text(bound.result))
                        if bound.result
                        else [],
                    )
                )
    return RunResults(
        run_id=make_run_id(config, started),
        config=config,
        prompt_sha256=prompt_sha256(config.prompt_version),
        sdk_version=anthropic.__version__,
        git_commit=git_commit(),
        started_at=started,
        finished_at=clock(),
        records=records,
    )
