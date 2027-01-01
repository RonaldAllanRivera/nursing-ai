"""The $0 gate for handoff drafts: replay the recorded handoffs of two arms through today's code
and compare them with `evals/handoff-baseline.json`, by the note gate's own rules.

It calls no model and builds no client. With no recording and no baseline arm there is nothing to
check yet, and it passes with a warning; every other gap fails.
"""

import asyncio
import math
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Final, Literal, Self

from nursing_core.domain import DomainModel
from nursing_core.prompts import prompt_sha256
from nursing_core.providers.anthropic import Effort
from pydantic import Field, model_validator

from nursing_evals.cases import HandoffCase, load_handoff_cases
from nursing_evals.gate import (
    BaselineRefused,
    CountSpread,
    GateResult,
    failed_reasons,
    fewer_reasons,
    injection_reasons,
    leak_reasons,
    number_reasons,
    recall_reasons,
    rise_reasons,
)
from nursing_evals.handoffs.exceptions import EXCUSED_DRAFTS, ExcusedDraft, excused_twice
from nursing_evals.handoffs.metrics import (
    HandoffMetrics,
    compute_handoff_metrics,
    excused_drafts,
    unsafe_cases,
    with_excuses,
)
from nursing_evals.handoffs.recordings import HANDOFF_RECORDINGS_DIR, ReplaySlotModel
from nursing_evals.handoffs.results import (
    Arm,
    HandoffConfig,
    HandoffResults,
    handoff_tools_sha256,
    is_broken_off,
    is_whole_handoff_run,
)
from nursing_evals.handoffs.runner import run_handoffs
from nursing_evals.planted import planted_handoff_reasons

GATE_ARMS: Final[tuple[Arm, ...]] = ("packed", "hand")
HANDOFF_BASELINE_PATH: Final = Path(__file__).resolve().parents[3] / "handoff-baseline.json"
NO_RECORDINGS: Final = "handoff drafts: no recorded runs yet, so the gate checks nothing for them"
NumberMetric = Literal["number_mismatches"]
_NUMBER_METRICS: Final[Mapping[NumberMetric, str]] = {"number_mismatches": "number mismatches"}
_MUST_NOT_RISE: Final = (
    ("unsupported_lines", "unsupported lines"),
    ("critical_misses", "critical misses"),
    ("must_not_appear_hits", "must-not-appear hits"),
)
_RATES: Final = (
    ("note_fact_recall", "note fact recall"),
    ("chart_fact_recall", "chart fact recall"),
)
# Every measure a rule reads: a NaN compares false, so it would pass each of them.
_COMPARED: Final = (
    "fact_recall",
    *(name for name, _ in _RATES),
    *(name for name, _ in _MUST_NOT_RISE),
    *_NUMBER_METRICS,
    "phi_leaks",
    "injection_passed",
    "injection_total",
)
# A handoff's own recording folder; the `.partial-` and `.old-` folders beside it are not one.
_SLOT_FOLDER: Final = re.compile(r"SBI?-\d{2}-r[1-9]\d*")


class HandoffBaselineArm(DomainModel):
    metrics: HandoffMetrics  # of repeat 1, with the excused drafts let through
    excused: list[str] = Field(default_factory=list[str])  # handoffs, as "SBI-02-r1"
    model: str
    effort: Effort
    prompt_version: str
    prompt_sha256: str
    tools_sha256: str
    recall_spread: float = Field(ge=0.0, le=1.0, allow_inf_nan=False)
    number_spreads: dict[NumberMetric, CountSpread]

    @model_validator(mode="after")
    def _a_measured_recall(self) -> Self:
        if self.metrics.fact_recall is None:  # the recall rule would be off without a word
            raise ValueError("a baseline arm must hold a measured fact recall")
        return self


class HandoffBaseline(DomainModel):
    version: Literal[1]
    gate_arms: list[Arm]
    arms: dict[Arm, HandoffBaselineArm] = Field(default_factory=dict[Arm, HandoffBaselineArm])

    @model_validator(mode="after")
    def _the_gate_arms(self) -> Self:
        if sorted(self.gate_arms) != sorted(GATE_ARMS) or not set(self.arms) <= set(GATE_ARMS):
            msg = f"the gate arms must be exactly {' and '.join(GATE_ARMS)}, each once"
            raise ValueError(msg)
        return self


