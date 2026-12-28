"""The `handoffs` command: every handoff case drafted with one arm.

Without `--live` it replays the recordings, at no cost and with no key, database or network. A
live run is estimated first, held against the monthly cap and recorded as a note run is; its
results file is rewritten after every handoff. `--dry-run` prints the estimate and builds no
client. It never imports `nursing_evals.__main__`, which hands it what the two commands share.
"""

import argparse
import asyncio
from collections.abc import Callable, Sequence
from decimal import Decimal
from pathlib import Path
from typing import Final, get_args

from nursing_core.domain.errors import AiBudgetReached

from nursing_evals.cases import HandoffCase, load_handoff_cases
from nursing_evals.handoffs.live import Services as Services  # __main__ builds it
from nursing_evals.handoffs.live import live_run
from nursing_evals.handoffs.messages import summary, what
from nursing_evals.handoffs.money import check_plan, describe_handoffs, estimate_handoffs
from nursing_evals.handoffs.recordings import HANDOFF_RECORDINGS_DIR, ReplaySlotModel
from nursing_evals.handoffs.results import (
    HANDOFF_RESULTS_DIR,
    Arm,
    HandoffConfig,
    save_handoff_results,
)
from nursing_evals.handoffs.runner import run_handoffs
from nursing_evals.money import approve_amount, planning_cap

_REPLAY_DIR: Final = Path(__file__).resolve().parents[3] / "replays" / "handoffs"
_LIVE_ONLY: Final = ("dry_run", "cap_left", "approve_usd", "expected_output_tokens")


def add_arguments(parser: argparse.ArgumentParser, *, amount: Callable[[str], Decimal]) -> None:
    parser.add_argument("--arm", choices=get_args(Arm), required=True)
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--live", action="store_true", help="call the model; it costs money")
    parser.add_argument("--model", default=HandoffConfig.model_fields["model"].default)
    parser.add_argument("--effort", choices=["low", "medium", "high"], default="medium")
    parser.add_argument("--cases", default="", help="comma-separated case ids, such as SB-01")
    parser.add_argument("--recordings", type=Path, default=HANDOFF_RECORDINGS_DIR)
    parser.add_argument(
        "--out",
        type=Path,
        help="default: evals/handoff_results for a live run, evals/replays/handoffs for a replay",
    )
    parser.add_argument("--label", help="a name for the run, kept in its results")
    parser.add_argument("--dry-run", action="store_true", help="price a live run; send nothing")
    parser.add_argument(
        "--cap-left", type=amount, metavar="USD", help="plan against this, in a dry run"
    )
    parser.add_argument(
        "--approve-usd",
        type=amount,
        metavar="USD",
        help="the most the estimate may expect, as seen in a dry run; a live run needs it",
    )
    parser.add_argument(
        "--expected-output-tokens", type=int, metavar="N", help="per handoff, for the estimate"
    )


def default_out(*, live: bool) -> Path:
    return HANDOFF_RESULTS_DIR if live else _REPLAY_DIR


def _dry_run(
    args: argparse.Namespace,
    config: HandoffConfig,
    cases: Sequence[HandoffCase],
    services: Services,
) -> int:
    """The estimate, from the request text alone: no key, database or client."""
    planned = planning_cap(args.cap_left, services.env_cap)
    if isinstance(planned, str):
        return services.fail(planned)
    cap_left, basis = planned
    try:
        got = asyncio.run(
            estimate_handoffs(config, cases, expected_output_tokens=args.expected_output_tokens)
        )
    except Exception as err:
        return services.fail(f"error: the dry run was refused: {what(err)}")
    print(*describe_handoffs(config, got), sep="\n")
    if cap_left is None:
        basis = "the cap was not checked: pass --cap-left"
    else:
        try:
            check_plan(got, cap_left)
        except AiBudgetReached as err:
            return services.fail(f"refused: {err}")
    print(basis)
    print(
        f"to approve this run: --approve-usd {approve_amount(got.usd_expected)} (the expected cost)"
    )
    return 0


def _replay(
    args: argparse.Namespace,
    config: HandoffConfig,
    cases: Sequence[HandoffCase],
    services: Services,
) -> int:
    results = asyncio.run(
        run_handoffs(
            config,
            cases,
            model_for=lambda slot: ReplaySlotModel(args.recordings, config, slot),
            label=args.label,
        )
    )
    try:
        path = save_handoff_results(results, args.out, new=True)
    except OSError as err:
        return services.fail(f"error: the results could not be saved: {what(err)}")
    cost = sum((r.generation.cost_usd for r in results.records if r.generation), Decimal(0))
    print(*summary(results, path, cost), sep="\n")
    return 0


def run(args: argparse.Namespace, services: Services) -> int:
    given = [name for name in _LIVE_ONLY if getattr(args, name) not in (None, False)]
    if given and not args.live:
        flag = "--" + given[0].replace("_", "-")
        return services.fail(f"{flag} is for a live run: add --live")
    if args.cap_left is not None and not args.dry_run:
        return services.fail("--cap-left is for a dry run: add --dry-run")
    bad = services.bad_amount(args)
    if bad is not None:
        return services.fail(bad)
    try:
        config = HandoffConfig(
            provider="anthropic" if args.live else "replay",
            arm=args.arm,
            model=args.model,
            effort=args.effort,
            repeats=args.repeats,
            case_ids=tuple(c.strip() for c in args.cases.split(",") if c.strip()),
        )
    except ValueError as err:
        return services.fail(f"bad settings: {err}")
    cases = load_handoff_cases()
    unknown = [c for c in config.case_ids if c not in {case.id for case in cases}]
    if unknown:
        return services.fail(
            f"error: unknown case id: {', '.join(unknown)} (see evals/handoff_cases)"
        )
    args.out = args.out or default_out(live=args.live)
    if not args.live:
        return _replay(args, config, cases, services)
    if args.dry_run:
        return _dry_run(args, config, cases, services)
    return live_run(args, config, cases, services)
