"""What a run keeps: its settings, one record per draft, and the file they are saved in."""

import os
import re
import tempfile
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Final, Literal, Self
from uuid import UUID

from nursing_core.domain import DomainModel
from nursing_core.domain.notes import ChecklistItem, FdarDraft, GenerationInfo
from nursing_core.prompts import GLOSSARY_PROMPTS, load_prompt
from nursing_core.providers.anthropic import Effort
from pydantic import AwareDatetime, Field, model_validator

from nursing_evals.judge.models import JudgedRun

RESULTS_DIR: Final = Path(__file__).resolve().parents[2] / "results"

GlossaryArm = Literal["none", "whole", "retrieved"]


class RunConfig(DomainModel):
    provider: Literal["fake", "replay", "anthropic"]
    model: str = "claude-opus-5-5"
    effort: Effort = "medium"
    prompt_version: str = "fdar-v1"
    glossary: GlossaryArm = "none"
    repeats: int = Field(default=1, ge=1, le=5)
    batch: bool = False
    latency_sample: int = Field(default=0, ge=0)
    case_ids: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        try:
            load_prompt(self.prompt_version)
        except ValueError:
            msg = f"unknown prompt version {self.prompt_version!r}"
            raise ValueError(msg) from None
        if self.glossary != "none" and self.prompt_version not in GLOSSARY_PROMPTS:
            msg = f"the {self.glossary} glossary arm needs a prompt that reads a glossary"
            raise ValueError(msg)
        if self.batch and self.latency_sample > 0:
            msg = "a batch can't time drafts: run the timing sample as its own arm"
            raise ValueError(msg)
        return self


class DraftSlot(DomainModel):
    """One draft of one note in one repeat."""

    case_id: str
    note_index: int = Field(ge=0)
    repeat: int = Field(ge=1)  # 1-based

    @property
    def custom_id(self) -> str:
        return f"{self.case_id}-n{self.note_index}-r{self.repeat}"


class DraftRecord(DomainModel):
    case_id: str
    note_index: int
    repeat: int
    failure: str | None
    draft: FdarDraft | None
    checklist: list[ChecklistItem]
    generation: GenerationInfo | None
    request_hits: list[str]  # the case's identifiers found in what was sent
    output_hits: list[str] = Field(default_factory=list[str])  # ... and in the raw model output


class BatchChunk(DomainModel):
    """One batch of a run; a large run is split into several."""

    # None while the chunk is only an intent: saved before the batch is created, and still None
    # if the service's answer to the create never reached us.
    batch_id: str | None = None
    custom_ids: list[str]
    hold_id: UUID | None = None
    recorded: bool = False
    # What each request held when it was sent (a hash per custom id), so a later run can tell
    # the batch still answers the request it would build now.
    request_sha256: dict[str, str] = Field(default_factory=dict[str, str])
    # What the chunk's calls were expected to cost (None when it was not priced: no ledger), so
    # the run's end, or a later resume, can compare it with what they billed.
    usd_expected: Decimal | None = None
    # A judge batch also keeps who judged it.
    model: str | None = None
    effort: str | None = None
    prompt_version: str | None = None
    prompt_sha256: str | None = None  # the judge prompt the batch was sent with


class RunResults(DomainModel):
    run_id: str
    config: RunConfig
    label: str | None = None  # the name the run was given (`run --label`)
    prompt_sha256: str
    sdk_version: str
    git_commit: str
    # Every draft a batched run planned to send, saved before the first batch is created.
    planned_ids: list[str] = Field(default_factory=list[str])
    batches: list[BatchChunk] = Field(default_factory=list[BatchChunk])
    judge_batches: list[BatchChunk] = Field(default_factory=list[BatchChunk])
    started_at: AwareDatetime
    finished_at: AwareDatetime | None
    records: list[DraftRecord]
    judge: JudgedRun | None = None  # the judge's verdicts, once a judge has read the run


def arm_key(config: RunConfig) -> str:
    return f"{config.model}/{config.prompt_version}/{config.glossary}"


def make_run_id(config: RunConfig, started_at: datetime) -> str:
    """A file-safe name: the start time, then the arm."""
    return file_safe_id(
        started_at, config.provider, config.model, config.prompt_version, config.glossary
    )


def file_safe_id(started_at: datetime, *parts: str) -> str:
    stamp = started_at.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    return re.sub(r"[^A-Za-z0-9._-]", "-", "-".join((stamp, *parts)))


def save_results(results: RunResults, directory: Path = RESULTS_DIR, *, new: bool = False) -> Path:
    """Save the run as `write_run_file` does."""
    text = results.model_dump_json(indent=2) + "\n"
    return write_run_file(directory, results.run_id, text, new=new)


def write_run_file(directory: Path, run_id: str, text: str, *, new: bool) -> Path:
    """Write the file whole or not at all (a temporary file, then a rename). `new=True` is the
    first save of a run: it refuses to replace a run that is already saved, whose batch ids a
    second run with the same id would lose."""
    path = directory / f"{run_id}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    if new and path.exists():
        msg = f"a run named {run_id} is already saved in {directory}"
        raise FileExistsError(msg)
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=f".{run_id}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(temp, path)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise
    return path


def load_results(path: Path) -> RunResults:
    return RunResults.model_validate_json(path.read_text(encoding="utf-8"))
