"""The `handoffs` command: every handoff case drafted with one arm.

Without `--live` it replays the recordings, at no cost and with no key, database or network. A
live run is estimated first, held against the monthly cap and recorded as a note run is; its
results file is rewritten after every handoff. `--dry-run` prints the estimate and builds no
client. It never imports `nursing_evals.__main__`, which hands it what the two commands share.
"""

import argparse
import asyncio
import os
from collections import Counter
from collections.abc import Callable, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Final, get_args

from nursing_core.domain.agent import AgentLimits
from nursing_core.domain.errors import AiBudgetReached
from nursing_core.ports import AgentModel
from nursing_core.providers.anthropic_agent import AnthropicAgentModel
from pydantic import SecretStr, ValidationError

from nursing_evals.cases import HandoffCase, load_handoff_cases
from nursing_evals.handoffs.money import (
    HandoffBudget,
    check_plan,
    describe_handoffs,
    estimate_handoffs,
)
from nursing_evals.handoffs.recordings import (
    HANDOFF_RECORDINGS_DIR,
    RecordingSlotModel,
    ReplaySlotModel,
)
from nursing_evals.handoffs.results import (
    HANDOFF_RESULTS_DIR,
    Arm,
    HandoffConfig,
    HandoffResults,
    make_handoff_run_id,
    save_handoff_results,
)
from nursing_evals.handoffs.runner import run_handoffs
from nursing_evals.money import (
    NEEDS_A_FRESH_OK,
    LiveRefused,
    UsageLedger,
    approve_amount,
    planning_cap,
)

_REPLAY_DIR: Final = Path(__file__).resolve().parents[3] / "replays" / "handoffs"
_LIVE_ONLY: Final = ("dry_run", "cap_left", "approve_usd", "expected_output_tokens")
# Errors whose own words are ours to print; any other is named by its type only.
_OUR_WORDS: Final = (AiBudgetReached, LiveRefused, ValueError, FileExistsError)
# A failure that starts like this holds only our words, so the whole of it is printed.
_OUR_FAILURES: Final = ("NotSent: ", "ReplayMissing: ", "RecordingNotSaved: ", "stopped: ")


@dataclass(frozen=True)
class Services:
    """What the command takes from the rest of the command line."""

    live_settings: Callable[[], tuple[str, Decimal] | str]
    ledger: Callable[[str, Decimal], AbstractAsyncContextManager[UsageLedger]]
    env_cap: Callable[[], Decimal | str]
    bad_amount: Callable[[argparse.Namespace], str | None]
    fail: Callable[[str], int]
    database_error: type[Exception]  # its message is our own words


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


def _live_model(api_key: str, config: HandoffConfig) -> AgentModel:
    return AnthropicAgentModel(SecretStr(api_key), config.model, effort=config.effort)


def _what(err: Exception) -> str:
    """The error in words that are safe to print. A validation error quotes its input."""
    if isinstance(err, _OUR_WORDS) and not isinstance(err, ValidationError):
        return f"{type(err).__name__}: {err}"
    return type(err).__name__


def _plural(count: int, word: str) -> str:
    return f"{count} {word}" if count == 1 else f"{count} {word}s"


def _summary(results: HandoffResults, path: Path, cost: Decimal) -> list[str]:
    failed = [r for r in results.records if r.failure is not None]
    kinds = Counter((r.failure or "").split(":")[0] for r in failed)
    lines = [
        f"handoffs: {len(results.records)}",
        f"failures: {len(failed)}"
        + (f" ({', '.join(f'{k} {n}' for k, n in sorted(kinds.items()))})" if kinds else ""),
    ]
    for record in failed:
        failure = record.failure or ""
        shown = failure if failure.startswith(_OUR_FAILURES) else failure.split(":")[0]
        lines.append(f"  {record.custom_id}: {shown}")
    return [*lines, f"cost: ${cost:.4f}", f"results: {path}"]


def _make_folder(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)


class _RunFile:
    """A live run's one results file, rewritten after every handoff."""

    def __init__(self, directory: Path) -> None:
        self._directory = directory
        self.path: Path | None = None
        self.saved = 0  # the handoffs in the file

    def save(self, results: HandoffResults) -> Path:
        # The first save refuses to replace another run's file.
        self.path = save_handoff_results(results, self._directory, new=self.path is None)
        self.saved = len(results.records)
        return self.path

    def said(self) -> str:
        if self.path is None:
            return "no results file was saved"
        verb = "is" if self.saved == 1 else "are"
        return f"{_plural(self.saved, 'handoff')} {verb} saved in {self.path}"


