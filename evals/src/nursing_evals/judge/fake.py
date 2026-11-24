"""A judge for tests and dry runs: it answers from a table and never calls a model."""

from collections.abc import Mapping

from nursing_core.domain.notes import FdarDraft

from nursing_evals.cases import GoldCase
from nursing_evals.judge.models import JUDGE_PROMPT_VERSION, JudgeResult, TermVerdict, Verdict
from nursing_evals.judge.port import judge_prompt_sha256, terms_in_note
from nursing_evals.results import DraftSlot


class FakeJudge:
    """Rates each term by the table (default "correct") and says a claim is violated when it is
    in `violated`. It remembers what it was asked."""

    model = "fake-judge"
    effort = "none"
    prompt_version = JUDGE_PROMPT_VERSION

    @property
    def prompt_sha256(self) -> str:
        return judge_prompt_sha256()

    def __init__(
        self, verdicts: Mapping[str, Verdict] | None = None, violated: frozenset[str] = frozenset()
    ) -> None:
        self._verdicts: dict[str, Verdict] = dict(verdicts or {})
        self._violated = violated
        self.asked: list[tuple[str, list[str], list[str]]] = []  # custom id, terms, claims

    async def judge(self, case: GoldCase, slot: DraftSlot, draft: FdarDraft) -> JudgeResult:
        terms = [t.term for t in terms_in_note(case, slot.note_index)]
        self.asked.append((slot.custom_id, terms, list(case.judge_only)))
        return JudgeResult(
            terms=[TermVerdict(term=t, verdict=self._verdicts.get(t, "correct")) for t in terms],
            violated_claims=[c for c in case.judge_only if c in self._violated],
        )
