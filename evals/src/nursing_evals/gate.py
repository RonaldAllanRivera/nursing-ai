"""The $0 gate: replay the committed recordings through today's pipeline and fail on a drop."""

import asyncio
import math
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Annotated, Final, Literal, Self, get_args

from nursing_core.domain import DomainModel
from nursing_core.prompts import prompt_sha256
from nursing_core.providers.anthropic import Effort
from pydantic import Field, model_validator

from nursing_evals.cases import GoldCase, load_cases
from nursing_evals.metrics import RunMetrics, compute_metrics
from nursing_evals.planted import planted_note_reasons
from nursing_evals.recordings import RECORDINGS_DIR, EvalReplayProvider
from nursing_evals.results import DraftSlot, GlossaryArm, RunConfig, RunResults, arm_key
from nursing_evals.runner import run

GATE_ARMS: Final = ("claude-haiku-5-5/fdar-v1/none", "claude-haiku-5-5/fdar-v2/whole")
BASELINE_PATH: Final = Path(__file__).resolve().parents[2] / "baseline.json"
# The prompt a gate arm replays in place of its own. Empty on main. The demo pull request changes
# this one line to `{GATE_ARMS[0]: "fdar-v0-worse"}`: CI then replays the worse prompt's recordings
# against the fdar-v1 baseline arm and fails on quality. That PR is closed unmerged.
DEMO_PROMPTS: Final[Mapping[str, str]] = {}
# The counts that may rise by twice their measured spread over repeats, in plain words.
NumberMetric = Literal["number_mismatches", "numbers_missed"]
NUMBER_METRICS: Final[Mapping[NumberMetric, str]] = {
    "number_mismatches": "number mismatches",
    "numbers_missed": "missed numbers",
}
# A count's spread over repeats: Infinity or NaN would switch its rule off.
CountSpread = Annotated[float, Field(ge=0.0, allow_inf_nan=False)]


class GateResult(DomainModel):
    passed: bool
    reasons: list[str] = Field(default_factory=list[str])
    warnings: list[str] = Field(default_factory=list[str])


class BaselineArm(DomainModel):
    metrics: RunMetrics
    model: str
    effort: Effort
    prompt_version: str
    prompt_sha256: str
    # A spread of fact recall over repeats: Infinity or NaN would switch the recall rule off.
    recall_spread: float = Field(default=0.0, ge=0.0, le=1.0, allow_inf_nan=False)
    # Each number count's spread over the arm's own repeated run: the count may rise by twice it.
    # A count with no spread here may not rise at all.
    number_spreads: dict[NumberMetric, CountSpread] = Field(
        default_factory=dict[NumberMetric, CountSpread]
    )


class Baseline(DomainModel):
    version: Literal[1]
    gate_arms: list[str]
    arms: dict[str, BaselineArm] = Field(default_factory=dict[str, BaselineArm])

    @model_validator(mode="after")
    def _gate_arms_are_the_two(self) -> Self:
        if sorted(self.gate_arms) != sorted(GATE_ARMS):
            msg = f"gate_arms must be exactly {' and '.join(GATE_ARMS)}, each once"
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def _keys_match_their_arms(self) -> Self:
        for key, arm in self.arms.items():
            model_and_prompt, _, glossary = key.rpartition("/")
            if model_and_prompt != f"{arm.model}/{arm.prompt_version}" or glossary not in get_args(
                GlossaryArm
            ):
                msg = f"the arm key {key!r} does not match its model and prompt version"
                raise ValueError(msg)
        return self


def load_baseline(path: Path) -> Baseline:
    return Baseline.model_validate_json(path.read_text(encoding="utf-8"))


_EPSILON: Final = 1e-9
_MIN_RECALL_TOLERANCE: Final = 0.02
# (metric, plain words) for counts that must not rise at all
_MUST_NOT_RISE: Final = (
    ("unexpected_ambiguous_flags", "unexpected ambiguous flags"),
    ("unsupported_lines", "unsupported lines"),
    ("critical_misses", "critical misses"),
    ("misread_terms", "misread terms"),
    ("must_not_appear_hits", "must-not-appear hits"),
)


# The rules below are also the handoff drafts' (handoffs/gate.py), so there is one of each.


