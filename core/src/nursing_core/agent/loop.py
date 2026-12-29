"""The agent loop, written by hand: ask the model, run the tools it asks for, answer, repeat.

No framework hides a step here. Messages are only ever added to, the model's blocks go back to
it exactly as they came, and a limit is checked before every call, so a run that stops at one has
no draft: half a handoff is never shown.
"""

from collections.abc import Iterable
from decimal import Decimal
from typing import Final

from nursing_core.agent.tools import ToolName
from nursing_core.domain.agent import (
    AgentLimits,
    AgentMessage,
    AgentRequest,
    AgentRun,
    AgentStop,
    SourceDoc,
    ToolCall,
    ToolError,
    ToolOutcome,
)
from nursing_core.domain.errors import InvalidModelOutput, NoteUnsendable
from nursing_core.domain.notes import GenerationInfo
from nursing_core.ports import AgentModel, Clock, Toolbox

AGENT_OPENING: Final = (
    "Write the handoff draft for this patient's shift. Read what you need with the tools first."
)


def agent_opening() -> AgentMessage:
    return AgentMessage(role="user", blocks=[{"type": "text", "text": AGENT_OPENING}])


def add_generations(first: GenerationInfo, second: GenerationInfo) -> GenerationInfo:
    """Two answers' usage as one: who answered comes from `first`, the amounts are summed."""
    return first.model_copy(
        update={
            "input_tokens": first.input_tokens + second.input_tokens,
            "output_tokens": first.output_tokens + second.output_tokens,
            "cache_read_tokens": first.cache_read_tokens + second.cache_read_tokens,
            "cache_creation_tokens": first.cache_creation_tokens + second.cache_creation_tokens,
            "cost_usd": first.cost_usd + second.cost_usd,
            "latency_ms": first.latency_ms + second.latency_ms,
        }
    )


def limit_reached(
    limits: AgentLimits, *, steps: int, tokens: int, cost_usd: Decimal, seconds: float
) -> AgentStop | None:
    """The first limit a run has reached, in the order steps, tokens, cost, time; else None.

    One rule for every run that asks a model, so the agent and the packed way stop alike.
    """
    if steps >= limits.max_steps:
        return AgentStop.STEP_CAP
    if tokens >= limits.max_tokens:
        return AgentStop.TOKEN_CAP
    if cost_usd >= limits.max_cost_usd:
        return AgentStop.COST_CAP
    if seconds >= limits.deadline_s:
        return AgentStop.DEADLINE
    return None


def collect_docs(docs: dict[str, SourceDoc], found: Iterable[SourceDoc]) -> None:
    """Adds documents to a run's, once each by id: the first one seen is kept."""
    for doc in found:
        docs.setdefault(doc.id, doc)


def result_block(call: ToolCall, outcome: ToolOutcome) -> dict[str, object]:
    """What the model reads for one call: the tool's answer, marked when it is a refusal."""
    return {
        "type": "tool_result",
        "tool_use_id": call.id,
        "content": outcome.text,
        "is_error": outcome.error is not None,
    }


async def run_agent(
    model: AgentModel,
    toolbox: Toolbox,
    opening: AgentMessage,
    *,
    prompt_version: str,
    limits: AgentLimits,
    clock: Clock,
) -> AgentRun:
    """Lets the model read the chart with the toolbox's tools until it writes the draft or the
    run reaches a limit.

    A tool that refuses is an error result the model reads and goes on from. The shift's notes
    that can't be sent are the exception: a draft is never written without them.
    """
    if any(spec.name is ToolName.LATEST_HANDOFF_DRAFT for spec in toolbox.specs):
        raise ValueError("the agent never reads an AI draft")  # P4-18
    tools = tuple(spec.name for spec in toolbox.specs)
    started = clock.now()
    messages: tuple[AgentMessage, ...] = (opening,)
    calls: list[ToolCall] = []
    docs: dict[str, SourceDoc] = {}
    total: GenerationInfo | None = None
    steps = 0

    while True:
        stop = limit_reached(
            limits,
            steps=steps,
            tokens=0 if total is None else total.input_tokens + total.output_tokens,
            cost_usd=Decimal(0) if total is None else total.cost_usd,
            seconds=(clock.now() - started).total_seconds(),
        )
        if stop is not None:
            if total is None:
                raise InvalidModelOutput("the run reached a limit before the model was asked")
            return AgentRun(
                stop=stop,
                output=None,
                steps=steps,
                tool_calls=calls,
                docs=list(docs.values()),
                generation=total,
            )
        turn = await model.turn(
            AgentRequest(prompt_version=prompt_version, messages=messages, tools=tools)
        )
        steps += 1
        total = turn.generation if total is None else add_generations(total, turn.generation)
        if turn.output is not None:
            return AgentRun(
                stop=AgentStop.DONE,
                output=turn.output,
                steps=steps,
                tool_calls=calls + turn.tool_calls,
                docs=list(docs.values()),
                generation=total,
            )
        results: list[dict[str, object]] = []
        for call in turn.tool_calls:
            calls.append(call)
            outcome = await toolbox.call(call.name, call.arguments)
            if call.name == ToolName.SHIFT_NOTES and outcome.error is ToolError.UNSENDABLE:
                raise NoteUnsendable("the shift's notes can't be sent")
            collect_docs(docs, outcome.docs)
            results.append(result_block(call, outcome))
        messages = (
            *messages,
            AgentMessage(role="assistant", blocks=turn.blocks),
            AgentMessage(role="user", blocks=results),
        )
