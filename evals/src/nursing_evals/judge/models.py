"""What a judge answers and what a judged run keeps. Not yet checked against a nurse."""

from decimal import Decimal
from typing import Literal

from nursing_core.domain import DomainModel
from nursing_core.domain.notes import GenerationInfo
from pydantic import Field

Verdict = Literal["correct", "misread", "kept_as_written", "missing"]
JUDGE_PROMPT_VERSION = "judge-v1"


class TermVerdict(DomainModel):
    term: str
    verdict: Verdict


class JudgeResult(DomainModel):
    terms: list[TermVerdict]
    violated_claims: list[str] = Field(default_factory=list[str])
    generation: GenerationInfo | None = None
    # A hash of what was judged (note, draft lines, asked terms, claims), so a replay can tell the
    # recording no longer fits.
    fingerprint: str | None = None


class JudgedRun(DomainModel):
    """The judge's verdicts for one run, keyed by the draft slot's custom id."""

    model: str
    effort: str
    prompt_version: str
    prompt_sha256: str
    verdicts: dict[str, JudgeResult] = Field(default_factory=dict[str, JudgeResult])
    # Judge scores are an AI's reading until a nurse has checked a sample of them.
    checked_by_nurse: Literal[False] = False

    @property
    def total_cost_usd(self) -> Decimal:
        return sum(
            (v.generation.cost_usd for v in self.verdicts.values() if v.generation is not None),
            Decimal(0),
        )