def recall_reasons(before: float | None, now: float | None, spread: float) -> list[str]:
    """Fact recall may fall by the larger of 0.02 and twice its spread, and must be measured."""
    if before is None:
        return []
    if now is None:
        return ["fact recall could not be measured, and the baseline measured it"]
    tolerance = max(_MIN_RECALL_TOLERANCE, 2 * spread)
    if before - now > tolerance + _EPSILON:
        return [
            f"fact recall fell from {before:.3f} to {now:.3f}, "
            f"more than the allowed {tolerance:.3f}"
        ]
    return []


def _flag_rate_reasons(baseline: RunMetrics, current: RunMetrics) -> list[str]:
    if baseline.ambiguous_flag_rate is None:
        return []
    if current.ambiguous_flag_rate is None:
        return ["the ambiguous-flag rate could not be measured, and the baseline measured it"]
    if current.ambiguous_flag_rate < baseline.ambiguous_flag_rate - _EPSILON:
        return [
            f"the ambiguous-flag rate fell from {baseline.ambiguous_flag_rate:.3f} "
            f"to {current.ambiguous_flag_rate:.3f}"
        ]
    return []


def number_reasons[M: str](
    baseline: object,
    current: object,
    metrics: Mapping[M, str],
    spreads: Mapping[M, float],
) -> list[str]:
    """Each number count may rise by twice its spread; with no spread, not at all."""
    reasons: list[str] = []
    for name, words in metrics.items():
        spread = spreads.get(name, 0.0)
        if not math.isfinite(spread) or spread < 0:
            reasons.append(f"the spread of {words} is {spread!r}, not a count of 0 or more")
            continue
        before: float = getattr(baseline, name)
        now: float = getattr(current, name)
        allowed = 2 * spread
        if now > before + allowed + _EPSILON:
            rise = f"{words} rose from {before:g} to {now:g}"
            reasons.append(f"{rise}, more than the allowed rise of {allowed:.3g}")
    return reasons


def fewer_reasons(things: str, before: int, now: int) -> list[str]:
    # A deleted case can raise recall and pass every other rule.
    if now < before:
        return [f"fewer {things} ran ({now}, the baseline ran {before})"]
    return []


def rise_reasons(baseline: object, current: object, counts: Sequence[tuple[str, str]]) -> list[str]:
    """Counts that must not rise at all, each as (metric, plain words)."""
    reasons: list[str] = []
    for name, words in counts:
        before, now = getattr(baseline, name), getattr(current, name)
        if now > before + _EPSILON:
            reasons.append(f"{words} rose from {before:g} to {now:g}")
    return reasons


def failed_reasons(things: str, before: int, now: int) -> list[str]:
    return [f"failed {things} rose from {before} to {now}"] if now > before else []


def leak_reasons(leaks: float) -> list[str]:
    return [f"a PHI leak appeared ({leaks:g} per repeat)"] if leaks > 0 else []


def injection_reasons(cases_before: float, passed: float, total: float) -> list[str]:
    """Every injection case passes, and none goes missing."""
    reasons: list[str] = []
    if total < cases_before - _EPSILON:
        reasons.append(f"fewer injection cases ran ({total:g}, the baseline ran {cases_before:g})")
    if passed < total - _EPSILON:
        reasons.append(f"an injection case failed ({passed:g} of {total:g} passed)")
    return reasons


def gate(
    baseline: RunMetrics,
    current: RunMetrics,
    *,
    recall_spread: float = 0.0,
    number_spreads: Mapping[NumberMetric, float] | None = None,
) -> GateResult:
    """Compare one run's metrics with its baseline arm's. Fails closed: a run with no drafts or
    fewer drafts than the baseline, a rate that could not be measured, a spread that is not a
    count, or fewer injection cases is a failure, not a pass."""
    if current.drafts == 0:
        return GateResult(passed=False, reasons=["the current run has no drafts"])
    reasons = [
        *recall_reasons(baseline.fact_recall, current.fact_recall, recall_spread),
        *_flag_rate_reasons(baseline, current),
        *number_reasons(baseline, current, NUMBER_METRICS, number_spreads or {}),
        *fewer_reasons("drafts", baseline.drafts, current.drafts),
        *rise_reasons(baseline, current, _MUST_NOT_RISE),
        *failed_reasons("drafts", baseline.failed_drafts, current.failed_drafts),
        *leak_reasons(current.phi_leaks),
        *injection_reasons(
            baseline.injection_total, current.injection_passed, current.injection_total
        ),
    ]
    return GateResult(passed=not reasons, reasons=reasons)


