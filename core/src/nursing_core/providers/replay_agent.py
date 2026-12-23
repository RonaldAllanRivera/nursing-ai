"""Replay of recorded agent turns, so the demo, tests and evals show real handoffs at no cost.

A recording is one JSON file named by the SHA-256 of the request and the model's name, holding
the request and the turn. Thinking blocks are left out of the key, the stored request and the
stored turn: they carry the model's signed reasoning, which a recording has no use for, and a
replay's request may or may not hold them.
"""

import hashlib
import json
from decimal import Decimal
from pathlib import Path
from typing import Any, Final

from nursing_core.domain.agent import AgentRequest, AgentTurn
from nursing_core.domain.errors import ReplayMissing
from nursing_core.ports import AgentModel
from nursing_core.providers.replay import RECORDINGS_DIR

# A subfolder, so the FDAR recordings stay apart.
AGENT_RECORDINGS_DIR: Final = RECORDINGS_DIR / "handoff"
_THINKING: Final = frozenset({"thinking", "redacted_thinking"})


def _without_thinking(blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [block for block in blocks if block.get("type") not in _THINKING]


def _request_payload(request: AgentRequest) -> dict[str, Any]:
    payload = request.model_dump(mode="json")
    for message in payload["messages"]:
        message["blocks"] = _without_thinking(message["blocks"])
    return payload


def _turn_payload(turn: AgentTurn) -> dict[str, Any]:
    payload = turn.model_dump(mode="json")
    payload["blocks"] = _without_thinking(payload["blocks"])
    return payload


def agent_replay_key(request: AgentRequest, model: str) -> str:
    payload = {"request": _request_payload(request), "model": model}
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


class ReplayAgentModel:
    def __init__(self, recordings: Path, model: str) -> None:
        self.recordings = recordings
        self.model = model

    async def turn(self, request: AgentRequest) -> AgentTurn:
        path = self.recordings / f"{agent_replay_key(request, self.model)}.json"
        if not path.is_file():
            raise ReplayMissing("no recording matches this request")
        stored = json.loads(path.read_text(encoding="utf-8"))
        if stored["request"] != _request_payload(request):
            raise ReplayMissing("the recording belongs to a different request")
        recorded = AgentTurn.model_validate(stored["turn"])
        generation = recorded.generation.model_copy(
            update={"provider": "replay", "cost_usd": Decimal(0), "latency_ms": 0}
        )
        return recorded.model_copy(update={"generation": generation})


def save_agent_recording(request: AgentRequest, turn: AgentTurn, out_dir: Path, model: str) -> Path:
    """Saves a turn under the model the request asked for, which is the model replay looks up
    (the model that answered can be a longer snapshot name)."""
    path = out_dir / f"{agent_replay_key(request, model)}.json"
    document = {"request": _request_payload(request), "turn": _turn_payload(turn)}
    text = json.dumps(document, sort_keys=True, indent=2, ensure_ascii=False) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


class RecordingAgentModel:
    """Wraps a live model for the recording run: each turn is saved, then returned unchanged (a
    live run keeps its thinking blocks; the recording doesn't)."""

    def __init__(self, inner: AgentModel, out_dir: Path, model: str) -> None:
        self._inner = inner
        self._out_dir = out_dir
        self._model = model

    async def turn(self, request: AgentRequest) -> AgentTurn:
        turn = await self._inner.turn(request)
        save_agent_recording(request, turn, self._out_dir, self._model)
        return turn
