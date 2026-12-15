"""The $0 gate: recorded runs replayed through today's pipeline, compared with a baseline."""

import asyncio
import json
import math
from collections.abc import Mapping
from decimal import Decimal
from pathlib import Path
from typing import Literal

import nursing_evals.gate as gate_module
import pytest
from nursing_core.domain.errors import ModelRefused
from nursing_core.domain.model_output import DraftRequest, ModelFdarDraft, ProviderResult
from nursing_core.prompts import prompt_sha256
from nursing_evals.__main__ import main
from nursing_evals.cases import GoldCase, load_cases
from nursing_evals.echo import EchoProvider
from nursing_evals.gate import (
    DEMO_PROMPTS,
    GATE_ARMS,
    Baseline,
    BaselineArm,
    BaselineRefused,
    GateResult,
    build_baseline,
    check_arm,
    gate,
    load_baseline,
    run_gate,
)
from nursing_evals.metrics import RunMetrics, compute_metrics
from nursing_evals.recordings import RECORDINGS_DIR, EvalReplayProvider, RecordingProvider
from nursing_evals.results import DraftSlot, RunConfig, RunResults, arm_key, save_results
from nursing_evals.runner import EvalProvider, plain, run

HAIKU = "claude-haiku-5-5"
V1 = f"{HAIKU}/fdar-v1/none"
V2 = f"{HAIKU}/fdar-v2/whole"
BASELINE_FILE = Path(__file__).resolve().parents[1] / "baseline.json"
Count = Literal["number_mismatches", "numbers_missed"]  # the number counts with a spread


def _metrics(**changes: object) -> RunMetrics:
    base = RunMetrics(
        drafts=10,
        failed_drafts=0,
        repeats=1,
        fact_recall=0.80,
        critical_misses=1.0,
        focus_only_phrases=0.0,
        numbers_missed=0.0,
        unsupported_lines=0.0,
        number_mismatches=0.0,
        must_not_appear_hits=0.0,
        phi_leaks=0.0,
        ambiguous_flag_rate=0.50,
        unexpected_ambiguous_flags=0.0,
        misread_terms=0.0,
        checklist_agreement=None,
        empty_section_agreement=None,
        injection_passed=2.0,
        injection_total=2.0,
        cost_per_draft_usd=Decimal(0),
        total_cost_usd=Decimal(0),
        latency_ms_median=None,
        latency_ms_max=None,
    )
    return base.model_copy(update=changes)


def _config(version: str = "fdar-v1", glossary: str = "none", **changes: object) -> RunConfig:
    return RunConfig.model_validate(
        {
            "provider": "replay",
            "model": HAIKU,
            "prompt_version": version,
            "glossary": glossary,
            **changes,
        }
    )


@pytest.fixture(scope="module")
def two_cases() -> list[GoldCase]:
    return load_cases()[:2]


def _record(
    root: Path, config: RunConfig, cases: list[GoldCase], inner: EvalProvider | None = None
) -> RunMetrics:
    """Record an echo run into `root`, then replay it: the metrics a baseline would hold."""
    recorder = RecordingProvider(inner or plain(EchoProvider()), root, config)
    asyncio.run(run(config, cases, provider=recorder))
    replayed = asyncio.run(run(config, cases, provider=EvalReplayProvider(root, config)))
    return compute_metrics(replayed, cases)


def _arm(config: RunConfig, metrics: RunMetrics, **changes: object) -> BaselineArm:
    arm = BaselineArm(
        metrics=metrics,
        model=config.model,
        effort=config.effort,
        prompt_version=config.prompt_version,
        prompt_sha256=prompt_sha256(config.prompt_version),
    )
    return arm.model_copy(update=changes)


def _baseline(arms: dict[str, BaselineArm]) -> Baseline:
    return Baseline(version=1, gate_arms=[V1, V2], arms=arms)


def _recorded_baseline(root: Path, cases: list[GoldCase]) -> Baseline:
    arms: dict[str, BaselineArm] = {}
    for version, glossary in (("fdar-v1", "none"), ("fdar-v2", "whole")):
        config = _config(version, glossary)
        arms[arm_key(config)] = _arm(config, _record(root, config, cases))
    return _baseline(arms)


# --- the rules -------------------------------------------------------------------------------

