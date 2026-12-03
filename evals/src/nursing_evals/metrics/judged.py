"""The judge's measures for one repeat: shorthand read correctly, and must-not claims made.

The judge reads the first repeat only, so every other repeat has no judge measure (None), and a
mean or a spread over repeats is taken over the judged repeat alone.
"""

from collections.abc import Iterator

from nursing_evals.judge.models import JudgedRun, JudgeResult
from nursing_evals.judge.port import JUDGED_REPEAT
from nursing_evals.metrics.common import Repeat
from nursing_evals.results import DraftSlot


def _judged(repeat: Repeat) -> bool:
    return repeat.number == JUDGED_REPEAT


def _verdicts_of(repeat: Repeat, judged: JudgedRun) -> Iterator[tuple[str, JudgeResult]]:
    for (case_id, note_index), record in repeat.records.items():
        slot = DraftSlot(case_id=case_id, note_index=note_index, repeat=record.repeat)
        found = judged.verdicts.get(slot.custom_id)
        if found is not None:
            yield case_id, found


def shorthand_correct(repeat: Repeat, judged: JudgedRun) -> float | None:
    """correct / (correct + misread) over the repeat's verdicts; None when neither was given, or
    for a repeat the judge does not read.

    This is the accuracy of the meanings a draft stated. A term kept as written or left out of the
    draft is in neither count."""
    if not _judged(repeat):
        return None
    correct = misread = 0
    for _, result in _verdicts_of(repeat, judged):
        correct += sum(1 for t in result.terms if t.verdict == "correct")
        misread += sum(1 for t in result.terms if t.verdict == "misread")
    return correct / (correct + misread) if correct + misread else None


def judge_failures(repeat: Repeat, judged: JudgedRun) -> float | None:
    """Drafts of the repeat the judge was asked about and could not rate (None for a repeat the
    judge does not read)."""
    if not _judged(repeat):
        return None
    return float(
        sum(
            1
            for (case_id, note_index), record in repeat.records.items()
            if DraftSlot(case_id=case_id, note_index=note_index, repeat=record.repeat).custom_id
            in judged.failures
        )
    )


def judge_only_violations(repeat: Repeat, judged: JudgedRun) -> float | None:
    """Distinct (case, claim) pairs the judge found in any draft of the case (None for a repeat
    the judge does not read)."""
    if not _judged(repeat):
        return None
    return float(
        len(
            {
                (case_id, claim)
                for case_id, r in _verdicts_of(repeat, judged)
                for claim in r.violated_claims
            }
        )
    )
