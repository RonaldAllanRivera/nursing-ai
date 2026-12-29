"""The handoff runner: drafts every case's handoff with one arm, the way the app's worker does it
(one redaction session, the real chart tools, core's check of every line), without a database.

A handoff that fails is a record with its reason, never a crash, so one bad answer can't lose a
run. Only a tool use that doesn't match its audit row ends the run: then the eval is wrong, not
the draft.
"""

from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import datetime
from typing import Any, Final

import anthropic
from nursing_agent_lg.graph import run_agent as run_langgraph
from nursing_core.agent.loop import add_generations, agent_opening, run_agent
from nursing_core.agent.toolbox import (
    ChartToolbox,
    _arguments_hash,  # pyright: ignore[reportPrivateUsage]  # one hash, so the check can't drift
)
from nursing_core.agent.tools import AGENT_TOOLS, ToolName, ToolSpec
from nursing_core.clock import SystemClock
from nursing_core.domain.agent import (
    AgentLimits,
    AgentRequest,
    AgentRun,
    AgentStop,
    AgentTurn,
    ToolOutcome,
)
from nursing_core.domain.audit import AuditEvent
from nursing_core.domain.errors import BilledError
from nursing_core.domain.facility import Locale
from nursing_core.domain.notes import GenerationInfo
from nursing_core.glossary.seed import load_glossary
from nursing_core.pipeline.handoff import check_handoff, run_packed
from nursing_core.pipeline.redact import RedactionSession
from nursing_core.pipeline.sources import SourcePack
from nursing_core.ports import AgentModel, Clock, Toolbox
from nursing_core.prompts import prompt_sha256
from nursing_core.storage.audit import MemoryAuditLog

from nursing_evals.cases import HandoffCase
from nursing_evals.handoffs.chart import CaseChart
from nursing_evals.handoffs.results import (
    HandoffConfig,
    HandoffRecord,
    HandoffResults,
    HandoffSlot,
    ToolUse,
    handoff_tools_sha256,
    make_handoff_run_id,
)
from nursing_evals.identifiers import all_strings, case_identifiers, identifier_hits
from nursing_evals.runner import (
    _git_commit,  # pyright: ignore[reportPrivateUsage]  # the same commit as a note run records
)

# What the app's worker packs: every agent tool but the word lookup, as the glossary goes whole.
PACKED_TOOLS: Final = tuple(name for name in AGENT_TOOLS if name is not ToolName.LOOKUP_TERM)


class StoppedMidway(Exception):
    """A handoff that was already being paid for when the run stopped. Its words are the whole
    failure, so it reads "stopped midway: ...", never as a handoff that was not sent."""


class RecordedStop(Exception):
    """A replay that ran out of recorded answers where the recorded handoff was stopped by its
    cost or time limit, which a replay, costing nothing and taking no time, would not reach."""

    def __init__(self, stop: AgentStop) -> None:
        super().__init__(stop.value)
        self.stop = stop


class _Watched:
    """The model of one handoff: keeps every request it was sent, every answer, and what the
    answered turns were billed."""

    def __init__(self, model: AgentModel) -> None:
        self._model = model
        self.sent: list[str] = []
        self.answered: list[str] = []
        self.generations: list[GenerationInfo] = []

    async def turn(self, request: AgentRequest) -> AgentTurn:
        self.sent += all_strings(request.model_dump(mode="json"))
        try:
            turn = await self._model.turn(request)
        except BilledError as err:
            if err.generation is not None:
                self.generations.append(err.generation)
            raise
        self.generations.append(turn.generation)
        self.answered += all_strings(turn.model_dump(mode="json", exclude={"generation"}))
        return turn

    @property
    def billed(self) -> GenerationInfo | None:
        total: GenerationInfo | None = None
        for one in self.generations:
            total = one if total is None else add_generations(total, one)
        return total


class _KeptArguments:
    """A toolbox that keeps the arguments of every call it answered, in the audit rows' order."""

    def __init__(self, toolbox: Toolbox) -> None:
        self._toolbox = toolbox
        self.arguments: list[dict[str, Any]] = []

    @property
    def specs(self) -> tuple[ToolSpec, ...]:
        return self._toolbox.specs

    async def call(self, name: str, arguments: Mapping[str, Any]) -> ToolOutcome:
        outcome = await self._toolbox.call(name, arguments)
        self.arguments.append(dict(arguments))
        return outcome


def _tool_uses(rows: Sequence[AuditEvent], arguments: Sequence[dict[str, Any]]) -> list[ToolUse]:
    """The audit log's tool calls, each with the arguments it was made with."""
    if len(rows) != len(arguments):
        msg = f"the audit log has {len(rows)} rows for {len(arguments)} tool calls"
        raise RuntimeError(msg)
    uses: list[ToolUse] = []
    for row, given in zip(rows, arguments, strict=True):
        if row.details["arguments_sha256"] != _arguments_hash(given):
            raise RuntimeError("an audit row's hash is not the hash of its call's arguments")
        uses.append(
            ToolUse(
                name=str(row.details["tool"]),
                arguments=given,
                outcome=str(row.details["outcome"]),
            )
        )
    return uses