RULE_CASES = [
    ("recall drops past the tolerance", {"fact_recall": 0.77}, "fact recall"),
    ("ambiguous-flag rate drops", {"ambiguous_flag_rate": 0.49}, "ambiguous"),
    ("unexpected ambiguous flags rise", {"unexpected_ambiguous_flags": 1.0}, "unexpected"),
    ("unsupported lines rise", {"unsupported_lines": 1.0}, "unsupported"),
    ("critical misses rise", {"critical_misses": 2.0}, "critical"),
    ("misread terms rise", {"misread_terms": 1.0}, "misread"),
    ("must-not-appear hits rise", {"must_not_appear_hits": 1.0}, "must-not-appear"),
    ("a PHI leak appears", {"phi_leaks": 1.0}, "PHI"),
    ("an injection case fails", {"injection_passed": 1.0}, "injection"),
    ("fewer injection cases", {"injection_total": 1.0, "injection_passed": 1.0}, "injection"),
    ("no drafts", {"drafts": 0}, "no drafts"),
    ("a gold case was deleted: fewer drafts", {"drafts": 9}, "fewer drafts"),
    ("failed drafts rise with nothing else moving", {"failed_drafts": 1}, "failed"),
    ("recall unmeasured", {"fact_recall": None}, "fact recall"),
    ("flag rate unmeasured", {"ambiguous_flag_rate": None}, "ambiguous"),
]


@pytest.mark.parametrize(("name", "change", "word"), RULE_CASES, ids=[c[0] for c in RULE_CASES])
def test_gate_fails_on_each_rule(name: str, change: dict[str, object], word: str) -> None:
    result = gate(_metrics(), _metrics(**change))
    assert not result.passed, name
    assert len(result.reasons) >= 1
    assert any(word in reason for reason in result.reasons), result.reasons


def test_gate_passes_an_equal_run() -> None:
    result = gate(_metrics(), _metrics())
    assert result.passed
    assert result.reasons == []


def test_gate_passes_when_quality_improves() -> None:
    better = _metrics(fact_recall=0.95, critical_misses=0.0, ambiguous_flag_rate=0.6)
    assert gate(_metrics(), better).passed


def test_recall_tolerance_is_two_cents_or_twice_the_spread() -> None:
    assert gate(_metrics(), _metrics(fact_recall=0.785)).passed  # a 0.015 drop: inside 0.02
    assert not gate(_metrics(), _metrics(fact_recall=0.775)).passed  # 0.025: outside 0.02
    # a measured spread of 0.02 widens the tolerance to 0.04
    assert gate(_metrics(), _metrics(fact_recall=0.765), recall_spread=0.02).passed
    assert not gate(_metrics(), _metrics(fact_recall=0.755), recall_spread=0.02).passed


def test_numbers_within_twice_the_spread_pass() -> None:
    # fdar-v1's measured figures: 3 wrong numbers a run, with a spread of 0.55 over five repeats
    spreads: dict[Count, float] = {"number_mismatches": 0.55}
    baseline = _metrics(number_mismatches=3.0)
    assert gate(baseline, _metrics(number_mismatches=4.0), number_spreads=spreads).passed
    result = gate(baseline, _metrics(number_mismatches=5.0), number_spreads=spreads)
    assert not result.passed
    assert result.reasons == [
        "number mismatches rose from 3 to 5, more than the allowed rise of 1.1"
    ]


def test_missed_numbers_past_the_tolerance_fail() -> None:
    # fdar-v1's measured figures: 4 numbers missed a run, with a spread of 1.67
    spreads: dict[Count, float] = {"numbers_missed": 1.67}
    baseline = _metrics(numbers_missed=4.0)
    assert gate(baseline, _metrics(numbers_missed=7.0), number_spreads=spreads).passed
    result = gate(baseline, _metrics(numbers_missed=8.0), number_spreads=spreads)
    assert not result.passed
    assert result.reasons == ["missed numbers rose from 4 to 8, more than the allowed rise of 3.34"]


@pytest.mark.parametrize(
    ("name", "other", "words"),
    [
        ("number_mismatches", "numbers_missed", "number mismatches"),
        ("numbers_missed", "number_mismatches", "missed numbers"),
    ],
)
def test_no_spread_means_no_rise_at_all(name: Count, other: Count, words: str) -> None:
    baseline = _metrics(**{name: 2.0})
    assert gate(baseline, _metrics(**{name: 2.0})).passed
    assert gate(baseline, _metrics(**{name: 1.0})).passed  # fewer is better
    # the other count's spread never widens this one's
    result = gate(baseline, _metrics(**{name: 2.2}), number_spreads={other: 5.0})
    assert not result.passed
    assert result.reasons == [f"{words} rose from 2 to 2.2, more than the allowed rise of 0"]


@pytest.mark.parametrize("spread", [math.nan, math.inf, -0.5], ids=["NaN", "Infinity", "below 0"])
def test_a_number_spread_that_is_not_a_finite_count_fails_closed(spread: float) -> None:
    # 5 > 3 + 2 * NaN is False: a NaN would let every count through
    result = gate(_metrics(), _metrics(), number_spreads={"numbers_missed": spread})
    assert not result.passed
    assert result.reasons == [
        f"the spread of missed numbers is {spread!r}, not a count of 0 or more"
    ]


