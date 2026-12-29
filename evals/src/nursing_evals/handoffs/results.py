"""A handoff run's settings, one record per handoff, and the file they are saved in."""

import hashlib
import json
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Any, Final, Literal, Self

from nursing_core.agent.tools import AGENT_TOOLS
from nursing_core.domain import DomainModel
from nursing_core.domain.agent import AgentStop
from nursing_core.domain.handoff import HandoffDraft
from nursing_core.domain.notes import GenerationInfo
from nursing_core.prompts import HANDOFF_PROMPT_VERSION, load_prompt
from nursing_core.providers.anthropic import Effort
from nursing_core.providers.anthropic_agent import handoff_output_schema, tool_definitions
from pydantic import AwareDatetime, Field, model_validator

from nursing_evals.recordings import BILLED_FAILURES
from nursing_evals.results import file_safe_id, write_run_file

HANDOFF_RESULTS_DIR: Final = Path(__file__).resolve().parents[3] / "handoff_results"

Arm = Literal["notes", "packed", "hand", "langgraph"]


class HandoffConfig(DomainModel):
    provider: Literal["scripted", "replay", "anthropic"]
    arm: Arm
    model: str = "claude-haiku-5-5"
    effort: Effort = "medium"
    prompt_version: str = HANDOFF_PROMPT_VERSION
    repeats: int = Field(default=1, ge=1, le=5)
    case_ids: tuple[str, ...] = ()  # none named: every case

    @model_validator(mode="after")
    def _a_known_prompt(self) -> Self:
        try:
            load_prompt(self.prompt_version)
        except ValueError:
            msg = f"unknown prompt version {self.prompt_version!r}"
            raise ValueError(msg) from None
        return self


class HandoffSlot(DomainModel):
    """One handoff of one case in one repeat."""

    case_id: str
    repeat: int = Field(ge=1)  # 1-based

    @property
    def custom_id(self) -> str:
        return f"{self.case_id}-r{self.repeat}"


class ToolUse(DomainModel):
    name: str  # as the audit row has it: "unknown" for a name that is no tool
    arguments: dict[str, Any]
    outcome: str  # "ok", or why the tool refused


class HandoffRecord(HandoffSlot):
    failure: str | None
    stop: AgentStop | None  # None: the run ended with an error
    draft: HandoffDraft | None
    steps: int  # answers the model was billed for
    tool_uses: list[ToolUse]
    generation: GenerationInfo | None  # also set for a handoff that was billed and then failed
    request_hits: list[str]  # the case's identifiers found in what was sent
    output_hits: list[str]  # ... and in the raw model output


class HandoffResults(DomainModel):
    run_id: str
    config: HandoffConfig
    label: str | None = None
    prompt_sha256: str
    tools_sha256: str
    sdk_version: str
    git_commit: str
    started_at: AwareDatetime
    finished_at: AwareDatetime | None  # None: the run has not ended
    records: list[HandoffRecord]


def handoff_tools_sha256() -> str:
    """What an agent is offered and must answer with: the tools' texts and the draft's schema."""
    sent = [tool_definitions(AGENT_TOOLS), handoff_output_schema()]
    canonical = json.dumps(sent, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def make_handoff_run_id(config: HandoffConfig, started_at: datetime) -> str:
    return file_safe_id(
        started_at, config.provider, config.model, config.prompt_version, config.arm
    )


def save_handoff_results(
    results: HandoffResults, directory: Path = HANDOFF_RESULTS_DIR, *, new: bool = False
) -> Path:
    text = results.model_dump_json(indent=2) + "\n"
    return write_run_file(directory, results.run_id, text, new=new)


def load_handoff_results(path: Path) -> HandoffResults:
    return HandoffResults.model_validate_json(path.read_text(encoding="utf-8"))


def is_complete(record: HandoffRecord) -> bool:
    """Whether the handoff ran to an end that a replay can give again: a draft or a limit stop
    (both say why the run stopped; a cost or time stop is given again from the manifest), or a
    billed answer that was rejected."""
    rejected = tuple(f"{name}: " for name in BILLED_FAILURES)
    return record.stop is not None or (record.failure or "").startswith(rejected)


def is_broken_off(record: HandoffRecord) -> bool:
    """Whether the model did not end the handoff: an outage, say, or a run that stopped. A bill
    alone does not show it ended one (an agent may be billed, then cut off), and a rejected answer
    with no bill may never have come from the model."""
    return record.generation is None or not is_complete(record)


def is_whole_handoff_run(results: HandoffResults, case_ids: Sequence[str]) -> bool:
    """Whether the run finished, was asked for every case (`case_ids`) and the model ended each of
    their handoffs in every repeat. Only a whole run is compared as such, or sets a baseline's
    spreads."""
    wanted = {(c, r) for c in case_ids for r in range(1, results.config.repeats + 1)}
    return (
        not results.config.case_ids
        and results.finished_at is not None
        and {(r.case_id, r.repeat) for r in results.records} == wanted
        and not any(is_broken_off(r) for r in results.records)
    )
