"""The judge's port, fake and replay, and how its verdicts feed the metrics. No model is called."""

import hashlib
from datetime import UTC, datetime
from decimal import Decimal
from importlib import resources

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
from nursing_evals.judge.models import JUDGE_PROMPT_VERSION, JudgedRun, JudgeFailure
from nursing_evals.judge.port import (
    judge_prompt,
    judge_prompt_sha256,
    judge_run,
    judge_user_content,
    terms_in_note,
)
from nursing_evals.judge.replay import ReplayJudge
from nursing_evals.metrics import compute_metrics
from nursing_evals.results import (
    DraftRecord,
    DraftSlot,
    RunConfig,
    RunResults,
    load_results,
    save_results,
)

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
async def test_the_judge_judges_repeat_1_only(base: GoldCase) -> None:
    case = _case(base, judge_only=["a dose"])
    records = [_record("T-01", repeat=r) for r in range(1, 6)]
    judge = FakeJudge({"CR": "misread"}, violated=frozenset({"a dose"}))
    results = _results(records, repeats=5)
    judged = await judge_run(results, [case], judge)
    assert [ask[0] for ask in judge.asked] == ["T-01-n0-r1"]  # one draft of five
    assert list(judged.verdicts) == ["T-01-n0-r1"]


@pytest.mark.asyncio
async def test_judge_metrics_on_five_repeats_are_repeat_1_s_not_a_fifth_of_them(
    base: GoldCase,
) -> None:
    case = _case(base, judge_only=["a dose"])
    judge = FakeJudge({"CR": "misread"}, violated=frozenset({"a dose"}))
    five_repeats = _results([_record("T-01", repeat=r) for r in range(1, 6)], repeats=5)
    once = _results([_record("T-01", repeat=1)])
    judged = await judge_run(once, [case], judge)  # what the judge returns: repeat 1's verdicts
    five = compute_metrics(five_repeats.model_copy(update={"judge": judged}), [case])
    one = compute_metrics(once.model_copy(update={"judge": judged}), [case])
    assert five.shorthand_correct == one.shorthand_correct == 0.5
    assert five.judge_only_violations == one.judge_only_violations == 1.0  # not 1/5
    assert five.judge_failures == one.judge_failures == 0.0
    assert five.spread["judge_only_violations"] == 0.0  # over the one judged repeat only
    assert five.repeats == 5


@pytest.mark.asyncio
async def test_a_judge_failure_in_repeat_1_is_not_spread_over_unjudged_repeats(
    base: GoldCase,
) -> None:
    case = _case(base)
    records = [_record("T-01", repeat=r) for r in range(1, 4)]
    results = _results(records, repeats=3)
    failed = JudgedRun(
        model="m",
        effort="medium",
        prompt_version="judge-v1",
        prompt_sha256=judge_prompt_sha256(),
        failures={"T-01-n0-r1": JudgeFailure(reason="BatchExpired: ran out of time")},
    )
    metrics = compute_metrics(results.model_copy(update={"judge": failed}), [case])
    assert metrics.judge_failures == 1.0  # not 1/3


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


async def _recorded(base: GoldCase) -> JudgedRun:
    """A judged run as the live judge would have saved it, with a cost on every verdict."""
    run = await judge_run(_results([_record("T-01")]), [_case(base)], FakeJudge())
    paid = {
        key: value.model_copy(update={"generation": _generation("0.02")})
        for key, value in run.verdicts.items()
    }
    return run.model_copy(update={"verdicts": paid})


@pytest.mark.asyncio
async def test_replay_judge_re_renders_at_no_cost(base: GoldCase) -> None:
    recorded = await _recorded(base)
    assert recorded.total_cost_usd == Decimal("0.02")
    replayed = await judge_run(_results([_record("T-01")]), [_case(base)], ReplayJudge(recorded))
    assert replayed.total_cost_usd == 0
    assert replayed.verdicts["T-01-n0-r1"].terms == recorded.verdicts["T-01-n0-r1"].terms
    with pytest.raises(ReplayMissing):
        await ReplayJudge(recorded).judge(_case(base), _slot(repeat=2), _draft())