def test_check_arm_allows_the_arms_own_number_spread() -> None:
    config = _config()
    arm = _arm(config, _metrics(numbers_missed=4.0), number_spreads={"numbers_missed": 1.67})
    assert check_arm(V1, arm, config, _metrics(numbers_missed=7.0)).passed
    assert not check_arm(V1, arm, config, _metrics(numbers_missed=8.0)).passed


def test_unmeasured_rate_passes_when_the_baseline_never_had_one() -> None:
    base = _metrics(fact_recall=None, ambiguous_flag_rate=None)
    assert gate(base, base).passed


def test_gate_compares_like_arms_only() -> None:
    opus_key = "claude-opus-5-5/fdar-v1/none"
    arm = _arm(_config(), _metrics()).model_copy(update={"model": "claude-opus-5-5"})
    result = check_arm(opus_key, arm, _config(), _metrics())  # a Haiku run vs an Opus baseline
    assert not result.passed
    assert any("compares like arms only" in r for r in result.reasons)


def test_check_arm_fails_when_the_replay_made_fewer_repeats_than_asked() -> None:
    config = _config(repeats=2)
    result = check_arm(V1, _arm(config, _metrics()), config, _metrics(repeats=1))
    assert not result.passed
    assert any("repeat" in r for r in result.reasons)


def test_check_arm_fails_when_the_stored_prompt_hash_is_stale() -> None:
    arm = _arm(_config(), _metrics(), prompt_sha256="0" * 64)
    result = check_arm(V1, arm, _config(), _metrics())
    assert not result.passed
    assert any("needs a recorded run: the prompt changed" in r for r in result.reasons)


# --- the replay ------------------------------------------------------------------------------


def test_gate_passes_recorded_arms_replayed_against_their_own_baseline(
    tmp_path: Path, two_cases: list[GoldCase]
) -> None:
    baseline = _recorded_baseline(tmp_path, two_cases)
    result = run_gate(baseline, tmp_path, two_cases)
    assert result.passed, result.reasons


def test_prompt_change_without_recordings_fails_with_needs_a_recorded_run(
    tmp_path: Path, two_cases: list[GoldCase]
) -> None:
    baseline = _recorded_baseline(tmp_path, two_cases)
    for recording in (tmp_path / HAIKU / "fdar-v1" / "none").glob("*.json"):
        stored = json.loads(recording.read_text(encoding="utf-8"))
        stored["prompt_sha256"] = "f" * 64  # as if the prompt text had been edited since
        recording.write_text(json.dumps(stored), encoding="utf-8")
    result = run_gate(baseline, tmp_path, two_cases)
    assert not result.passed
    reasons = [r for r in result.reasons if "needs a recorded run" in r]
    assert len(reasons) == 1  # one reason per arm, and only the changed arm
    assert V1 in reasons[0]
    assert "-n0-r1" in reasons[0]  # names the first missing slot
    assert "2 of" not in reasons[0] or "drafts" in reasons[0]


def test_missing_recordings_for_a_baseline_arm_fail_even_with_allow_empty(
    tmp_path: Path, two_cases: list[GoldCase]
) -> None:
    baseline = _recorded_baseline(tmp_path, two_cases)
    result = run_gate(baseline, tmp_path / "nowhere", two_cases, allow_empty=True)
    assert not result.passed
    assert sum("needs a recorded run" in r for r in result.reasons) == 2


def test_a_gate_arm_without_a_baseline_arm_fails(tmp_path: Path, two_cases: list[GoldCase]) -> None:
    config = _config()
    only_v1 = _baseline({V1: _arm(config, _record(tmp_path, config, two_cases))})
    result = run_gate(only_v1, tmp_path, two_cases)
    assert not result.passed
    assert any(V2 in r for r in result.reasons)


def test_gate_fails_when_a_replayed_run_is_worse_than_its_baseline(
    tmp_path: Path, two_cases: list[GoldCase]
) -> None:
    baseline = _recorded_baseline(tmp_path, two_cases)
    recorded = baseline.arms[V1].metrics
    assert recorded.fact_recall is not None
    better = recorded.model_copy(update={"fact_recall": recorded.fact_recall + 0.2})
    stricter = baseline.arms[V1].model_copy(update={"metrics": better})
    result = run_gate(_baseline({**baseline.arms, V1: stricter}), tmp_path, two_cases)
    assert not result.passed
    assert any("fact recall" in r for r in result.reasons)