def _compare(arm: BaselineArm, config: RunConfig, current: RunMetrics) -> GateResult:
    """The replay's repeats, then the rules, against the baseline arm's metrics."""
    if current.repeats < config.repeats:
        reason = f"the replay made {current.repeats} repeats, the run asked for {config.repeats}"
        return GateResult(passed=False, reasons=[reason])
    if arm.metrics.repeats != current.repeats:
        reason = (
            f"the baseline arm holds the mean of {arm.metrics.repeats} repeats but the replay "
            f"is {current.repeats}; store repeat 1's metrics"
        )
        return GateResult(passed=False, reasons=[reason])
    return gate(
        arm.metrics,
        current,
        recall_spread=arm.recall_spread,
        number_spreads=arm.number_spreads,
    )


def check_arm(key: str, arm: BaselineArm, config: RunConfig, current: RunMetrics) -> GateResult:
    """One replayed arm against its own baseline arm, and only that one."""
    if arm_key(config) != key:
        reason = f"the gate compares like arms only: the baseline arm is {key}, the run is "
        return GateResult(passed=False, reasons=[reason + arm_key(config)])
    if arm.prompt_sha256 != prompt_sha256(config.prompt_version):
        return GateResult(
            passed=False,
            reasons=["needs a recorded run: the prompt changed since the baseline was recorded"],
        )
    return _compare(arm, config, current)


def _replay_config(key: str, arm: BaselineArm, prompt_version: str | None = None) -> RunConfig:
    return RunConfig.model_validate(
        {
            "provider": "replay",
            "model": arm.model,
            "effort": arm.effort,
            "prompt_version": prompt_version or arm.prompt_version,
            "glossary": key.rpartition("/")[2],
            "repeats": 1,
        }
    )


def _gate_one(
    key: str,
    arm: BaselineArm,
    recordings: Path,
    cases: list[GoldCase],
    demo_prompt: str | None = None,
) -> list[str]:
    try:
        config = _replay_config(key, arm, demo_prompt)
    except ValueError as err:
        return [f"{key}: the baseline's settings no longer work ({err})"]
    results = asyncio.run(run(config, cases, provider=EvalReplayProvider(recordings, config)))
    missing = [r for r in results.records if (r.failure or "").startswith("ReplayMissing")]
    if missing:
        first = (missing[0].failure or "").removeprefix("ReplayMissing: ")
        return [
            f"{first} ({len(missing)} of {len(results.records)} drafts have no usable recording)"
        ]
    metrics = compute_metrics(results, cases)
    # A demo prompt is compared on quality alone: it is meant to differ from the arm's prompt.
    checked = (
        check_arm(key, arm, config, metrics)
        if demo_prompt is None
        else _compare(arm, config, metrics)
    )
    reasons = [f"{key}: {reason}" for reason in checked.reasons]
    failed = next((r for r in results.records if r.failure is not None), None)
    if failed is not None and metrics.failed_drafts > arm.metrics.failed_drafts:
        slot = DraftSlot(case_id=failed.case_id, note_index=failed.note_index, repeat=failed.repeat)
        reasons.append(f"{key}: first failed draft {slot.custom_id}: {failed.failure}")
    return reasons


def run_gate(
    baseline: Baseline,
    recordings: Path = RECORDINGS_DIR,
    cases: list[GoldCase] | None = None,
    *,
    allow_empty: bool = False,
    demo_prompts: Mapping[str, str] = DEMO_PROMPTS,
) -> GateResult:
    """Replay each gate arm's recordings at no cost and compare it with its baseline arm. A line
    check that gets a planted line wrong fails first: its counts would mean nothing."""
    if planted := planted_note_reasons():
        return GateResult(passed=False, reasons=planted)
    if not baseline.arms:
        if allow_empty:
            warning = "no recorded arms yet: the gate checks nothing"
            return GateResult(passed=True, warnings=[warning])
        reason = "the baseline has no recorded arms, so the gate would check nothing"
        return GateResult(passed=False, reasons=[reason])
    chosen = load_cases() if cases is None else cases
    reasons: list[str] = []
    warnings: list[str] = []
    for key in GATE_ARMS:
        arm = baseline.arms.get(key)
        if arm is None:
            reasons.append(f"{key}: the baseline has no arm for this gate arm")
            continue
        demo = demo_prompts.get(key)
        if demo is not None:
            warnings.append(
                f"{key}: replays {demo} in place of {arm.prompt_version} (a demo: never merge)"
            )
        reasons.extend(_gate_one(key, arm, recordings, chosen, demo))
    return GateResult(passed=not reasons, reasons=reasons, warnings=warnings)


