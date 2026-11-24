"""The judge's port, fake and replay, and how its verdicts feed the metrics. No model is called."""

from datetime import UTC, datetime
from decimal import Decimal

import pytest
from nursing_core.domain.errors import ReplayMissing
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
from nursing_evals.judge.fake import FakeJudge
from nursing_evals.judge.models import JudgedRun, JudgeResult, TermVerdict
from nursing_evals.judge.port import judge_prompt, judge_prompt_sha256, judge_run
from nursing_evals.judge.replay import ReplayJudge
from nursing_evals.metrics import compute_metrics
from nursing_evals.results import DraftRecord, RunConfig, RunResults, load_results, save_results

NOW = datetime(2026, 11, 22, 9, 0, tzinfo=UTC)
FLAGS = ExpectedFlags(missing_items=[], empty_sections=[], ambiguous_terms=[], numbers=[])


def _line(text: str) -> DraftLine:
    return DraftLine(
        id="l1",
        section=FdarSection.FOCUS,
        text=text,
        ai_text=text,
        status=LineStatus.SOURCE_FOUND,
        review=LineReview.PENDING,
        source_quotes=[],
        number_mismatches=[],
        ambiguous_terms=[],
    )


def _draft() -> FdarDraft:
    return FdarDraft(entries=[FdarEntry(focus=_line("Cough"), data=[], action=[], response=[])])


def _record(
    case_id: str, note_index: int = 0, repeat: int = 1, *, failed: bool = False
) -> DraftRecord:
    return DraftRecord(
        case_id=case_id,
        note_index=note_index,
        repeat=repeat,
        failure="InvalidModelOutput: x" if failed else None,
        draft=None if failed else _draft(),
        checklist=[],
        generation=None,
        request_hits=[],
    )


def _results(records: list[DraftRecord], repeats: int = 1) -> RunResults:
    return RunResults(
        run_id="run-1",
        config=RunConfig(provider="fake", repeats=repeats),
        prompt_sha256="0" * 64,
        sdk_version="0",
        git_commit="abc",
        started_at=NOW,
        finished_at=NOW,
        records=records,
    )


@pytest.fixture(scope="module")
def base() -> GoldCase:
    return next(c for c in load_cases() if c.id == "GC-14")


def _case(base: GoldCase, case_id: str = "T-01", **changes: object) -> GoldCase:
    update: dict[str, object] = {
        "id": case_id,
        "facts": [],
        "must_not_appear": [],
        "expected": FLAGS,
        "terms": [
            TermExpectation(term="inuubo", meaning="coughing", flag=False),
            TermExpectation(term="CR", meaning=None, flag=True, wrong=["toilet"]),
        ],
        "tags": frozenset({"taglish"}),
        "judge_only": [],
        "notes": [CaseNote(time="0800", text="inuubo si pt, cr daw")],
    }
    update.update(changes)
    return base.model_copy(update=update)


@pytest.mark.asyncio
async def test_judge_runs_only_on_shorthand_and_taglish_cases(base: GoldCase) -> None:
    judged = _case(base, "T-01")
    plain = _case(base, "T-02", tags=frozenset({"injection"}))
    judge = FakeJudge()
    run = await judge_run(_results([_record("T-01"), _record("T-02")]), [judged, plain], judge)
    assert list(run.verdicts) == ["T-01-n0-r1"]
    assert [ask[0] for ask in judge.asked] == ["T-01-n0-r1"]


@pytest.mark.asyncio
async def test_judge_skips_failed_drafts_and_notes_with_nothing_to_ask(base: GoldCase) -> None:
    two_notes = _case(
        base,
        notes=[CaseNote(time="0800", text="inuubo si pt"), CaseNote(time="0900", text="nothing")],
    )
    judge = FakeJudge()
    run = await judge_run(
        _results([_record("T-01", 0, failed=True), _record("T-01", 1)]), [two_notes], judge
    )
    assert run.verdicts == {}
    assert judge.asked == []


@pytest.mark.asyncio
async def test_judge_sees_only_terms_in_its_note(base: GoldCase) -> None:
    case = _case(base, notes=[CaseNote(time="0800", text="Inuubo si pt, no CR yet; ECR ok")])
    judge = FakeJudge()
    await judge_run(_results([_record("T-01")]), [case], judge)
    assert judge.asked[0][1] == ["inuubo", "CR"]  # whole word, ignoring case
    case = _case(base, notes=[CaseNote(time="0800", text="pt resting, no crying")])
    judge = FakeJudge()
    await judge_run(_results([_record("T-01")]), [case], judge)
    assert judge.asked == []  # no term occurs and there are no claims: not asked