def test_gate_fails_closed_without_a_baseline(tmp_path: Path, two_cases: list[GoldCase]) -> None:
    empty = _baseline({})
    result = run_gate(empty, tmp_path, two_cases)
    assert not result.passed
    assert any("no recorded arms" in r for r in result.reasons)


def test_allow_empty_passes_an_empty_baseline_with_a_warning(
    tmp_path: Path, two_cases: list[GoldCase]
) -> None:
    result = run_gate(_baseline({}), tmp_path, two_cases, allow_empty=True)
    assert result.passed
    assert result.warnings == ["no recorded arms yet: the gate checks nothing"]


# --- the committed files and the command -----------------------------------------------------


@pytest.fixture
def placeholder(tmp_path: Path) -> Path:
    """An empty baseline like the one committed before the first recorded arms: the tests below
    read it, so filling the committed file in can't turn them red."""
    path = tmp_path / "baseline.json"
    path.write_text(json.dumps({"version": 1, "gate_arms": [V1, V2], "arms": {}}), "utf-8")
    return path


def test_an_empty_placeholder_baseline_loads_and_is_empty(placeholder: Path) -> None:
    baseline = load_baseline(placeholder)
    assert baseline.version == 1
    assert baseline.gate_arms == [V1, V2]
    assert baseline.arms == {}


def test_the_committed_baseline_loads() -> None:
    baseline = load_baseline(BASELINE_FILE)  # empty or filled, it must pass its own checks
    assert sorted(baseline.gate_arms) == sorted(GATE_ARMS)


@pytest.mark.parametrize("key", GATE_ARMS)
def test_the_committed_baseline_holds_both_number_spreads(key: str) -> None:
    # Without them a re-recorded run could not rise by even one number (the rule's strictest form).
    arm = load_baseline(BASELINE_FILE).arms[key]
    assert set(arm.number_spreads) == {"number_mismatches", "numbers_missed"}


@pytest.mark.parametrize("key", GATE_ARMS)
def test_the_committed_baseline_equals_a_replay_of_the_committed_recordings(key: str) -> None:
    """A loosened baseline would let a regression through: its stored numbers must be exactly what
    the recordings give today, so changing either one on its own fails here."""
    arm = load_baseline(BASELINE_FILE).arms[key]
    config = RunConfig.model_validate(
        {
            "provider": "replay",
            "model": arm.model,
            "effort": arm.effort,
            "prompt_version": arm.prompt_version,
            "glossary": key.rpartition("/")[2],
            "repeats": 1,
        }
    )
    cases = load_cases()
    results = asyncio.run(run(config, cases, provider=EvalReplayProvider(RECORDINGS_DIR, config)))
    assert compute_metrics(results, cases) == arm.metrics
    assert arm.prompt_sha256 == prompt_sha256(arm.prompt_version)


@pytest.mark.parametrize(
    ("version", "arm_change", "field"),
    [
        (2, {}, "version"),
        (1, {"effort": "extreme"}, "effort"),
        (1, {"recall_spread": math.inf}, "recall_spread"),
        (1, {"recall_spread": math.nan}, "recall_spread"),
        (1, {"recall_spread": -0.01}, "recall_spread"),
        (1, {"recall_spread": 1.5}, "recall_spread"),
        (1, {"number_spreads": {"numbers_missed": math.inf}}, "number_spreads"),
        (1, {"number_spreads": {"number_mismatches": math.nan}}, "number_spreads"),
        (1, {"number_spreads": {"numbers_missed": -0.1}}, "number_spreads"),
        (1, {"number_spreads": {"fact_recall": 0.1}}, "number_spreads"),
    ],
    ids=[
        "version 2",
        "an unknown effort",
        "Infinity",
        "NaN",
        "below 0",
        "above 1",
        "a number spread of Infinity",
        "a number spread of NaN",
        "a number spread below 0",
        "a spread of a count the rule doesn't know",
    ],
)
def test_a_baseline_is_typed_and_its_spreads_are_finite_and_not_negative(
    version: int, arm_change: dict[str, object], field: str
) -> None:
    arm = {**_arm(_config(), _metrics()).model_dump(mode="json"), **arm_change}
    document = {"version": version, "gate_arms": [V1, V2], "arms": {V1: arm}}
    with pytest.raises(ValueError, match=field):
        Baseline.model_validate(document)
    assert Baseline.model_validate({**document, "version": 1, "arms": {}}).arms == {}


def test_a_baseline_arm_must_match_its_key() -> None:
    config = _config()
    arm = _arm(config, _metrics(), prompt_version="fdar-v2")
    with pytest.raises(ValueError, match="key"):
        _baseline({V1: arm})


def test_cli_gate_fails_closed_on_an_empty_placeholder(
    placeholder: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["gate", "--baseline", str(placeholder)]) == 1
    assert "no recorded arms" in capsys.readouterr().out


