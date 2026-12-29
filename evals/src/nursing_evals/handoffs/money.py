"""What a live handoff run is expected to cost, and the money rules it runs under.

The estimate is made from the requests the run would send, at $0. The arms without tools send one
request, which is collected and never sent. The agents are priced on one reading of the case: the
shift's notes, then the other chart tools, then two word lookups, then the draft, with each turn's
whole prompt counted as a cache write, so it leans high.
"""

import json
from collections.abc import Callable, Sequence
from decimal import Decimal
from typing import Any, Final
from uuid import UUID

from nursing_core.agent.fakes import ScriptedAgentModel
from nursing_core.agent.tools import AGENT_TOOLS, ToolName
from nursing_core.clock import FixedClock, SystemClock
from nursing_core.domain.agent import AgentLimits, AgentRequest, AgentTurn, ToolCall
from nursing_core.domain.errors import AiBudgetReached, BilledError, DomainError
from nursing_core.domain.handoff import ModelHandoffDraft
from nursing_core.domain.notes import GenerationInfo
from nursing_core.ports import AgentModel
from nursing_core.providers.anthropic import MAX_OUTPUT_TOKENS
from nursing_core.providers.anthropic_agent import agent_request_params
from nursing_core.providers.pricing import cost_usd

from nursing_evals.cases import HandoffCase
from nursing_evals.handoffs.results import Arm, HandoffConfig, HandoffSlot
from nursing_evals.handoffs.runner import StoppedMidway, run_handoffs
from nursing_evals.money import (
    STOPPED,
    Estimate,
    NotSent,
    Priced,
    SpendCheck,
    UsageLedger,
    passed_the_estimate,
    text_tokens,
)
from nursing_evals.recordings import RecordingNotSaved

# The answer to expect of one whole handoff: an agent also writes its tool calls.
PACKED_ANSWER_TOKENS: Final = 2200
AGENT_ANSWER_TOKENS: Final = 3500
_AGENTS: Final = ("hand", "langgraph")
_LOOKED_UP: Final = ("NPO", "PRN")  # any two words of the glossary
# An outage or a bad key must not leave a hold behind for every handoff of the run.
_UNKNOWN_BILLS_STOP: Final = 3


def _turn(*asked: tuple[ToolName, dict[str, str]]) -> AgentTurn:
    """One scripted turn: these tool calls, or an empty draft when there are none."""
    calls = [
        ToolCall(id=f"estimate-{name.value}-{i}", name=name.value, arguments=dict(arguments))
        for i, (name, arguments) in enumerate(asked)
    ]
    draft = ModelHandoffDraft(situation=[], background=[], assessment=[], recommendation=[])
    return AgentTurn(
        blocks=[
            {"type": "tool_use", "id": c.id, "name": c.name, "input": c.arguments} for c in calls
        ]
        or [{"type": "text", "text": draft.model_dump_json()}],
        tool_calls=calls,
        output=None if calls else draft,
        generation=GenerationInfo(
            provider="fake",
            model="estimate",
            prompt_version="estimate",
            input_tokens=0,
            output_tokens=0,
            cost_usd=Decimal(0),
            latency_ms=0,
        ),
    )


def reading_turns() -> list[AgentTurn]:
    """How an agent is assumed to read a case: four turns, the last one the draft."""
    others = [n for n in AGENT_TOOLS if n not in (ToolName.SHIFT_NOTES, ToolName.LOOKUP_TERM)]
    return [
        _turn((ToolName.SHIFT_NOTES, {})),
        _turn(*((name, dict[str, str]()) for name in others)),
        _turn(*((ToolName.LOOKUP_TERM, {"term": term}) for term in _LOOKED_UP)),
        _turn(),
    ]


def _body_text(params: dict[str, Any]) -> str:
    """Everything of one request's body that is read as input."""
    return "".join(
        [
            *(block["text"] for block in params["system"]),
            json.dumps(params.get("tools", []), ensure_ascii=False),
            json.dumps(params["messages"], ensure_ascii=False),
            json.dumps(params["output_config"]["format"]["schema"], sort_keys=True),
        ]
    )


def price_handoff(
    config: HandoffConfig,
    requests: Sequence[AgentRequest],
    answer_tokens: int,
    written: set[str],
) -> Decimal:
    """One handoff's expected cost. `written` holds the prefixes the run has already cached: an
    arm without tools writes the system prompt and the glossary once a run and reads them after."""
    total = cost_usd(config.model, 0, answer_tokens)
    for request in requests:
        params = agent_request_params(request, model=config.model, effort=config.effort)
        tokens = text_tokens(_body_text(params), config.model)
        read = 0
        if config.arm not in _AGENTS:
            prefix = "".join(
                [block["text"] for block in params["system"]]
                + [
                    str(block["text"])
                    for block in request.messages[0].blocks
                    if "cache_control" in block
                ]
            )
            if prefix in written:
                read = min(text_tokens(prefix, config.model), tokens)
            written.add(prefix)
        total += cost_usd(
            config.model, 0, 0, cache_creation_tokens=tokens - read, cache_read_tokens=read
        )
    return total