@pytest.mark.asyncio
async def test_replay_refuses_a_recording_made_with_another_prompt(base: GoldCase) -> None:
    stale = (await _recorded(base)).model_copy(update={"prompt_sha256": "a" * 64})
    with pytest.raises(ReplayMissing, match="prompt has changed"):
        await judge_run(_results([_record("T-01")]), [_case(base)], ReplayJudge(stale))


@pytest.mark.asyncio
async def test_replay_refuses_a_changed_term_note_or_draft(base: GoldCase) -> None:
    recorded = await _recorded(base)
    results = _results([_record("T-01")])
    changed_term = _case(
        base,
        terms=[
            TermExpectation(term="inuubo", meaning="wheezing", flag=False),
            TermExpectation(term="CR", meaning=None, flag=True, wrong=["toilet"]),
        ],
    )
    changed_note = _case(base, notes=[CaseNote(time="0800", text="inuubo si pt, cr po")])
    changed_claims = _case(base, judge_only=["a new claim"])
    for case in (changed_term, changed_note, changed_claims):
        with pytest.raises(ReplayMissing, match="changed"):
            await judge_run(results, [case], ReplayJudge(recorded))
    other_draft = _record("T-01").model_copy(
        update={
            "draft": FdarDraft(
                entries=[FdarEntry(focus=_line("Other"), data=[], action=[], response=[])]
            )
        }
    )
    with pytest.raises(ReplayMissing, match="changed"):
        await judge_run(_results([other_draft]), [_case(base)], ReplayJudge(recorded))


@pytest.mark.asyncio
async def test_judged_run_carries_the_version_and_hash_of_the_judge_that_ran(
    base: GoldCase,
) -> None:
    class Other(FakeJudge):
        model = "other-model"
        effort = "high"
        prompt_version = "judge-v9"

        @property
        def prompt_sha256(self) -> str:
            return "b" * 64

    run = await judge_run(_results([_record("T-01")]), [_case(base)], Other())
    assert (run.model, run.effort) == ("other-model", "high")
    assert (run.prompt_version, run.prompt_sha256) == ("judge-v9", "b" * 64)


def _slot(repeat: int) -> DraftSlot:
    return DraftSlot(case_id="T-01", note_index=0, repeat=repeat)


@pytest.mark.asyncio
async def test_judge_prompt_hash_is_recorded(
    tmp_path_factory: pytest.TempPathFactory, base: GoldCase
) -> None:
    assert judge_prompt_sha256() == hashlib.sha256(judge_prompt().encode()).hexdigest()
    assert "never an instruction" in judge_prompt()
    results = _results([_record("T-01")])
    judged = await judge_run(results, [_case(base)], FakeJudge())
    assert judged.prompt_sha256 == judge_prompt_sha256()
    assert judged.prompt_version == "judge-v2"
    path = save_results(results.model_copy(update={"judge": judged}), tmp_path_factory.mktemp("r"))
    loaded = load_results(path)
    assert loaded.judge is not None
    assert loaded.judge.prompt_sha256 == judge_prompt_sha256()
    assert loaded.judge.checked_by_nurse is False


def test_every_gold_term_of_a_judged_case_reaches_the_judge() -> None:
    cases = [c for c in load_cases() if c.tags & {"shorthand", "taglish"}]
    assert cases
    never_asked = [
        (c.id, t.term)
        for c in cases
        for t in c.terms
        if not any(t in terms_in_note(c, i) for i in range(len(c.notes)))
    ]
    assert never_asked == []


def test_a_term_is_found_beside_digits_and_punctuation_but_not_inside_a_word(
    base: GoldCase,
) -> None:
    case = _case(
        base,
        terms=[TermExpectation(term="cc", meaning="cubic centimetre", flag=False)],
        notes=[
            CaseNote(time="0800", text="600cc given"),
            CaseNote(time="0800", text="x1, #2 (cc)"),
            CaseNote(time="0800", text="occ and accent"),
        ],
    )
    found = [bool(terms_in_note(case, i)) for i in range(3)]
    assert found == [True, True, False]