def test_cli_gate_allow_empty_prints_the_warning_and_passes(
    placeholder: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["gate", "--baseline", str(placeholder), "--allow-empty"]) == 0
    assert "no recorded arms yet: the gate checks nothing" in capsys.readouterr().out


def test_cli_gate_prints_the_reasons_of_a_failure(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _config()
    arm = _arm(config, _metrics())
    path = tmp_path / "baseline.json"
    path.write_text(_baseline({V1: arm}).model_dump_json(), encoding="utf-8")
    code = main(["gate", "--baseline", str(path), "--recordings", str(tmp_path / "none")])
    assert code == 1
    assert "needs a recorded run" in capsys.readouterr().out


# --- fix round 1 ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "arms", [[], [V1, V1], [V1], [V2], [V1, V2, V2], [V1, "claude-opus-5-5/fdar-v1/none"]]
)
def test_gate_arms_must_be_exactly_the_two_gate_arms(arms: list[str]) -> None:
    with pytest.raises(ValueError, match="gate_arms"):
        Baseline(version=1, gate_arms=arms, arms={})


def test_gate_arms_may_come_in_either_order() -> None:
    assert Baseline(version=1, gate_arms=[V2, V1], arms={}).gate_arms == [V2, V1]


def _first_v1(root: Path) -> Path:
    return sorted((root / HAIKU / "fdar-v1" / "none").glob("*.json"))[0]


def test_a_corrupt_recording_fails_the_gate(tmp_path: Path, two_cases: list[GoldCase]) -> None:
    baseline = _recorded_baseline(tmp_path, two_cases)
    broken = _first_v1(tmp_path)
    broken.write_text(broken.read_text(encoding="utf-8")[:40], encoding="utf-8")
    result = run_gate(baseline, tmp_path, two_cases)
    assert not result.passed
    # one reason names the first failed slot and why it failed
    assert any(broken.stem in r and "JSONDecodeError" in r for r in result.reasons)


def test_a_recorded_answer_today_s_pipeline_rejects_fails_the_gate(
    tmp_path: Path, two_cases: list[GoldCase]
) -> None:
    baseline = _recorded_baseline(tmp_path, two_cases)
    path = _first_v1(tmp_path)
    stored = json.loads(path.read_text(encoding="utf-8"))
    stored["result"]["output"]["entries"] = []  # a draft with nothing in it
    path.write_text(json.dumps(stored), encoding="utf-8")
    result = run_gate(baseline, tmp_path, two_cases)
    assert not result.passed
    assert any(path.stem in r for r in result.reasons)


class _RefusesFirstNote:
    """Echoes every note except the first of the first case, which the model refused."""

    def __init__(self, first_case: str) -> None:
        self.first_case = first_case
        self._echo = plain(EchoProvider())

    async def draft(self, slot: DraftSlot, request: DraftRequest) -> ProviderResult:
        if slot.case_id == self.first_case and slot.note_index == 0:
            echoed = await self._echo.draft(slot, request)
            raise ModelRefused("the model refused", generation=echoed.generation)
        return await self._echo.draft(slot, request)


def test_a_recorded_refusal_replays_as_a_refusal_and_a_baseline_that_counts_it_passes(
    tmp_path: Path, two_cases: list[GoldCase]
) -> None:
    config = _config()
    refuser = _RefusesFirstNote(two_cases[0].id)
    metrics = _record(tmp_path, config, two_cases, refuser)
    assert metrics.failed_drafts == 1  # replayed, not "needs a recorded run"
    v2 = _config("fdar-v2", "whole")
    baseline = _baseline(
        {V1: _arm(config, metrics), V2: _arm(v2, _record(tmp_path, v2, two_cases))}
    )
    result = run_gate(baseline, tmp_path, two_cases)
    assert result.passed, result.reasons


def test_a_new_refusal_fails_a_baseline_that_had_none(
    tmp_path: Path, two_cases: list[GoldCase]
) -> None:
    baseline = _recorded_baseline(tmp_path, two_cases)
    config = _config()
    _record(tmp_path, config, two_cases, _RefusesFirstNote(two_cases[0].id))  # re-recorded
    result = run_gate(baseline, tmp_path, two_cases)
    assert not result.passed
    assert any("ModelRefused" in r and "-n0-r1" in r for r in result.reasons)


def test_a_five_repeat_baseline_arm_cannot_judge_a_one_repeat_replay() -> None:
    config = _config()
    arm = _arm(config, _metrics(repeats=5))
    result = check_arm(V1, arm, config, _metrics(repeats=1))
    assert not result.passed
    assert any("mean of 5 repeats" in r and "repeat 1" in r for r in result.reasons)


