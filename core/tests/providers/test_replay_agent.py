"""Replay of recorded agent turns: the same request gets the same turn at no cost."""

import glob
import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from nursing_core.agent.fakes import FakeToolbox, ScriptedAgentModel
from nursing_core.agent.loop import agent_opening, run_agent
from nursing_core.agent.tools import AGENT_TOOLS, ToolName
from nursing_core.clock import FixedClock
from nursing_core.domain.agent import (
    AgentLimits,
    AgentMessage,
    AgentRequest,
    AgentRun,
    AgentTurn,
    SourceDoc,
    ToolCall,
    ToolOutcome,
)
from nursing_core.domain.errors import ReplayMissing
from nursing_core.domain.handoff import ModelHandoffDraft, ModelHandoffLine, ModelSourceQuote
from nursing_core.domain.notes import GenerationInfo
from nursing_core.ports import AgentModel
from nursing_core.prompts import HANDOFF_PROMPT_VERSION
from nursing_core.providers.replay import RECORDINGS_DIR
from nursing_core.providers.replay_agent import (
    AGENT_RECORDINGS_DIR,
    RecordingAgentModel,
    ReplayAgentModel,
    agent_replay_key,
    save_agent_recording,
)

MODEL = "claude-haiku-5-5"
THINKING = {"type": "thinking", "thinking": "plan", "signature": "sig-abc=="}
REDACTED = {"type": "redacted_thinking", "data": "opaque"}
TOOL_USE: dict[str, Any] = {"type": "tool_use", "id": "toolu_1", "name": "shift_notes", "input": {}}
FIRST = AgentMessage(role="user", blocks=[{"type": "text", "text": "Bed 4"}])


def _generation(model: str = "claude-haiku-5-5-20260101") -> GenerationInfo:
    return GenerationInfo(
        provider="anthropic",
        model=model,
        prompt_version=HANDOFF_PROMPT_VERSION,
        input_tokens=500,
        output_tokens=40,
        cost_usd=Decimal("0.0012"),
        latency_ms=900,
        effort="medium",
        cache_read_tokens=400,
    )


def _request(*extra: AgentMessage) -> AgentRequest:
    return AgentRequest(
        prompt_version=HANDOFF_PROMPT_VERSION, messages=(FIRST, *extra), tools=AGENT_TOOLS
    )


def _tool_turn() -> AgentTurn:
    return AgentTurn(
        blocks=[THINKING, TOOL_USE],
        tool_calls=[ToolCall(id="toolu_1", name="shift_notes", arguments={})],
        output=None,
        generation=_generation(),
    )


def _draft_turn() -> AgentTurn:
    line = ModelHandoffLine(
        text="Pain 6/10",
        sources=[ModelSourceQuote(source_id="n1", quote="pain 6/10")],
        own_wording=False,
    )
    output = ModelHandoffDraft(situation=[line], background=[], assessment=[], recommendation=[])
    return AgentTurn(
        blocks=[{"type": "text", "text": output.model_dump_json()}],
        tool_calls=[],
        output=output,
        generation=_generation(),
    )


def _second_request(turn: AgentTurn) -> AgentRequest:
    return _request(
        AgentMessage(role="assistant", blocks=turn.blocks),
        AgentMessage(
            role="user", blocks=[{"type": "tool_result", "tool_use_id": "toolu_1", "content": "x"}]
        ),
    )


def test_recordings_live_in_a_handoff_subfolder() -> None:
    assert AGENT_RECORDINGS_DIR == RECORDINGS_DIR / "handoff"


def test_replay_key_ignores_thinking_blocks() -> None:
    plain = _request(AgentMessage(role="assistant", blocks=[TOOL_USE]))
    thought = _request(AgentMessage(role="assistant", blocks=[THINKING, REDACTED, TOOL_USE]))
    other = _request(AgentMessage(role="assistant", blocks=[{**TOOL_USE, "id": "toolu_9"}]))
    assert agent_replay_key(plain, MODEL) == agent_replay_key(thought, MODEL)
    assert agent_replay_key(plain, MODEL) != agent_replay_key(other, MODEL)
    assert agent_replay_key(plain, MODEL) != agent_replay_key(plain, "claude-opus-5-5")


@pytest.mark.asyncio
async def test_a_changed_tool_answer_misses_the_recording(tmp_path: Path) -> None:
    turn = _tool_turn()
    save_agent_recording(_second_request(turn), _draft_turn(), tmp_path, MODEL)
    replay = ReplayAgentModel(tmp_path, MODEL)
    assert (await replay.turn(_second_request(turn))).output is not None
    changed = _request(
        AgentMessage(role="assistant", blocks=turn.blocks),
        AgentMessage(
            role="user",
            blocks=[{"type": "tool_result", "tool_use_id": "toolu_1", "content": "different"}],
        ),
    )
    with pytest.raises(ReplayMissing, match="no recording matches"):
        await replay.turn(changed)


@pytest.mark.asyncio
async def test_a_recording_for_a_different_request_is_refused(tmp_path: Path) -> None:
    request = _request()
    path = save_agent_recording(request, _draft_turn(), tmp_path, MODEL)
    document = json.loads(path.read_text(encoding="utf-8"))
    document["request"]["prompt_version"] = "handoff-v0"
    path.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(ReplayMissing, match="different request"):
        await ReplayAgentModel(tmp_path, MODEL).turn(request)