def _stopped_message(what: str, budget: HandoffBudget, run_file: _RunFile, recordings: Path) -> str:
    if not budget.sent:
        return f"the live run stopped on {what} before it sent anything"
    return (
        f"the live run stopped on {what} after it began sending: ${budget.billed:.4f} billed so "
        f"far; {run_file.said()}; the answers received are also recorded under {recordings}"
    )


async def _live(
    args: argparse.Namespace,
    config: HandoffConfig,
    cases: Sequence[HandoffCase],
    services: Services,
    database_url: str,
    cap: Decimal,
) -> int:
    async with services.ledger(database_url, cap) as ledger:
        cap_left = await ledger.cap_left()
        got = await estimate_handoffs(
            config, cases, expected_output_tokens=args.expected_output_tokens
        )
        check_plan(got, cap_left)
        print(*describe_handoffs(config, got), sep="\n")
        if got.usd_expected > args.approve_usd:
            return services.fail(
                f"the estimate (${got.usd_expected:.4f}) passes the approved ${args.approve_usd}"
            )
        _make_folder(args.out)  # found out before anything is paid for
        model = _live_model(os.environ["ANTHROPIC_API_KEY"], config)
        budget = HandoffBudget(
            ledger, got, lambda slot: RecordingSlotModel(model, args.recordings, config, slot)
        )
        run_file = _RunFile(args.out)
        try:
            results = await run_handoffs(
                config,
                cases,
                model_for=budget.model_for,
                handoff_ended=budget.handoff_ended,
                handoff_saved=run_file.save,
                label=args.label,
            )
            path = run_file.save(results)
        except Exception as err:
            return services.fail(_stopped_message(_what(err), budget, run_file, args.recordings))
        except BaseException as err:  # Ctrl-C: say where the paid answers are, then go on out
            services.fail(_stopped_message(type(err).__name__, budget, run_file, args.recordings))
            raise
        print(*_summary(results, path, budget.billed), sep="\n")
        if budget.kept_holds:
            held = AgentLimits().max_cost_usd * budget.kept_holds
            print(
                f"{_plural(budget.kept_holds, 'handoff')} ended with no known bill: "
                f"${held:.4f} stays held until it expires"
            )
        check = budget.spend()
        if check.needs_a_fresh_ok:
            print(*check.lines(), sep="\n")
            return NEEDS_A_FRESH_OK
        return 0


def _live_run(
    args: argparse.Namespace,
    config: HandoffConfig,
    cases: Sequence[HandoffCase],
    services: Services,
) -> int:
    settings = services.live_settings()
    if isinstance(settings, str):
        return services.fail(settings)
    if args.approve_usd is None:
        return services.fail(
            "a live run needs --approve-usd: run with --dry-run first, then approve"
        )
    if (args.out / f"{make_handoff_run_id(config, datetime.now(UTC))}.json").exists():
        return services.fail("a run with this id is already saved: wait a second or move it")
    try:
        return asyncio.run(_live(args, config, cases, services, *settings))
    except services.database_error as err:
        return services.fail(f"error: {err}; the live run sent nothing")
    except (KeyboardInterrupt, asyncio.CancelledError):
        return 2  # already said where the run stood
    except Exception as err:
        if isinstance(err, _OUR_WORDS) and not isinstance(err, ValidationError):
            return services.fail(f"live run refused: {err}")
        # Only the type: a provider or database message is not ours to print.
        kind = type(err).__name__
        return services.fail(f"the live run stopped on {kind} before it sent anything")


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
        return services.fail(f"error: the dry run was refused: {_what(err)}")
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
        return services.fail(f"error: the results could not be saved: {_what(err)}")
    cost = sum((r.generation.cost_usd for r in results.records if r.generation), Decimal(0))
    print(*_summary(results, path, cost), sep="\n")
    return 0


def run(args: argparse.Namespace, services: Services) -> int:
    given = [name for name in _LIVE_ONLY if getattr(args, name) not in (None, False)]
    if given and not args.live:
        flag = "--" + given[0].replace("_", "-")
        return services.fail(f"{flag} is for a live run: add --live")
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
    return _live_run(args, config, cases, services)
