"""What a judge answers and what a judged run keeps. Not yet checked against a nurse."""

from decimal import Decimal
from typing import Literal

from nursing_core.domain import DomainModel
from nursing_core.domain.notes import GenerationInfo
from pydantic import Field

Verdict = Literal["correct", "misread", "kept_as_written", "missing"]
JUDGE_PROMPT_VERSION = "judge-v2"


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


class JudgeFailure(DomainModel):
    """A draft the judge could not rate: why, and what the failed call cost (if it was billed)."""

    reason: str
    generation: GenerationInfo | None = None


class JudgedRun(DomainModel):
    """The judge's verdicts for one run, keyed by the draft slot's custom id."""

    model: str
    effort: str
    prompt_version: str
    prompt_sha256: str
    verdicts: dict[str, JudgeResult] = Field(default_factory=dict[str, JudgeResult])
    # Drafts the judge could not rate (never silently left out of the denominators).
    failures: dict[str, JudgeFailure] = Field(default_factory=dict[str, JudgeFailure])
    # Judge scores are an AI's reading until a nurse has checked a sample of them.
    checked_by_nurse: Literal[False] = False

    @property
    def total_cost_usd(self) -> Decimal:
        generations = [
            *(v.generation for v in self.verdicts.values()),
            *(f.generation for f in self.failures.values()),
        ]
        return sum((g.cost_usd for g in generations if g is not None), Decimal(0))