def worst_case_usd(arm: Arm, model: str) -> Decimal:
    """The most one handoff can bill, which is what is held for it. A run's limits are checked
    before a call only, so an agent can bill up to them and then one more answer of the greatest
    length, over as long a history as the token limit allows, priced as a cache write (the dearest
    input). An arm without tools is that one call. Never less than a run's cost limit."""
    limits = AgentLimits()
    last = cost_usd(model, 0, MAX_OUTPUT_TOKENS, cache_creation_tokens=limits.max_tokens)
    before = Decimal(0)
    if arm in _AGENTS:
        # Whichever limit bites first: the cost, or the tokens at the price of an answer's.
        before = min(limits.max_cost_usd, cost_usd(model, 0, limits.max_tokens))
    return max(limits.max_cost_usd, before + last)


async def estimate_handoffs(
    config: HandoffConfig,
    cases: Sequence[HandoffCase],
    *,
    expected_output_tokens: int | None = None,
) -> Estimate:
    """Every handoff of the run, in the order it is sent: its expected cost and its worst case,
    which is also what is held for it. The requests come from the runner itself with scripted
    models, so nothing is sent."""
    agents = config.arm in _AGENTS
    default = AGENT_ANSWER_TOKENS if agents else PACKED_ANSWER_TOKENS
    answer_tokens = default if expected_output_tokens is None else expected_output_tokens
    models: list[tuple[HandoffSlot, ScriptedAgentModel]] = []

    def model_for(slot: HandoffSlot) -> ScriptedAgentModel:
        script = reading_turns() if agents else [NotSent("priced, not sent")]
        model = ScriptedAgentModel(script)
        models.append((slot, model))
        return model

    # A still clock, so the time limit can't cut the reading short.
    await run_handoffs(
        config,
        cases,
        model_for=model_for,
        clock=FixedClock(SystemClock().now()),
        git_commit=lambda: "estimate",
    )
    turns = len(reading_turns()) if agents else 1
    worst = worst_case_usd(config.arm, config.model)
    written: set[str] = set()
    items: list[Priced] = []
    for slot, model in models:
        if len(model.requests) != turns:
            msg = f"{slot.custom_id}: the requests to price could not be built"
            raise ValueError(msg)
        expected = price_handoff(config, model.requests, answer_tokens, written)
        items.append(Priced(slot.custom_id, expected, worst))
    return Estimate(
        calls=sum(len(model.requests) for _, model in models),
        usd_expected=sum((i.usd_expected for i in items), Decimal(0)),
        usd_worst=sum((i.usd_worst for i in items), Decimal(0)),
        items=tuple(items),
        expected_output_tokens=answer_tokens,
    )


def check_plan(got: Estimate, cap_left: Decimal) -> None:
    """Refuses a run in which some handoff's hold would not fit what the cap has left once the
    handoffs before it are paid (at their expected cost), so a run that can't finish never
    starts."""
    before = Decimal(0)
    for item in got.items:
        if before + item.usd_worst > cap_left:
            msg = (
                f"{item.custom_id}: its hold of ${item.usd_worst} does not fit the "
                f"${cap_left - before} the monthly cap leaves for it"
            )
            raise AiBudgetReached(msg)
        before += item.usd_expected


def describe_handoffs(config: HandoffConfig, got: Estimate) -> list[str]:
    """The estimate as lines to print."""
    lines = [
        f"arm: {config.arm} ({config.model}, effort {config.effort})",
        f"handoffs: {len(got.items)}",
        f"calls: {got.calls}",
        f"expected answer: {got.expected_output_tokens} tokens a handoff",
        f"expected: ${got.usd_expected:.4f}",
        f"worst case: ${got.usd_worst:.4f}",
        f"held before each handoff: ${max(i.usd_worst for i in got.items):.4f}",
    ]
    each = got.usd_expected / len(got.items)
    limit = AgentLimits().max_cost_usd
    if config.arm in _AGENTS and each > limit:
        lines.append(
            f"note: a handoff is expected to cost ${each:.4f}, above a run's ${limit:.4f} cost "
            "limit: most would be bought only to be stopped by it"
        )
    return lines


class CallFailed(Exception):
    """A call that ended with an error whose words are not ours to print or save."""