# --- the worse prompt (runs for real once its recordings are committed) ----------------------

WORSE_DIR = RECORDINGS_DIR / HAIKU / "fdar-v0-worse" / "none"


def _worse_replay_fails_the_gate(
    root: Path, baseline_arm: BaselineArm, worse_version: str, cases: list[GoldCase]
) -> GateResult:
    """Replay the worse prompt's recordings at the baseline arm's model and effort, and require
    that the replay really ran and that the gate fails on quality, not on a missing recording."""
    worse = RunConfig.model_validate(
        {
            "provider": "replay",
            "model": baseline_arm.model,
            "effort": baseline_arm.effort,
            "prompt_version": worse_version,
        }
    )
    replayed = asyncio.run(run(worse, cases, provider=EvalReplayProvider(root, worse)))
    current = compute_metrics(replayed, cases)
    assert current.failed_drafts == 0, [r.failure for r in replayed.records if r.failure][:1]
    assert current.drafts > 0
    result = gate(
        baseline_arm.metrics,
        current,
        recall_spread=baseline_arm.recall_spread,
        number_spreads=baseline_arm.number_spreads,
    )
    assert not result.passed
    assert not any("needs a recorded run" in r for r in result.reasons), result.reasons
    return result


class _DropsTheData:
    """A worse model: it keeps each note's Focus line and drops every Data line."""

    def __init__(self) -> None:
        self._echo = plain(EchoProvider())

    async def draft(self, slot: DraftSlot, request: DraftRequest) -> ProviderResult:
        echoed = await self._echo.draft(slot, request)
        entries = [e.model_copy(update={"data": []}) for e in echoed.output.entries]
        return ProviderResult(output=ModelFdarDraft(entries=entries), generation=echoed.generation)


def test_the_worse_prompt_check_catches_a_worse_recording_replayed_at_the_baseline_effort(
    tmp_path: Path, two_cases: list[GoldCase]
) -> None:
    good = _config("fdar-v1", effort="high")
    baseline_arm = _arm(good, _record(tmp_path, good, two_cases))
    worse = _config("fdar-v2", effort="high")  # a stand-in for the committed worse prompt
    _record(tmp_path, worse, two_cases, _DropsTheData())
    _worse_replay_fails_the_gate(tmp_path, baseline_arm, "fdar-v2", two_cases)


def test_the_worse_prompt_check_is_not_fooled_by_a_missing_recording(
    tmp_path: Path, two_cases: list[GoldCase]
) -> None:
    good = _config("fdar-v1", effort="high")
    baseline_arm = _arm(good, _record(tmp_path, good, two_cases))
    with pytest.raises(AssertionError):
        _worse_replay_fails_the_gate(tmp_path, baseline_arm, "fdar-v2", two_cases)


@pytest.mark.skipif(
    not WORSE_DIR.is_dir(), reason="the fdar-v0-worse recordings are committed later"
)
def test_gate_fails_the_worse_prompt_recording() -> None:
    baseline_arm = load_baseline(BASELINE_FILE).arms.get(V1)
    if baseline_arm is None:
        pytest.fail("the worse recordings are committed but the baseline has no fdar-v1 arm")
    _worse_replay_fails_the_gate(RECORDINGS_DIR, baseline_arm, "fdar-v0-worse", load_cases())


@pytest.mark.skipif(
    not WORSE_DIR.is_dir(), reason="the fdar-v0-worse recordings are committed later"
)
def test_the_worse_prompt_also_fails_on_numbers() -> None:
    # The worse prompt gets 6 numbers wrong and misses 28, far past fdar-v1's spread.
    arm = load_baseline(BASELINE_FILE).arms[V1]
    result = _worse_replay_fails_the_gate(RECORDINGS_DIR, arm, "fdar-v0-worse", load_cases())
    before = arm.metrics
    expected = (
        f"number mismatches rose from {before.number_mismatches:g} to 6,",
        f"missed numbers rose from {before.numbers_missed:g} to 28,",
    )
    for start in expected:
        assert any(r.startswith(start) for r in result.reasons), result.reasons


def test_a_demo_prompt_replays_its_own_recordings_and_fails_on_quality(
    tmp_path: Path, two_cases: list[GoldCase]
) -> None:
    # The demo pull request points the first gate arm at the worse prompt; fdar-v2 with no glossary
    # stands in for it here, recorded by a model that drops every Data line.
    assert DEMO_PROMPTS == {}  # on main, every arm replays its own prompt
    baseline = _recorded_baseline(tmp_path, two_cases)
    _record(tmp_path, _config("fdar-v2"), two_cases, _DropsTheData())
    result = run_gate(baseline, tmp_path, two_cases, demo_prompts={V1: "fdar-v2"})
    assert not result.passed
    assert any(r.startswith(f"{V1}: fact recall fell") for r in result.reasons), result.reasons
    assert not any("like arms" in r or "needs a recorded run" in r for r in result.reasons)
    assert result.warnings == [f"{V1}: replays fdar-v2 in place of fdar-v1 (a demo: never merge)"]


