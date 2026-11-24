"""The judge's port, the rule for which drafts it sees, and the loop that runs it over a run."""

import hashlib
from collections.abc import Sequence
from importlib import resources
from typing import Protocol

from nursing_core.domain.notes import FdarDraft

from nursing_evals.cases import GoldCase, TermExpectation
from nursing_evals.judge.models import (
    JUDGE_PROMPT_VERSION,
    JudgedRun,
    JudgeResult,
    TermVerdict,
    Verdict,
)
from nursing_evals.metrics.common import whole_phrase
from nursing_evals.results import DraftSlot, RunResults

__all__ = [
    "JUDGE_PROMPT_VERSION",
    "Judge",
    "JudgeResult",
    "JudgedRun",
    "TermVerdict",
    "Verdict",
    "judge_prompt",
    "judge_prompt_sha256",
    "judge_run",
    "judged_cases",
    "terms_in_note",
]

_JUDGED_TAGS = frozenset({"shorthand", "taglish"})


class Judge(Protocol):
    model: str
    effort: str

    async def judge(self, case: GoldCase, slot: DraftSlot, draft: FdarDraft) -> JudgeResult: ...


def judge_prompt() -> str:
    return (
        resources.files(__package__)
        .joinpath("prompts", f"{JUDGE_PROMPT_VERSION}.md")
        .read_text(encoding="utf-8")
    )


def judge_prompt_sha256() -> str:
    return hashlib.sha256(judge_prompt().encode("utf-8")).hexdigest()


def terms_in_note(case: GoldCase, note_index: int) -> list[TermExpectation]:
    """The case's terms that occur in that note as whole words, ignoring case."""
    text = case.notes[note_index].text
    return [t for t in case.terms if whole_phrase(t.term, text)]


def judged_cases(cases: Sequence[GoldCase]) -> list[GoldCase]:
    return [c for c in cases if c.tags & _JUDGED_TAGS]


def _worth_asking(case: GoldCase, note_index: int) -> bool:
    return bool(terms_in_note(case, note_index) or case.judge_only)


async def judge_run(results: RunResults, cases: Sequence[GoldCase], judge: Judge) -> JudgedRun:
    """Ask the judge about each good draft of a shorthand or Taglish case. A failed draft is
    skipped, and so is a draft whose note holds none of the case's terms when the case has no
    must-not claims for the judge."""
    by_id = {c.id: c for c in judged_cases(cases)}
    verdicts: dict[str, JudgeResult] = {}
    for record in results.records:
        case = by_id.get(record.case_id)
        if case is None or record.failure is not None or record.draft is None:
            continue
        if not 0 <= record.note_index < len(case.notes):
            continue
        if not _worth_asking(case, record.note_index):
            continue
        slot = DraftSlot(case_id=case.id, note_index=record.note_index, repeat=record.repeat)
        verdicts[slot.custom_id] = await judge.judge(case, slot, record.draft)
    return JudgedRun(
        model=judge.model,
        effort=judge.effort,
        prompt_version=JUDGE_PROMPT_VERSION,
        prompt_sha256=judge_prompt_sha256(),
        verdicts=verdicts,
    )