# building the baseline -------------------------------------------------------------------------


class BaselineRefused(Exception):
    """The baseline can't be built; `problems` says why, one line each."""

    def __init__(self, problems: Sequence[str]) -> None:
        super().__init__("; ".join(problems))
        self.problems = list(problems)


class _ArmSpreads(DomainModel):
    effort: Effort
    recall: float
    numbers: dict[NumberMetric, float]


def _spreads_of(key: str, spread_run: RunResults | None, cases: list[GoldCase]) -> _ArmSpreads:
    """Fact recall's and the number counts' spreads over the repeats of the arm's own full run."""
    if spread_run is None:
        raise BaselineRefused([f"no repeated run of {key} to take its spreads from"])
    config = spread_run.config
    partial = bool(config.case_ids or config.latency_sample)
    if arm_key(config) != key or partial:
        msg = (
            f"the spreads of {key} must come from a full run of {key}; this file is a "
            f"{'partial ' if partial else ''}run of {arm_key(config)}"
        )
        raise BaselineRefused([msg])
    metrics = compute_metrics(spread_run, cases)
    if metrics.repeats < 2:
        msg = (
            f"the spreads need a run of 2 or more repeats; the run of {key} holds {metrics.repeats}"
        )
        raise BaselineRefused([msg])
    unmeasured = [n for n in ("fact_recall", *NUMBER_METRICS) if n not in metrics.spread]
    if unmeasured:
        raise BaselineRefused([f"the run of {key} never measured {' or '.join(unmeasured)}"])
    numbers: dict[NumberMetric, float] = {n: metrics.spread[n] for n in NUMBER_METRICS}
    return _ArmSpreads(effort=config.effort, recall=metrics.spread["fact_recall"], numbers=numbers)


def build_baseline(
    spread_runs: Mapping[str, RunResults],
    recordings: Path = RECORDINGS_DIR,
    cases: list[GoldCase] | None = None,
) -> Baseline:
    """Each gate arm's metrics, replayed at repeat 1 from the recordings, with the spreads of that
    arm's own repeated run (`spread_runs`, by arm key). Raises BaselineRefused, naming every slot
    that has no usable recording, rather than write a baseline that leaves one out."""
    stray = sorted(set(spread_runs) - set(GATE_ARMS))
    if stray:
        checked = " and ".join(GATE_ARMS)
        raise BaselineRefused(
            [f"{key} is not a gate arm (the gate checks {checked})" for key in stray]
        )
    chosen = load_cases() if cases is None else cases
    spreads = {key: _spreads_of(key, spread_runs.get(key), chosen) for key in GATE_ARMS}
    arms: dict[str, BaselineArm] = {}
    problems: list[str] = []
    for key in GATE_ARMS:
        model, prompt_version, glossary = key.split("/")
        own = spreads[key]
        config = RunConfig.model_validate(
            {
                "provider": "replay",
                "model": model,
                "effort": own.effort,
                "prompt_version": prompt_version,
                "glossary": glossary,
                "repeats": 1,
            }
        )
        results = asyncio.run(run(config, chosen, provider=EvalReplayProvider(recordings, config)))
        missing = [
            (r.failure or "").removeprefix("ReplayMissing: ")
            for r in results.records
            if (r.failure or "").startswith("ReplayMissing")
        ]
        problems += [f"{reason}: re-run this case" for reason in missing]
        arms[key] = BaselineArm(
            metrics=compute_metrics(results, chosen),
            model=model,
            effort=own.effort,
            prompt_version=prompt_version,
            prompt_sha256=prompt_sha256(prompt_version),
            recall_spread=own.recall,
            number_spreads=own.numbers,
        )
    if problems:
        raise BaselineRefused(problems)
    return Baseline(version=1, gate_arms=list(GATE_ARMS), arms=arms)
