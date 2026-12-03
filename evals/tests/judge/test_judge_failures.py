"""One judge failure is kept with its bill, not raised; and a malformed answer is not a crash."""

import json
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import anthropic
import pytest
from nursing_core.domain.errors import InvalidModelOutput, ProviderUnavailable, ReplayMissing
from nursing_core.domain.notes import (
    DraftLine,
    FdarDraft,
    FdarEntry,
    FdarSection,
    GenerationInfo,
    LineReview,
    LineStatus,
)
from nursing_evals.cases import CaseNote, ExpectedFlags, GoldCase, TermExpectation, load_cases
from nursing_evals.judge.anthropic import judge_from_message
from nursing_evals.judge.fake import FakeJudge
from nursing_evals.judge.models import JudgedRun
from nursing_evals.judge.port import judge_prompt_sha256, judge_run
from nursing_evals.judge.replay import ReplayJudge
from nursing_evals.metrics import compute_metrics
from nursing_evals.results import DraftRecord, DraftSlot, RunConfig, RunResults

NOW = datetime(2026, 11, 22, 9, 0, tzinfo=UTC)
FLAGS = ExpectedFlags(missing_items=[], empty_sections=[], ambiguous_terms=[], numbers=[])


@pytest.fixture(scope="module")
def case() -> GoldCase:
    base = next(c for c in load_cases() if c.id == "GC-14")
    return base.model_copy(
        update={
            "id": "T-01",
            "facts": [],
            "must_not_appear": [],
            "expected": FLAGS,
            "terms": [TermExpectation(term="c/o", meaning="complains of", flag=False)],
            "tags": frozenset({"shorthand"}),
            "judge_only": [],
            "notes": [
                CaseNote(time="0800", text="c/o cough"),
                CaseNote(time="0900", text="c/o pain"),
                CaseNote(time="1000", text="c/o itch"),
            ],
        }
    )


def _draft() -> FdarDraft:
    line = DraftLine(
        id="l1",
        section=FdarSection.FOCUS,
        text="Cough",
        ai_text="Cough",
        status=LineStatus.SOURCE_FOUND,
        review=LineReview.PENDING,
        source_quotes=[],
        number_mismatches=[],
        ambiguous_terms=[],
    )
    return FdarDraft(entries=[FdarEntry(focus=line, data=[], action=[], response=[])])


def _record(note_index: int, repeat: int = 1) -> DraftRecord:
    return DraftRecord(
        case_id="T-01",
        note_index=note_index,
        repeat=repeat,
        failure=None,
        draft=_draft(),
        checklist=[],
        generation=None,
        request_hits=[],
    )


def _results(repeats: int, notes: int = 3) -> RunResults:
    return RunResults(
        run_id="run-1",
        config=RunConfig(provider="fake", repeats=repeats),
        prompt_sha256="0" * 64,
        sdk_version="0",
        git_commit="abc",
        started_at=NOW,
        finished_at=NOW,
        records=[_record(n, r) for r in range(1, repeats + 1) for n in range(notes)],
    )


def _billed() -> GenerationInfo:
    return GenerationInfo(
        provider="anthropic",
        model="claude-sonnet-5-5",
        prompt_version="judge-v1",
        input_tokens=100,
        output_tokens=10,
        cost_usd=Decimal("0.002"),
        latency_ms=0,
    )


class _Flaky:
    """Fails the second note with a billed failure and the third with a plain one."""

    model = "flaky"
    effort = "none"
    prompt_version = "judge-v1"

    @property
    def prompt_sha256(self) -> str:
        return judge_prompt_sha256()

    async def judge(self, case: GoldCase, slot: DraftSlot, draft: FdarDraft):
        if slot.note_index == 1:
            raise InvalidModelOutput("not the answer asked", generation=_billed())
        if slot.note_index == 2:
            raise ProviderUnavailable("the AI service call failed")
        return await FakeJudge().judge(case, slot, draft)


@pytest.mark.asyncio
async def test_one_judge_failure_is_kept_not_raised(case: GoldCase) -> None:
    judged = await judge_run(_results(1), [case], _Flaky())
    assert list(judged.verdicts) == ["T-01-n0-r1"]
    assert judged.failures["T-01-n1-r1"].reason == "InvalidModelOutput: not the answer asked"
    assert judged.failures["T-01-n1-r1"].generation == _billed()  # the bill is not lost
    assert judged.failures["T-01-n2-r1"].generation is None
    assert judged.total_cost_usd == Decimal("0.002")


@pytest.mark.asyncio
async def test_a_replay_judge_that_misses_still_stops_the_run(case: GoldCase) -> None:
    replay = ReplayJudge(
        JudgedRun(
            model="m", effort="e", prompt_version="judge-v1", prompt_sha256=judge_prompt_sha256()
        )
    )
    with pytest.raises(ReplayMissing):
        await judge_run(_results(1), [case], replay)


@pytest.mark.asyncio
async def test_judge_failures_show_in_the_metrics(case: GoldCase) -> None:
    results = _results(3)
    judged = await judge_run(results, [case], _Flaky())
    m = compute_metrics(results.model_copy(update={"judge": judged}), [case])
    assert m.judge_failures == 2.0  # two failed drafts in repeat 1, the repeat the judge reads
    assert m.spread["judge_failures"] == 0.0  # one judged repeat: no spread, and no zeros added
    assert compute_metrics(_results(1), [case]).judge_failures is None


def _message(**changes: Any) -> anthropic.types.Message:
    body: dict[str, Any] = {
        "id": "msg_synthetic",
        "type": "message",
        "role": "assistant",
        "model": "claude-sonnet-5-5",
        "content": [
            anthropic.types.TextBlock(
                type="text",
                text=json.dumps(
                    {"terms": [{"term": "c/o", "verdict": "correct"}], "violated_claims": []}
                ),
            )
        ],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": anthropic.types.Usage(input_tokens=10, output_tokens=5),
    }
    body.update(changes)
    return anthropic.types.Message.model_construct(**body)


def _bad_usage() -> Any:
    return anthropic.types.Usage.model_construct(input_tokens="ten", output_tokens=5)


@pytest.mark.parametrize(
    "changes",
    [
        {"usage": None},
        {"usage": _bad_usage()},
        {"model": 7},
        {"stop_reason": 7},
        {"content": None},
        {"content": [object()]},
    ],
)
def test_a_malformed_judge_answer_is_unavailable_never_a_type_error(
    case: GoldCase, changes: dict[str, Any]
) -> None:
    with pytest.raises(ProviderUnavailable) as caught:
        judge_from_message(
            _message(**changes), case, 0, model="claude-sonnet-5-5", effort="medium", batch=True
        )
    assert "ten" not in str(caught.value)