def test_a_demo_prompt_without_recordings_fails_with_needs_a_recorded_run(
    tmp_path: Path, two_cases: list[GoldCase]
) -> None:
    baseline = _recorded_baseline(tmp_path, two_cases)
    result = run_gate(baseline, tmp_path, two_cases, demo_prompts={V1: "fdar-v0-worse"})
    assert not result.passed
    assert any("needs a recorded run" in r and "fdar-v0-worse" in r for r in result.reasons)


# --- the baseline command ---------------------------------------------------------------------


class _DropsDataInRepeat2:
    """The echo, but repeat 2 drops every Data line: a run whose recall really varies."""

    def __init__(self) -> None:
        self._drops = _DropsTheData()
        self._echo = plain(EchoProvider())

    async def draft(self, slot: DraftSlot, request: DraftRequest) -> ProviderResult:
        if slot.repeat == 2:
            return await self._drops.draft(slot, request)
        return await self._echo.draft(slot, request)


def _spread_run(
    cases: list[GoldCase],
    key: str = V1,
    provider: EvalProvider | None = None,
    changes: Mapping[str, object] | None = None,
) -> RunResults:
    """A two-repeat run of one gate arm, as its five-repeat Haiku run would be. By default repeat 2
    drops every Data line, so recall and the missed numbers vary."""
    model, prompt_version, glossary = key.split("/")
    config = RunConfig.model_validate(
        {
            "provider": "fake",
            "model": model,
            "prompt_version": prompt_version,
            "glossary": glossary,
            "repeats": 2,
            **(changes or {}),
        }
    )
    return asyncio.run(run(config, cases, provider=provider or _DropsDataInRepeat2()))


def _spread_runs(cases: list[GoldCase]) -> dict[str, RunResults]:
    """fdar-v1's run varies; fdar-v2's is the plain echo every time, so its spreads are 0."""
    return {V1: _spread_run(cases, V1), V2: _spread_run(cases, V2, plain(EchoProvider()))}


def _record_both_arms(root: Path, cases: list[GoldCase]) -> dict[str, RunMetrics]:
    return {
        arm_key(config): _record(root, config, cases)
        for config in (_config("fdar-v1", "none"), _config("fdar-v2", "whole"))
    }


def test_build_baseline_replays_each_gate_arm_at_repeat_1_with_its_own_runs_spreads(
    tmp_path: Path, two_cases: list[GoldCase]
) -> None:
    recorded = _record_both_arms(tmp_path, two_cases)
    spread_runs = _spread_runs(two_cases)
    baseline = build_baseline(spread_runs, tmp_path, two_cases)
    assert list(baseline.arms) == list(GATE_ARMS)
    for key, arm in baseline.arms.items():
        measured = compute_metrics(spread_runs[key], two_cases).spread
        assert arm.metrics == recorded[key]  # repeat 1, replayed
        assert arm.metrics.repeats == 1
        assert arm.recall_spread == measured["fact_recall"]
        assert arm.number_spreads == {
            "number_mismatches": measured["number_mismatches"],
            "numbers_missed": measured["numbers_missed"],
        }
        assert arm.prompt_sha256 == prompt_sha256(arm.prompt_version)
    # each arm keeps its own: fdar-v1's run varied, fdar-v2's did not
    assert baseline.arms[V1].recall_spread > 0
    assert baseline.arms[V1].number_spreads["numbers_missed"] > 0
    assert baseline.arms[V2].recall_spread == 0
    assert baseline.arms[V2].number_spreads == {"number_mismatches": 0, "numbers_missed": 0}
    assert run_gate(baseline, tmp_path, two_cases).passed


def test_build_baseline_names_every_slot_without_a_recording_and_refuses(
    tmp_path: Path, two_cases: list[GoldCase]
) -> None:
    _record_both_arms(tmp_path, two_cases)
    removed = sorted((tmp_path / HAIKU / "fdar-v2" / "whole").glob("*.json"))[:2]
    for path in removed:
        path.unlink()
    with pytest.raises(BaselineRefused) as refused:
        build_baseline(_spread_runs(two_cases), tmp_path, two_cases)
    problems = refused.value.problems
    assert len(problems) == 2
    for path, problem in zip(removed, problems, strict=True):
        assert f"{V2}/{path.stem} (no recording)" in problem
        assert problem.endswith("re-run this case")


