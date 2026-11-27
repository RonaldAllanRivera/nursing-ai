"""The $0 gate: recorded runs replayed through today's pipeline, compared with a baseline."""

import asyncio
import json
from decimal import Decimal
from pathlib import Path

import pytest
from nursing_core.domain.errors import ModelRefused
from nursing_core.domain.model_output import DraftRequest, ModelFdarDraft, ProviderResult
from nursing_core.prompts import prompt_sha256
from nursing_evals.__main__ import main
from nursing_evals.cases import GoldCase, load_cases
from nursing_evals.echo import EchoProvider
from nursing_evals.gate import (
    Baseline,
    BaselineArm,
    check_arm,
    gate,
    load_baseline,
    run_gate,
)
from nursing_evals.metrics import RunMetrics, compute_metrics
from nursing_evals.recordings import RECORDINGS_DIR, EvalReplayProvider, RecordingProvider
from nursing_evals.results import DraftSlot, RunConfig, arm_key
from nursing_evals.runner import EvalProvider, plain, run

HAIKU = "claude-haiku-5-5"
V1 = f"{HAIKU}/fdar-v1/none"
V2 = f"{HAIKU}/fdar-v2/whole"
BASELINE_FILE = Path(__file__).resolve().parents[1] / "baseline.json"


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


def test_the_committed_placeholder_baseline_loads_and_is_empty() -> None:
    baseline = load_baseline(BASELINE_FILE)
    assert baseline.version == 1
    assert baseline.gate_arms == [V1, V2]
    assert baseline.arms == {}


def test_a_baseline_arm_must_match_its_key() -> None:
    config = _config()
    arm = _arm(config, _metrics(), prompt_version="fdar-v2")
    with pytest.raises(ValueError, match="key"):
        _baseline({V1: arm})


def test_cli_gate_fails_closed_on_the_committed_placeholder(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["gate", "--baseline", str(BASELINE_FILE)]) == 1
    assert "no recorded arms" in capsys.readouterr().out


def test_cli_gate_allow_empty_prints_the_warning_and_passes(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["gate", "--baseline", str(BASELINE_FILE), "--allow-empty"]) == 0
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
) -> None:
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
    result = gate(baseline_arm.metrics, current, recall_spread=baseline_arm.recall_spread)
    assert not result.passed
    assert not any("needs a recorded run" in r for r in result.reasons), result.reasons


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