class HandoffBudget:
    """The money side of one live run.

    Before a handoff's first call its worst case is held against the cap. Every
    answered or billed turn is written to the usage table as it arrives. The hold is released when
    the handoff ends, unless a turn ended with no known bill (a timeout, an outage, a
    cancellation) or a bill could not be written: it may have cost money that no row holds, so the
    hold stays until it expires, as in the app. Nothing more is sent once the run has billed more
    than one and a half times its whole estimate, once the money or an answer can't be kept, or
    once three handoffs in a row have ended with no known bill.
    """

    def __init__(
        self,
        ledger: UsageLedger,
        got: Estimate,
        model_of: Callable[[HandoffSlot], AgentModel],
    ) -> None:
        self._ledger = ledger
        self._items = got.items
        self._expected = got.usd_expected
        self._model_of = model_of
        self._worst = {item.custom_id: item.usd_worst for item in got.items}
        self._hold: tuple[UUID, Decimal] | None = None
        self._kept = Decimal(0)  # what holds that were not released add up to
        self._silent = 0  # handoffs in a row that ended with no known bill
        self._unknown = 0  # turns of the handoff whose bill no usage row holds
        self.sent: set[str] = set()  # the handoffs a call was made for
        self.billed = Decimal(0)
        self.kept_holds = 0
        self.stopped: str | None = None  # why nothing more is sent

    def _stop(self, why: str) -> None:
        self.stopped = self.stopped or f"stopped: {why}"

    def _ledger_failed(self, err: Exception) -> None:
        # Its type only: a database's message can hold its address and password.
        self._stop(f"the usage ledger failed ({type(err).__name__})")

    def _refuse_if_stopped(self) -> None:
        if self.stopped is not None:
            raise NotSent(self.stopped)

    @property
    def held(self) -> Decimal:
        """What still counts against the cap for this run."""
        return self._kept + (self._hold[1] if self._hold is not None else Decimal(0))

    def model_for(self, slot: HandoffSlot) -> AgentModel:
        self._refuse_if_stopped()
        if passed_the_estimate(self.billed, self._expected):
            self.stopped = STOPPED
            raise NotSent(STOPPED)
        return _Held(self, self._model_of(slot), slot)

    async def turn(self, inner: AgentModel, slot: HandoffSlot, request: AgentRequest) -> AgentTurn:
        if self.stopped is not None and slot.custom_id in self.sent:
            why = self.stopped.removeprefix("stopped: ")
            raise StoppedMidway(f"stopped midway: {why}")
        self._refuse_if_stopped()
        if self._hold is None:
            await self._place_hold(self._worst[slot.custom_id])
        self.sent.add(slot.custom_id)
        self._unknown += 1
        try:
            turn = await inner.turn(request)
        except BilledError as err:
            if err.generation is not None:
                await self._record(err.generation)
            if isinstance(err, RecordingNotSaved):
                self._stop("an answer could not be saved")
            raise
        except AiBudgetReached as err:
            self._stop(str(err))  # the account's own limit: every later call would meet it
            raise
        except DomainError:
            raise
        except Exception as err:
            msg = f"the call stopped on {type(err).__name__}"
            raise CallFailed(msg) from None
        await self._record(turn.generation)
        return turn

    async def _place_hold(self, amount: Decimal) -> None:
        try:
            self._hold = (await self._ledger.hold(amount), amount)
        except AiBudgetReached as err:
            self._stop(str(err))
        except Exception as err:
            self._ledger_failed(err)
        self._refuse_if_stopped()

    async def _record(self, generation: GenerationInfo) -> None:
        self.billed += generation.cost_usd
        try:
            await self._ledger.record(generation)
        except Exception as err:
            self._ledger_failed(err)
        else:
            self._unknown -= 1

    async def handoff_ended(self, slot: HandoffSlot) -> None:
        """Never raises: that would lose the record of a handoff already paid for."""
        hold, self._hold = self._hold, None
        unknown, self._unknown = self._unknown, 0
        if hold is None:
            return
        hold_id, amount = hold
        if unknown:
            self.kept_holds += 1
            self._kept += amount
            self._silent += 1
            if self._silent >= _UNKNOWN_BILLS_STOP:
                self._stop(f"{self._silent} handoffs in a row ended with no known bill")
            return
        self._silent = 0
        try:
            await self._ledger.release(hold_id)
        except BaseException as err:
            self._kept += amount  # a Ctrl-C leaves the hold standing too
            if not isinstance(err, Exception):
                raise
            self._ledger_failed(err)

    def spend(self) -> SpendCheck:
        """The bill against the estimate of the handoffs that were sent."""
        expected = sum(
            (i.usd_expected for i in self._items if i.custom_id in self.sent), Decimal(0)
        )
        return SpendCheck("handoffs", self.billed, expected, self.stopped)


class _Held:
    """One handoff's model under the run's budget."""

    def __init__(self, budget: HandoffBudget, inner: AgentModel, slot: HandoffSlot) -> None:
        self._budget = budget
        self._inner = inner
        self._slot = slot

    async def turn(self, request: AgentRequest) -> AgentTurn:
        return await self._budget.turn(self._inner, self._slot, request)