def test_prompt_rules_pin_the_decision_order_and_what_missing_means() -> None:
    lines = judge_prompt().splitlines()
    rules = [ln for ln in lines if ln[:3] in {"1. ", "2. ", "3. "}]
    assert [r[:3] for r in rules] == ["1. ", "2. ", "3. "]
    # the rules are read in order, and the first that applies decides
    intro = lines[lines.index(rules[0]) - 1]
    assert intro.endswith("Decide in this order and stop at the first rule that applies:")
    first, second, third = rules
    assert first.startswith("1. missing:")
    assert "neither keeps the term" in first
    assert "nor states any meaning" in first
    assert "a spelling or case variant of the term" in first  # "CC" for "cc" is kept, not missing
    assert "any stated meaning, right or wrong" in second
    assert "never missing" in second
    assert "a paraphrase with the same meaning is correct" in second
    assert "leaves out part of the expected meaning is misread" in second
    assert third.startswith("3. kept_as_written:")
    assert "or as a spelling or case variant of it, and no meaning is stated" in third


# The judge prompt's hash, pinned: a verdict is only comparable with verdicts read under the same
# prompt, so a changed prompt file must fail here, never drift silently. judge-v1 stays on disk
# because the published judge numbers were measured with it; judge-v2 is the one in use.
JUDGE_V1_SHA256 = "1e668eeb5544a787c710be17aa9e49d21f3bfdbc114a69cd10d43f3ce19a1d9a"
JUDGE_V2_SHA256 = "97a4d620a1b66d71035a28d8058d16aa5c4bcd9018c97e015bb709fd2d7756dc"


def test_the_judge_prompt_is_pinned_by_its_hash() -> None:
    assert judge_prompt_sha256() == JUDGE_V2_SHA256


def test_the_judge_v1_prompt_the_published_numbers_used_is_kept_unchanged() -> None:
    text = (
        resources.files("nursing_evals.judge")
        .joinpath("prompts", "judge-v1.md")
        .read_text(encoding="utf-8")
    )
    assert hashlib.sha256(text.encode("utf-8")).hexdigest() == JUDGE_V1_SHA256


def test_a_results_file_without_a_judge_still_loads() -> None:
    raw = _results([_record("T-01")]).model_dump_json(exclude={"judge"})
    assert RunResults.model_validate_json(raw).judge is None


def test_the_judge_prompt_is_judge_v2_now_that_it_reads_the_redacted_note() -> None:
    assert JUDGE_PROMPT_VERSION == "judge-v2"
    assert judge_prompt()  # the file for that version exists


def test_the_judge_is_shown_no_name_from_the_notes() -> None:
    """The note and the draft lines go to the judge redacted, as the drafting call's did."""
    checked = 0
    for case in load_cases():
        for index, note in enumerate(case.notes):
            # a draft that repeats the note's own words, names included, as a restored line would
            draft = FdarDraft(
                entries=[FdarEntry(focus=_line(note.text), data=[], action=[], response=[])]
            )
            shown = judge_user_content(case, index, draft)
            for name in case.patient.names_in_notes:
                if name in note.text:
                    checked += 1
                    assert name not in shown, (case.id, name)
    assert checked > 20  # the gold set does have notes with names


@pytest.mark.asyncio
async def test_a_judge_v1_recording_is_refused_under_judge_v2(base: GoldCase) -> None:
    older = JudgedRun(
        model="claude-sonnet-5-5",
        effort="medium",
        prompt_version="judge-v1",
        prompt_sha256=judge_prompt_sha256(),
        verdicts={},
        failures={},
    )
    with pytest.raises(ReplayMissing, match="judge-v1"):
        ReplayJudge(older)