async def _ask(
    config: HandoffConfig, model: AgentModel, toolbox: Toolbox, locale: Locale, clock: Clock
) -> AgentRun:
    limits, version = AgentLimits(), config.prompt_version
    if config.arm in ("notes", "packed"):
        # Both send the whole glossary, so the chart is the only difference between them.
        return await run_packed(
            model,
            toolbox,
            (ToolName.SHIFT_NOTES,) if config.arm == "notes" else PACKED_TOOLS,
            glossary=load_glossary(),
            locale=locale,
            prompt_version=version,
            limits=limits,
            clock=clock,
        )
    agent = run_agent if config.arm == "hand" else run_langgraph
    return await agent(
        model, toolbox, agent_opening(), prompt_version=version, limits=limits, clock=clock
    )


async def _handoff(
    config: HandoffConfig,
    case: HandoffCase,
    slot: HandoffSlot,
    model_for: Callable[[HandoffSlot], AgentModel],
    handoff_ended: Callable[[HandoffSlot], Awaitable[None]] | None,
    clock: Clock,
) -> HandoffRecord:
    chart = CaseChart(case)
    facility = chart.record.facility
    session = RedactionSession(chart.record.identity)  # one for the whole handoff
    audit = MemoryAuditLog(clock)
    toolbox = _KeptArguments(
        ChartToolbox(chart, audit, chart.caller, lambda _identity: session, clock, AGENT_TOOLS)
    )
    watched: _Watched | None = None
    failure = stop = draft = None
    try:
        watched = _Watched(model_for(slot))
        run = await _ask(config, watched, toolbox, facility.locale, clock)
        stop = run.stop
        if run.stop is not AgentStop.DONE or run.output is None:
            failure = f"stopped: {run.stop.value}"  # never a partial draft
        else:
            draft = check_handoff(
                run.output, SourcePack(run.docs), session, facility.units, facility.locale
            )
    except StoppedMidway as err:
        failure = str(err)
    except RecordedStop as err:
        stop = err.stop
        failure = f"stopped: {stop.value}"
    except Exception as err:
        failure = f"{type(err).__name__}: {err}"
    finally:
        if handoff_ended is not None:
            await handoff_ended(slot)
    identifiers = case_identifiers(case)
    sent, answered = ([], []) if watched is None else (watched.sent, watched.answered)
    return HandoffRecord(
        case_id=slot.case_id,
        repeat=slot.repeat,
        failure=failure,
        stop=stop,
        draft=draft,
        steps=0 if watched is None else len(watched.generations),
        tool_uses=_tool_uses(audit.events, toolbox.arguments),
        generation=None if watched is None else watched.billed,
        request_hits=identifier_hits(identifiers, "\n".join(sent)),
        output_hits=identifier_hits(identifiers, "\n".join(answered)),
    )


async def run_handoffs(
    config: HandoffConfig,
    cases: Sequence[HandoffCase],
    *,
    model_for: Callable[[HandoffSlot], AgentModel],
    handoff_ended: Callable[[HandoffSlot], Awaitable[None]] | None = None,
    handoff_saved: Callable[[HandoffResults], object] | None = None,
    clock: Clock | None = None,
    git_commit: Callable[[], str] = _git_commit,
    label: str | None = None,
) -> HandoffResults:
    """Draft every chosen case's handoff, `config.repeats` times each.

    `model_for` is asked for a new model as each handoff starts; if it raises, that handoff is not
    sent and its record holds the reason. `handoff_ended` is awaited after every handoff, failed
    or not; it must not raise, as that would end the run and lose that handoff's record.
    `handoff_saved` is then given the results so far, unfinished; if it raises, the run ends with
    its error and no other handoff starts.
    """
    clock = SystemClock() if clock is None else clock
    started = clock.now()
    run_id = make_handoff_run_id(config, started)
    prompt, tools, commit = (
        prompt_sha256(config.prompt_version),
        handoff_tools_sha256(),
        git_commit(),
    )
    records: list[HandoffRecord] = []

    def results(finished_at: datetime | None) -> HandoffResults:
        return HandoffResults(
            run_id=run_id,
            config=config,
            label=label,
            prompt_sha256=prompt,
            tools_sha256=tools,
            sdk_version=anthropic.__version__,
            git_commit=commit,
            started_at=started,
            finished_at=finished_at,
            records=records,
        )

    chosen = [c for c in cases if not config.case_ids or c.id in config.case_ids]
    for case in chosen:
        for repeat in range(1, config.repeats + 1):
            slot = HandoffSlot(case_id=case.id, repeat=repeat)
            records.append(await _handoff(config, case, slot, model_for, handoff_ended, clock))
            if handoff_saved is not None:
                handoff_saved(results(None))
    return results(clock.now())