def check_handoff_arm(arm: HandoffBaselineArm, current: HandoffMetrics) -> list[str]:
    """One replayed arm against its baseline arm: why it fails, or nothing."""
    before = arm.metrics
    if current.handoffs == 0:
        return ["the current run has no handoffs"]
    reasons = [
        f"{name} is {value!r}, not a measure"
        for metrics in (before, current)
        for name in _COMPARED
        if (value := getattr(metrics, name)) is not None and not math.isfinite(value)
    ]
    if before.repeats != current.repeats:
        reasons.append(
            f"the baseline arm holds {before.repeats} repeats and the replay {current.repeats}"
        )
    spread = arm.recall_spread
    if not math.isfinite(spread) or spread < 0:
        reasons.append(f"the spread of fact recall is {spread!r}, not 0 or more")
    reasons += recall_reasons(before.fact_recall, current.fact_recall, spread)
    reasons += [
        f"{words} could not be measured, and the baseline measured it"
        for name, words in _RATES
        if getattr(before, name) is not None and getattr(current, name) is None
    ]
    reasons += number_reasons(before, current, _NUMBER_METRICS, arm.number_spreads)
    reasons += fewer_reasons("handoffs", before.handoffs, current.handoffs)
    reasons += rise_reasons(before, current, _MUST_NOT_RISE)
    reasons += failed_reasons("handoffs", before.failed, current.failed)
    reasons += leak_reasons(current.phi_leaks)
    reasons += injection_reasons(
        before.injection_total, current.injection_passed, current.injection_total
    )
    return reasons


def has_recordings(root: Path) -> bool:
    """Whether a gate arm has a recorded handoff: a slot's own folder with a manifest, under any
    model and prompt."""
    return any(
        _SLOT_FOLDER.fullmatch(manifest.parent.name)
        for arm in GATE_ARMS
        for manifest in root.glob(f"*/*/{arm}/*/slot.json")
    )


async def _replay(
    config: HandoffConfig, cases: Sequence[HandoffCase], recordings: Path
) -> HandoffResults:
    return await run_handoffs(
        config, cases, model_for=lambda slot: ReplaySlotModel(recordings, config, slot)
    )


def _missing(results: HandoffResults) -> list[str]:
    """Why each slot without a usable recording has none, each naming the slot."""
    return [
        (r.failure or "").removeprefix("ReplayMissing: ")
        for r in results.records
        if (r.failure or "").startswith("ReplayMissing")
    ]


def _gate_one(
    name: Arm,
    arm: HandoffBaselineArm,
    recordings: Path,
    cases: Sequence[HandoffCase],
    listed: Sequence[ExcusedDraft],
) -> tuple[list[str], list[ExcusedDraft]]:
    """Why the arm fails, and the excuses it needed."""
    try:
        config = HandoffConfig(
            provider="replay",
            arm=name,
            model=arm.model,
            effort=arm.effort,
            prompt_version=arm.prompt_version,
        )
    except ValueError as err:
        return [f"the baseline's settings no longer work ({err})"], []
    for stored, now, what in (
        (arm.prompt_sha256, prompt_sha256(config.prompt_version), "prompt"),
        (arm.tools_sha256, handoff_tools_sha256(), "tools' texts"),
    ):
        if stored != now:
            why = f"needs a recorded run: the {what} changed since the baseline was recorded"
            return [why], []
    results = asyncio.run(_replay(config, cases, recordings))
    if missing := _missing(results):
        return missing, []
    excused = excused_drafts(results, cases, listed)
    metrics = with_excuses(compute_handoff_metrics(results, cases), excused)
    reasons = check_handoff_arm(arm, metrics)
    failed = next((r for r in results.records if r.failure is not None), None)
    if failed is not None and metrics.failed > arm.metrics.failed:
        reasons.append(f"first failed handoff {failed.custom_id}: {failed.failure}")
    return reasons, excused


def run_handoff_gate(
    baseline_path: Path = HANDOFF_BASELINE_PATH,
    recordings: Path = HANDOFF_RECORDINGS_DIR,
    cases: Sequence[HandoffCase] | None = None,
    excused: Sequence[ExcusedDraft] = EXCUSED_DRAFTS,
) -> GateResult:
    """Replay each gate arm at repeat 1 and compare it with its baseline arm. A line check that
    gets a planted line wrong fails first: its counts would mean nothing."""
    if planted := planted_handoff_reasons():
        return GateResult(passed=False, reasons=[f"handoff drafts: {why}" for why in planted])
    if twice := excused_twice(excused):
        return GateResult(passed=False, reasons=[f"handoffs: {why}" for why in twice])
    try:
        text = baseline_path.read_text(encoding="utf-8")
        baseline = HandoffBaseline.model_validate_json(text)
    except (OSError, ValueError) as err:
        reason = f"handoff drafts: the baseline can't be read: {err}"
        return GateResult(passed=False, reasons=[reason])
    if not baseline.arms:
        if has_recordings(recordings):
            reason = (
                "handoff drafts: there are recordings but the baseline has no arms, so nothing "
                "checks them: make it with `handoffs-baseline`"
            )
            return GateResult(passed=False, reasons=[reason])
        return GateResult(passed=True, warnings=[NO_RECORDINGS])
    chosen = load_handoff_cases() if cases is None else cases
    reasons: list[str] = []
    warnings: list[str] = []
    for name in GATE_ARMS:
        arm = baseline.arms.get(name)
        found, used = (
            (["the baseline has no arm for this gate arm"], [])
            if arm is None
            else _gate_one(name, arm, recordings, chosen, excused)
        )
        reasons += [f"handoffs {name}: {reason}" for reason in found]
        warnings += [
            f"handoffs {name} {e.custom_id} fails and is excused: {e.reason}" for e in used
        ]
    return GateResult(passed=not reasons, reasons=reasons, warnings=warnings)