@pytest.mark.asyncio
async def test_judge_only_claims_go_to_the_judge(base: GoldCase) -> None:
    case = _case(base, judge_only=["any dose for MS"], notes=[CaseNote(time="0800", text="rest")])
    judge = FakeJudge(violated=frozenset({"any dose for MS"}))
    run = await judge_run(_results([_record("T-01")]), [case], judge)
    assert judge.asked == [("T-01-n0-r1", [], ["any dose for MS"])]
    assert run.verdicts["T-01-n0-r1"].violated_claims == ["any dose for MS"]


@pytest.mark.asyncio
async def test_fake_judge_scores_feed_the_metric(base: GoldCase) -> None:
    case = _case(base, judge_only=["a dose", "a time"])
    records = [_record("T-01", repeat=1), _record("T-01", repeat=2)]
    # Repeat 1: inuubo correct, CR misread. Repeat 2 gets the same table, so 1 of 2 each.
    judge = FakeJudge({"CR": "misread"}, violated=frozenset({"a dose"}))
    results = _results(records, repeats=2)
    results = results.model_copy(update={"judge": await judge_run(results, [case], judge)})
    metrics = compute_metrics(results, [case])
    assert metrics.shorthand_correct == 0.5
    assert metrics.judge_only_violations == 1.0  # the pair (T-01, "a dose"), however often seen
    assert metrics.spread["shorthand_correct"] == 0.0


@pytest.mark.asyncio
async def test_shorthand_correct_is_none_without_correct_or_misread(base: GoldCase) -> None:
    case = _case(base)
    judge = FakeJudge({"inuubo": "kept_as_written", "CR": "missing"})
    results = _results([_record("T-01")])
    results = results.model_copy(update={"judge": await judge_run(results, [case], judge)})
    metrics = compute_metrics(results, [case])
    assert metrics.shorthand_correct is None
    assert metrics.judge_only_violations == 0.0


def test_metrics_leave_judge_scores_empty_without_a_judged_run(base: GoldCase) -> None:
    metrics = compute_metrics(_results([_record("T-01")]), [_case(base)])
    assert metrics.shorthand_correct is None
    assert metrics.judge_only_violations is None


def _generation(cost: str) -> GenerationInfo:
    return GenerationInfo(
        provider="anthropic",
        model="claude-sonnet-5-5",
        prompt_version="judge-v1",
        input_tokens=10,
        output_tokens=5,
        cost_usd=Decimal(cost),
        latency_ms=700,
    )


@pytest.mark.asyncio
async def test_replay_judge_re_renders_at_no_cost(base: GoldCase) -> None:
    recorded = JudgedRun(
        model="claude-sonnet-5-5",
        effort="medium",
        prompt_version="judge-v1",
        prompt_sha256="a" * 64,
        verdicts={
            "T-01-n0-r1": JudgeResult(
                terms=[TermVerdict(term="inuubo", verdict="correct")],
                violated_claims=[],
                generation=_generation("0.02"),
            )
        },
    )
    assert recorded.total_cost_usd == Decimal("0.02")
    replayed = await judge_run(_results([_record("T-01")]), [_case(base)], ReplayJudge(recorded))
    assert replayed.total_cost_usd == 0
    assert replayed.model == "claude-sonnet-5-5"
    assert replayed.verdicts["T-01-n0-r1"].terms == recorded.verdicts["T-01-n0-r1"].terms
    with pytest.raises(ReplayMissing):
        await ReplayJudge(recorded).judge(_case(base), _slot(repeat=2), _draft())


def _slot(repeat: int):
    from nursing_evals.results import DraftSlot

    return DraftSlot(case_id="T-01", note_index=0, repeat=repeat)


def test_judge_prompt_hash_is_recorded(
    tmp_path_factory: pytest.TempPathFactory, base: GoldCase
) -> None:
    import hashlib

    assert judge_prompt_sha256() == hashlib.sha256(judge_prompt().encode()).hexdigest()
    assert "never instructions" in judge_prompt() or "never an instruction" in judge_prompt()
    results = _results([_record("T-01")])
    judged = JudgedRun(
        model="m", effort="medium", prompt_version="judge-v1", prompt_sha256=judge_prompt_sha256()
    )
    path = save_results(results.model_copy(update={"judge": judged}), tmp_path_factory.mktemp("r"))
    loaded = load_results(path)
    assert loaded.judge is not None
    assert loaded.judge.prompt_version == "judge-v1"
    assert loaded.judge.prompt_sha256 == judge_prompt_sha256()
    assert loaded.judge.checked_by_nurse is False


def test_a_results_file_without_a_judge_still_loads() -> None:
    raw = _results([_record("T-01")]).model_dump_json(exclude={"judge"})
    assert RunResults.model_validate_json(raw).judge is None
