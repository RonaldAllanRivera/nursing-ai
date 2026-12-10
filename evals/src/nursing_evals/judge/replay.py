"""Gives back a judged run's recorded verdicts, so a report re-renders at no cost."""

from decimal import Decimal

from nursing_core.domain.errors import ReplayMissing
from nursing_core.domain.notes import FdarDraft, GenerationInfo

from nursing_evals.cases import GoldCase
from nursing_evals.judge.models import JUDGE_PROMPT_VERSION, JudgedRun, JudgeResult
from nursing_evals.judge.port import judge_fingerprint, judge_prompt_sha256
from nursing_evals.results import DraftSlot


class ReplayJudge:
    def __init__(self, judged: JudgedRun) -> None:
        self._judged = judged
        self.model = judged.model
        self.effort = judged.effort
        self.prompt_version = judged.prompt_version
        self.prompt_sha256 = judged.prompt_sha256
        if judged.prompt_version != JUDGE_PROMPT_VERSION:
            raise ReplayMissing(
                f"needs a recorded run: it was judged with {judged.prompt_version}, "
                f"and the judge is now {JUDGE_PROMPT_VERSION}"
            )
        if judged.prompt_sha256 != judge_prompt_sha256():
            raise ReplayMissing("needs a recorded run: the judge prompt has changed")

    async def judge(self, case: GoldCase, slot: DraftSlot, draft: FdarDraft) -> JudgeResult:
        try:
            recorded = self._judged.verdicts[slot.custom_id]
        except KeyError:
            raise ReplayMissing(f"no recorded verdict for {slot.custom_id}") from None
        if recorded.fingerprint != judge_fingerprint(case, slot.note_index, draft):
            raise ReplayMissing(f"needs a recorded run: what {slot.custom_id} judged has changed")
        old = recorded.generation
        free = GenerationInfo(
            provider="replay",
            model=self._judged.model,
            prompt_version=JUDGE_PROMPT_VERSION,
            input_tokens=0 if old is None else old.input_tokens,
            output_tokens=0 if old is None else old.output_tokens,
            cost_usd=Decimal(0),
            latency_ms=0,
        )
        return recorded.model_copy(update={"generation": free})