@pytest.mark.asyncio
async def test_replay_costs_nothing_and_says_so(tmp_path: Path) -> None:
    save_agent_recording(_request(), _draft_turn(), tmp_path, MODEL)
    replay: AgentModel = ReplayAgentModel(tmp_path, MODEL)
    turn = await replay.turn(_request())
    assert turn.output == _draft_turn().output
    assert turn.generation.provider == "replay"
    assert turn.generation.cost_usd == Decimal(0)
    assert turn.generation.latency_ms == 0
    assert turn.generation.input_tokens == 500
    assert turn.generation.model == "claude-haiku-5-5-20260101"


@pytest.mark.asyncio
async def test_a_stored_recording_holds_no_thinking_block(tmp_path: Path) -> None:
    request = _request(AgentMessage(role="assistant", blocks=[THINKING, TOOL_USE]))
    path = save_agent_recording(request, _tool_turn(), tmp_path, MODEL)
    text = path.read_text(encoding="utf-8")
    assert "sig-abc" not in text
    assert "thinking" not in text
    assert text.endswith("\n")
    document = json.loads(text)
    assert document["turn"]["blocks"] == [TOOL_USE]
    assert path.name == f"{agent_replay_key(request, MODEL)}.json"
    # A live request with thinking blocks finds the same recording.
    replayed = await ReplayAgentModel(tmp_path, MODEL).turn(request)
    assert replayed.blocks == [TOOL_USE]
    assert replayed.tool_calls == _tool_turn().tool_calls


@pytest.mark.asyncio
async def test_the_recording_model_saves_and_returns_the_inner_turn(tmp_path: Path) -> None:
    inner = ScriptedAgentModel([_tool_turn()])
    recording: AgentModel = RecordingAgentModel(inner, tmp_path, MODEL)
    turn = await recording.turn(_request())
    assert turn == _tool_turn()
    assert THINKING in turn.blocks  # the live run keeps its thinking blocks
    assert (tmp_path / f"{agent_replay_key(_request(), MODEL)}.json").is_file()


@pytest.mark.asyncio
async def test_a_recorded_two_turn_run_replays_to_the_same_turns(tmp_path: Path) -> None:
    first, last = _tool_turn(), _draft_turn()
    recording = RecordingAgentModel(ScriptedAgentModel([first, last]), tmp_path, MODEL)
    request_one = _request()
    request_two = _second_request(first)
    live = [await recording.turn(request_one), await recording.turn(request_two)]

    replay = ReplayAgentModel(tmp_path, MODEL)
    replayed = [await replay.turn(request_one), await replay.turn(request_two)]

    for got, want in zip(replayed, live, strict=True):
        assert got.tool_calls == want.tool_calls
        assert got.output == want.output
        assert got.generation.provider == "replay"
    assert replayed[0].blocks == [TOOL_USE]  # the recording kept no thinking


@pytest.mark.asyncio
async def test_a_recorded_agent_run_replays_through_the_loop_for_nothing(tmp_path: Path) -> None:
    """The whole loop, not turn by turn: the live run is recorded, and the same run again, with
    the thinking blocks gone from the recordings, gives the same draft at no cost."""
    thinking = {"type": "thinking", "thinking": "plan", "signature": "sig=="}
    text = {"type": "text", "text": "reading", "citations": None}
    lookup = {"type": "tool_use", "id": "toolu_2", "name": "lookup_term", "input": {"term": "MS"}}
    first = AgentTurn(
        blocks=[thinking, text, TOOL_USE, lookup],
        tool_calls=[
            ToolCall(id="toolu_1", name="shift_notes", arguments={}),
            ToolCall(id="toolu_2", name="lookup_term", arguments={"term": "MS"}),
        ],
        output=None,
        generation=_generation(),
    )
    answer = ModelHandoffDraft(
        situation=[
            ModelHandoffLine(
                text="Awake",
                sources=[ModelSourceQuote(source_id="n1", quote="Awake")],
                own_wording=False,
            )
        ],
        background=[],
        assessment=[],
        recommendation=[],
    )
    last = AgentTurn(
        blocks=[
            {"type": "thinking", "thinking": "done", "signature": "sig2=="},
            {"type": "text", "text": answer.model_dump_json()},
        ],
        tool_calls=[],
        output=answer,
        generation=_generation(),
    )

    def toolbox() -> FakeToolbox:
        return FakeToolbox(
            {
                ToolName.SHIFT_NOTES: ToolOutcome(
                    "<n1>Awake</n1>",
                    docs=(SourceDoc(id="n1", kind="note", title="n1", text="Awake"),),
                ),
                ToolName.LOOKUP_TERM: ToolOutcome("MS: morphine"),
            }
        )

    async def run(model: AgentModel) -> AgentRun:
        return await run_agent(
            model,
            toolbox(),
            agent_opening(),
            prompt_version=HANDOFF_PROMPT_VERSION,
            limits=AgentLimits(),
            clock=FixedClock(datetime(2026, 12, 1, tzinfo=UTC)),
        )

    live = await run(RecordingAgentModel(ScriptedAgentModel([first, last]), tmp_path, MODEL))
    assert len(glob.glob(str(tmp_path / "*.json"))) == 2  # one recording per turn
    replayed = await run(ReplayAgentModel(tmp_path, MODEL))

    assert replayed.output == live.output == answer
    assert [call.id for call in replayed.tool_calls] == ["toolu_1", "toolu_2"]
    assert replayed.steps == live.steps == 2
    assert replayed.generation.cost_usd == Decimal(0)
    assert live.generation.cost_usd == Decimal("0.0024")
