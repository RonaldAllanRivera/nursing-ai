"""The agent of `nursing_core.agent.loop`, built as a LangGraph graph.

Same requests, tool calls, limits and errors, so comparing the two shows only what the framework
adds: here, a checkpoint after each node, from which a failed run can be resumed.

The graph has two nodes. `agent` checks the limits and asks the model once; `tools` runs that
turn's calls, one after another, and answers them. A checkpoint is made between nodes, not
inside one, so a tool that raises is resumed by running its whole turn's calls again.

The state holds only dicts, lists and plain values, so the checkpoint's serializer never has to
rebuild a class of ours.
"""

from datetime import datetime
from decimal import Decimal
from typing import Any, NamedTuple, TypedDict, cast
from uuid import uuid4

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.graph import (  # pyright: ignore[reportMissingTypeStubs]  # typed, but unfound
    END,
    START,
    StateGraph,
)
from nursing_core.agent.loop import (
    _result_block,  # pyright: ignore[reportPrivateUsage]  # one wording for both agents' replies
    add_generations,
    collect_docs,
    limit_reached,
)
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
)
from nursing_core.domain.errors import InvalidModelOutput, NoteUnsendable
from nursing_core.domain.handoff import ModelHandoffDraft
from nursing_core.domain.notes import GenerationInfo
from nursing_core.ports import AgentModel, Clock, Toolbox


class Start(NamedTuple):
    """What a new run begins with. A resumed run has all of it in its checkpoint."""

    opening: AgentMessage
    prompt_version: str
    limits: AgentLimits


class _State(TypedDict):
    prompt_version: str
    tools: list[str]
    limits: dict[str, Any]
    started: datetime  # the first start, so a resumed run's deadline keeps counting from it
    messages: list[dict[str, Any]]
    turn: dict[str, Any] | None  # the model's blocks and calls, until the tools answer them
    calls: list[dict[str, Any]]
    docs: dict[str, dict[str, Any]]
    generation: dict[str, Any] | None
    steps: int
    output: dict[str, Any] | None
    stop: str | None


def memory_checkpointer() -> InMemorySaver:
    """Checkpoints kept in memory, read back with LangGraph's safe types only."""
    return InMemorySaver(serde=JsonPlusSerializer(allowed_msgpack_modules=None))


def _build(
    model: AgentModel, toolbox: Toolbox, clock: Clock, checkpointer: BaseCheckpointSaver[str]
):
    async def agent(state: _State) -> dict[str, object]:
        limits = AgentLimits.model_validate(state["limits"])
        saved = state["generation"]
        total = None if saved is None else GenerationInfo.model_validate(saved)
        stop = limit_reached(
            limits,
            steps=state["steps"],
            tokens=0 if total is None else total.input_tokens + total.output_tokens,
            cost_usd=Decimal(0) if total is None else total.cost_usd,
            seconds=(clock.now() - state["started"]).total_seconds(),
        )
        if stop is not None:
            if total is None:
                raise InvalidModelOutput("the run reached a limit before the model was asked")
            return {"stop": stop.value}
        turn = await model.turn(
            AgentRequest(
                prompt_version=state["prompt_version"],
                messages=tuple(AgentMessage.model_validate(m) for m in state["messages"]),
                tools=tuple(ToolName(name) for name in state["tools"]),
            )
        )
        total = turn.generation if total is None else add_generations(total, turn.generation)
        asked = [call.model_dump() for call in turn.tool_calls]
        update: dict[str, object] = {
            "steps": state["steps"] + 1,
            "generation": total.model_dump(),
        }
        if turn.output is not None:
            update["stop"] = AgentStop.DONE.value
            update["output"] = turn.output.model_dump()
            update["calls"] = state["calls"] + asked
        else:
            update["turn"] = {"blocks": turn.blocks, "calls": asked}
        return update

    async def tools(state: _State) -> dict[str, object]:
        turn = state["turn"]
        assert turn is not None  # noqa: S101 - this node only follows a turn that asked for tools
        calls = list(state["calls"])
        docs = {key: SourceDoc.model_validate(doc) for key, doc in state["docs"].items()}
        results: list[dict[str, object]] = []
        for asked in turn["calls"]:
            call = ToolCall.model_validate(asked)
            calls.append(asked)
            outcome = await toolbox.call(call.name, call.arguments)
            if call.name == ToolName.SHIFT_NOTES and outcome.error is ToolError.UNSENDABLE:
                raise NoteUnsendable("the shift's notes can't be sent")
            collect_docs(docs, outcome.docs)
            results.append(_result_block(call, outcome))
        replies = (
            AgentMessage(role="assistant", blocks=turn["blocks"]),
            AgentMessage(role="user", blocks=results),
        )
        return {
            "messages": state["messages"] + [reply.model_dump() for reply in replies],
            "turn": None,
            "calls": calls,
            "docs": {key: doc.model_dump() for key, doc in docs.items()},
        }

    def after_agent(state: _State) -> str:
        return "tools" if state["stop"] is None else END

    graph = StateGraph(_State)
    # LangGraph's own signatures leave some generics open, so strict mode can't name these types.
    graph.add_node("agent", agent)  # pyright: ignore[reportUnknownMemberType]
    graph.add_node("tools", tools)  # pyright: ignore[reportUnknownMemberType]
    graph.add_edge(START, "agent")
    graph.add_conditional_edges("agent", after_agent, ["tools", END])
    graph.add_edge("tools", "agent")
    return graph.compile(checkpointer=checkpointer)  # pyright: ignore[reportUnknownMemberType]  # ditto