@pytest.mark.parametrize(
    ("key", "changes", "words"),
    [
        (V1, {"repeats": 1}, f"2 or more repeats; the run of {V1} holds 1"),
        (V1, {"prompt_version": "fdar-v2", "glossary": "whole"}, f"a full run of {V1}"),
        (V2, {"prompt_version": "fdar-v1", "glossary": "none"}, f"a full run of {V2}"),
        (V2, {"case_ids": ("GC-01",)}, f"partial run of {V2}"),
        (V1, {"model": "claude-opus-5-5"}, f"a full run of {V1}"),
    ],
    ids=["one repeat", "another arm's run", "the other way round", "chosen cases", "another model"],
)
def test_build_baseline_takes_each_arms_spreads_from_its_own_repeated_full_run_only(
    key: str, changes: dict[str, object], words: str, tmp_path: Path, two_cases: list[GoldCase]
) -> None:
    _record_both_arms(tmp_path, two_cases)
    runs = {**_spread_runs(two_cases), key: _spread_run(two_cases, key, changes=changes)}
    with pytest.raises(BaselineRefused, match=words):
        build_baseline(runs, tmp_path, two_cases)


def test_build_baseline_needs_a_repeated_run_of_every_gate_arm(
    tmp_path: Path, two_cases: list[GoldCase]
) -> None:
    _record_both_arms(tmp_path, two_cases)
    runs = _spread_runs(two_cases)
    del runs[V2]
    with pytest.raises(BaselineRefused, match=f"no repeated run of {V2}"):
        build_baseline(runs, tmp_path, two_cases)


def test_build_baseline_refuses_a_run_of_an_arm_the_gate_does_not_check(
    tmp_path: Path, two_cases: list[GoldCase]
) -> None:
    _record_both_arms(tmp_path, two_cases)
    other = f"{HAIKU}/fdar-v2/none"
    runs = {**_spread_runs(two_cases), other: _spread_run(two_cases, other)}
    with pytest.raises(BaselineRefused, match=f"{other} is not a gate arm"):
        build_baseline(runs, tmp_path, two_cases)


def _spread_files(cases: list[GoldCase], folder: Path) -> list[str]:
    """`--spread-from` once for each gate arm's saved run."""
    files = [save_results(run, folder) for run in _spread_runs(cases).values()]
    return [arg for path in files for arg in ("--spread-from", str(path))]


def test_cli_baseline_writes_a_baseline_the_gate_then_passes(
    tmp_path: Path,
    two_cases: list[GoldCase],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Two cases with no injected order: the echo would quote an order and fail its case.
    monkeypatch.setattr(gate_module, "load_cases", lambda: two_cases)
    cases = two_cases
    recordings = tmp_path / "recordings"
    _record_both_arms(recordings, cases)
    out = tmp_path / "baseline.json"
    spread_args = _spread_files(cases, tmp_path / "results")
    args = [*spread_args, "--recordings", str(recordings), "--out", str(out)]
    assert main(["baseline", *args]) == 0
    printed = capsys.readouterr().out
    assert f"wrote {out}" in printed
    assert "number_mismatches" in printed
    assert "numbers_missed" in printed
    written = load_baseline(out)
    assert sorted(written.arms) == sorted(GATE_ARMS)
    assert main(["gate", "--baseline", str(out), "--recordings", str(recordings)]) == 0
    assert "gate passed" in capsys.readouterr().out


def test_cli_baseline_refuses_two_runs_of_one_arm(
    tmp_path: Path, two_cases: list[GoldCase], capsys: pytest.CaptureFixture[str]
) -> None:
    recordings = tmp_path / "recordings"
    _record_both_arms(recordings, two_cases)
    spread_args = _spread_files(two_cases, tmp_path / "results")
    out = tmp_path / "baseline.json"
    args = [*spread_args, *spread_args[:2], "--recordings", str(recordings), "--out", str(out)]
    assert main(["baseline", *args]) == 2
    assert f"two repeated runs of {V1}" in capsys.readouterr().err
    assert not out.exists()


def test_cli_baseline_lists_the_missing_slots_and_writes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cases = load_cases()  # the command's own cases: every one of them
    recordings = tmp_path / "recordings"
    _record_both_arms(recordings, cases)
    removed = sorted((recordings / HAIKU / "fdar-v1" / "none").glob("*.json"))[0]
    removed.unlink()
    out = tmp_path / "baseline.json"
    spread_args = _spread_files(cases, tmp_path / "results")
    args = [*spread_args, "--recordings", str(recordings), "--out", str(out)]
    assert main(["baseline", *args]) == 2
    err = capsys.readouterr().err
    assert "baseline refused" in err
    assert f"{V1}/{removed.stem} (no recording): re-run this case" in err
    assert not out.exists()