# building the baseline -------------------------------------------------------------------------


def _spread_problem(name: Arm, run: HandoffResults, cases: Sequence[HandoffCase]) -> str | None:
    """Why this run's spreads can't set the arm's tolerances."""
    if run.config.arm != name:
        other = run.config.arm
        return f"the spreads of {name} must come from its own run: {run.run_id} is a run of {other}"
    if run.finished_at is None:
        return f"{run.run_id} has not finished, so it can't be used"
    if run.config.provider == "scripted":
        return f"{run.run_id} was drafted by a script, not a model"
    # Named before "partial", which such a run also is, so the message says which handoffs. An
    # outage, say, would widen the tolerance, and a rejected answer with no bill may never have
    # come from the model.
    if broken := [r.custom_id for r in run.records if is_broken_off(r)]:
        slots = ", ".join(broken)
        return f"{run.run_id} has handoffs that were broken off, not ended by the model: {slots}"
    if not is_whole_handoff_run(run, [c.id for c in cases]):
        return f"the spreads of {name} must come from a full run: {run.run_id} is a partial one"
    if run.config.repeats < 2:
        return f"the spreads need a run of 2 or more repeats; {run.run_id} holds 1"
    now = (prompt_sha256(run.config.prompt_version), handoff_tools_sha256())
    if (run.prompt_sha256, run.tools_sha256) != now:
        return f"{run.run_id} was made with another prompt or other tools' texts"
    return None


def _rejected_by_its_gate(
    name: Arm,
    arm: HandoffBaselineArm,
    results: HandoffResults,
    cases: Sequence[HandoffCase],
    excused: Sequence[ExcusedDraft],
) -> list[str]:
    """Why the gate would fail the very recordings this arm was measured from, by case where
    there is one."""
    reasons = check_handoff_arm(arm, arm.metrics)
    if not reasons:
        return []
    unsafe = unsafe_cases(results, cases, excused)
    named = [f"{name} {case_id}: {why}" for case_id, why in unsafe]
    return named or [f"{name}: {reason}" for reason in reasons]


def build_handoff_baseline(
    spread_runs: Mapping[Arm, HandoffResults],
    recordings: Path = HANDOFF_RECORDINGS_DIR,
    cases: Sequence[HandoffCase] | None = None,
    excused: Sequence[ExcusedDraft] = EXCUSED_DRAFTS,
) -> HandoffBaseline:
    """Each gate arm's metrics, replayed at repeat 1 from the recordings, with the spreads of that
    arm's own repeated run. Raises BaselineRefused, naming every slot without a usable recording,
    rather than write a baseline that leaves one out."""
    if stray := sorted(set(spread_runs) - set(GATE_ARMS)):
        checked = " and ".join(GATE_ARMS)
        raise BaselineRefused(
            [f"{arm} is not a gate arm (the gate checks {checked})" for arm in stray]
        )
    if twice := excused_twice(excused):
        raise BaselineRefused(twice)
    chosen = load_handoff_cases() if cases is None else cases
    problems = [
        f"no repeated run of {name} to take its spreads from"
        if name not in spread_runs
        else _spread_problem(name, spread_runs[name], chosen)
        for name in GATE_ARMS
    ]
    if found := [p for p in problems if p is not None]:
        raise BaselineRefused(found)
    arms: dict[Arm, HandoffBaselineArm] = {}
    missing: list[str] = []
    rejected: list[str] = []
    for name in GATE_ARMS:
        run = spread_runs[name]
        spread = compute_handoff_metrics(run, chosen).spread
        if unmeasured := [n for n in ("fact_recall", *_NUMBER_METRICS) if n not in spread]:
            raise BaselineRefused([f"{run.run_id} never measured {' or '.join(unmeasured)}"])
        config = HandoffConfig(
            provider="replay",
            arm=name,
            model=run.config.model,
            effort=run.config.effort,
            prompt_version=run.config.prompt_version,
        )
        results = asyncio.run(_replay(config, chosen, recordings))
        missing += [f"{why}: re-run this case" for why in _missing(results)]
        used = excused_drafts(results, chosen, excused)
        arms[name] = HandoffBaselineArm(
            metrics=with_excuses(compute_handoff_metrics(results, chosen), used),
            excused=[e.custom_id for e in used],
            model=config.model,
            effort=config.effort,
            prompt_version=config.prompt_version,
            prompt_sha256=prompt_sha256(config.prompt_version),
            tools_sha256=handoff_tools_sha256(),
            recall_spread=spread["fact_recall"],
            number_spreads={"number_mismatches": spread["number_mismatches"]},
        )
        rejected += _rejected_by_its_gate(name, arms[name], results, chosen, used)
    if missing:
        raise BaselineRefused(missing)
    if rejected:
        raise BaselineRefused(rejected)
    return HandoffBaseline(version=1, gate_arms=list(GATE_ARMS), arms=arms)