async def run_thread(
    model: AgentModel,
    toolbox: Toolbox,
    start: Start | None,
    *,
    clock: Clock,
    checkpointer: BaseCheckpointSaver[str],
    thread_id: str,
) -> AgentRun:
    """`run_agent` on a thread you keep: after an error, call it again with no `start` to go on
    from the last checkpoint."""
    if any(spec.name is ToolName.LATEST_HANDOFF_DRAFT for spec in toolbox.specs):
        raise ValueError("the agent never reads an AI draft")
    graph = _build(model, toolbox, clock, checkpointer)
    config: RunnableConfig = {"configurable": {"thread_id": thread_id}}
    first: _State | None = None
    if start is None:
        saved = (await graph.aget_state(config)).values
        if not saved:
            raise ValueError("no checkpoint to resume for this thread")
        limits = AgentLimits.model_validate(saved["limits"])
    else:
        limits = start.limits
        first = _State(
            prompt_version=start.prompt_version,
            tools=[spec.name.value for spec in toolbox.specs],
            limits=limits.model_dump(),
            started=clock.now(),
            messages=[start.opening.model_dump()],
            turn=None,
            calls=[],
            docs={},
            generation=None,
            steps=0,
            output=None,
            stop=None,
        )
    # Two nodes a step, one more `agent` to see the step cap, one for LangGraph to see the end.
    # Only a backstop: the limits end a run first.
    config["recursion_limit"] = 2 * limits.max_steps + 2
    end = cast(_State, await graph.ainvoke(first, config))  # pyright: ignore[reportUnknownMemberType]
    output = end["output"]
    return AgentRun(
        stop=AgentStop(end["stop"]),
        output=None if output is None else ModelHandoffDraft.model_validate(output),
        steps=end["steps"],
        tool_calls=[ToolCall.model_validate(call) for call in end["calls"]],
        docs=[SourceDoc.model_validate(doc) for doc in end["docs"].values()],
        generation=GenerationInfo.model_validate(end["generation"]),
    )


async def run_agent(
    model: AgentModel,
    toolbox: Toolbox,
    opening: AgentMessage,
    *,
    prompt_version: str,
    limits: AgentLimits,
    clock: Clock,
) -> AgentRun:
    """`nursing_core.agent.loop.run_agent`, run as a graph with a checkpoint of its own that is
    dropped when it returns."""
    return await run_thread(
        model,
        toolbox,
        Start(opening, prompt_version, limits),
        clock=clock,
        checkpointer=memory_checkpointer(),
        thread_id=str(uuid4()),
    )
