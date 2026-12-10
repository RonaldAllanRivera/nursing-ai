"""The judge's port, the rule for which drafts it sees, and the loop that runs it over a run."""

import hashlib
import json
import re
from collections.abc import Sequence
from importlib import resources
from typing import Final, Protocol

from nursing_core.domain.errors import BilledError, ReplayMissing
from nursing_core.domain.notes import FdarDraft
from nursing_core.pipeline.redact import redact

from nursing_evals.cases import GoldCase, TermExpectation, to_patient_record
from nursing_evals.judge.models import (
    JUDGE_PROMPT_VERSION,
    JudgedRun,
    JudgeFailure,
    JudgeResult,
    TermVerdict,
    Verdict,
)
from nursing_evals.results import DraftSlot, RunResults
from nursing_evals.runner import facility_for

__all__ = [
    "JUDGED_REPEAT",
    "JUDGE_PROMPT_VERSION",
    "Judge",
    "JudgeFailure",
    "JudgeResult",
    "JudgedRun",
    "TermVerdict",
    "Verdict",
    "judge_fingerprint",
    "judge_prompt",
    "judge_prompt_sha256",
    "judge_run",
    "judge_user_content",
    "judgeable",
    "judged_cases",
    "terms_in_note",
]

_JUDGED_TAGS = frozenset({"shorthand", "taglish"})
# The judge reads one run per model: the first repeat of a repeated run, never the others.
JUDGED_REPEAT: Final = 1


class Judge(Protocol):
    @property
    def model(self) -> str: ...
    @property
    def effort(self) -> str: ...
    @property
    def prompt_version(self) -> str: ...
    @property
    def prompt_sha256(self) -> str: ...

    async def judge(self, case: GoldCase, slot: DraftSlot, draft: FdarDraft) -> JudgeResult: ...


def judge_prompt() -> str:
    return (
        resources.files(__package__)
        .joinpath("prompts", f"{JUDGE_PROMPT_VERSION}.md")
        .read_text(encoding="utf-8")
    )


def judge_prompt_sha256() -> str:
    return hashlib.sha256(judge_prompt().encode("utf-8")).hexdigest()


def _in_note(term: str, text: str) -> bool:
    """The term is in the text with no letter touching it on either side, ignoring case: digits
    and punctuation may touch it ("600cc", "x1"), but "cc" is not in "occ"."""
    return (
        re.search(rf"(?<![^\W\d_]){re.escape(term)}(?![^\W\d_])", text, re.IGNORECASE) is not None
    )


def terms_in_note(case: GoldCase, note_index: int) -> list[TermExpectation]:
    """The case's terms that occur in that note, found by `_in_note`."""
    text = case.notes[note_index].text
    return [t for t in case.terms if _in_note(t.term, text)]


def _data(value: object) -> str:
    """JSON text that can't close the tag around it: `<` and `>` are escaped."""
    return json.dumps(value, ensure_ascii=False).replace("<", "\\u003c").replace(">", "\\u003e")


_BREAK = "\u241e"  # a symbol no note holds, to carry the note and the lines through one redaction


def _redacted(case: GoldCase, note_index: int, lines: Sequence[str]) -> tuple[str, list[str]]:
    """The note and the draft's lines with every name replaced, by the drafting path's own
    redaction (`nursing_core.pipeline.redact`) run once over all of them, so a name gets the same
    placeholder in the note and in the lines."""
    patient = to_patient_record(case, facility_for(case.facility_key))
    joined = _BREAK.join([case.notes[note_index].text, *lines])
    parts = redact(joined, patient.identity).text.split(_BREAK)
    return parts[0], parts[1:]


def judge_user_content(case: GoldCase, note_index: int, draft: FdarDraft) -> str:
    """What the judge is shown: the redacted note, the draft's lines (redacted too, as they are
    restored with the real names), the terms and the claims, as data."""
    note, lines = _redacted(case, note_index, [ln.text for ln in draft.lines()])
    asked = [
        {"term": t.term, "expected_meaning": t.meaning, "wrong_expansions": t.wrong}
        for t in terms_in_note(case, note_index)
    ]
    return "\n".join(
        [
            f"<note>\n{_data(note)}\n</note>",
            f"<draft>\n{_data(lines)}\n</draft>",
            f"<terms>\n{_data(asked)}\n</terms>",
            f"<claims>\n{_data(case.judge_only)}\n</claims>",
        ]
    )


def judge_fingerprint(case: GoldCase, note_index: int, draft: FdarDraft) -> str:
    return hashlib.sha256(judge_user_content(case, note_index, draft).encode("utf-8")).hexdigest()


def judged_cases(cases: Sequence[GoldCase]) -> list[GoldCase]:
    return [c for c in cases if c.tags & _JUDGED_TAGS]


def _worth_asking(case: GoldCase, note_index: int) -> bool:
    return bool(terms_in_note(case, note_index) or case.judge_only)


def judgeable(
    results: RunResults, cases: Sequence[GoldCase]
) -> list[tuple[GoldCase, DraftSlot, FdarDraft]]:
    """The drafts the judge is asked about: each good draft of the first repeat, of a shorthand or
    Taglish case, whose note holds a term (or whose case has must-not claims). A failed draft and
    every later repeat are skipped."""
    by_id = {c.id: c for c in judged_cases(cases)}
    found: list[tuple[GoldCase, DraftSlot, FdarDraft]] = []
    for record in results.records:
        case = by_id.get(record.case_id)
        if case is None or record.failure is not None or record.draft is None:
            continue
        if record.repeat != JUDGED_REPEAT:
            continue
        if not 0 <= record.note_index < len(case.notes):
            continue
        if not _worth_asking(case, record.note_index):
            continue
        slot = DraftSlot(case_id=case.id, note_index=record.note_index, repeat=record.repeat)
        found.append((case, slot, record.draft))
    return found


async def judge_run(results: RunResults, cases: Sequence[GoldCase], judge: Judge) -> JudgedRun:
    """Ask the judge about each draft `judgeable` names. One call that fails is kept as a failure
    (with its bill), not raised; only a replay that has no recording stops the run."""
    verdicts: dict[str, JudgeResult] = {}
    failures: dict[str, JudgeFailure] = {}
    for case, slot, draft in judgeable(results, cases):
        try:
            answer = await judge.judge(case, slot, draft)
        except ReplayMissing:
            raise
        except Exception as err:
            failures[slot.custom_id] = JudgeFailure(
                reason=f"{type(err).__name__}: {err}",
                generation=err.generation if isinstance(err, BilledError) else None,
            )
            continue
        verdicts[slot.custom_id] = answer.model_copy(
            update={"fingerprint": judge_fingerprint(case, slot.note_index, draft)}
        )
    return JudgedRun(
        model=judge.model,
        effort=judge.effort,
        prompt_version=judge.prompt_version,
        prompt_sha256=judge.prompt_sha256,
        verdicts=verdicts,
        failures=failures,
    )
