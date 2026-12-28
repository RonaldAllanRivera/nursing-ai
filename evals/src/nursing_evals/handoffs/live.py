"""A live handoff run: every refusal first, then the handoffs under the run's budget, each
recorded and saved as it finishes."""

import argparse
import asyncio
import os
import tempfile
from collections.abc import Callable, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from nursing_core.ports import AgentModel
from nursing_core.providers.anthropic_agent import AnthropicAgentModel
from pydantic import SecretStr

from nursing_evals.cases import HandoffCase
from nursing_evals.handoffs.messages import ours_to_print, plural, summary, what
from nursing_evals.handoffs.money import (
    HandoffBudget,
    check_plan,
    describe_handoffs,
    estimate_handoffs,
)
from nursing_evals.handoffs.recordings import RunRecordings, arm_dir
from nursing_evals.handoffs.results import (
    HandoffConfig,
    HandoffResults,
    make_handoff_run_id,
    save_handoff_results,
)
from nursing_evals.handoffs.runner import run_handoffs
from nursing_evals.money import NEEDS_A_FRESH_OK, UsageLedger


@dataclass(frozen=True)
class Services:
    """What the command takes from the rest of the command line."""

    live_settings: Callable[[], tuple[str, Decimal] | str]
    ledger: Callable[[str, Decimal], AbstractAsyncContextManager[UsageLedger]]
    env_cap: Callable[[], Decimal | str]
    bad_amount: Callable[[argparse.Namespace], str | None]
    fail: Callable[[str], int]
    database_error: type[Exception]  # its message is our own words


def _live_model(api_key: str, config: HandoffConfig) -> AgentModel:
    return AnthropicAgentModel(SecretStr(api_key), config.model, effort=config.effort)


def _unwritable(path: Path, name: str) -> str | None:
    """Makes the folder and writes a file in it, so a folder that would lose paid work is found
    before anything is sent."""
    try:
        path.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path) as probe:
            probe.write(b"probe")
            probe.flush()
    except OSError as err:
        return f"error: the {name} folder can't be written: {path} ({type(err).__name__})"
    return None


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
        return f"{plural(self.saved, 'handoff')} {verb} saved in {self.path}"


def _held_line(budget: HandoffBudget) -> str:
    line = f"${budget.held:.4f} stays held until it expires"
    if not budget.kept_holds:
        return line
    return f"{plural(budget.kept_holds, 'handoff')} ended with no known bill: {line}"


@dataclass
class _Progress:
    """How far the run got, for whatever stops it."""

    recordings: Path
    budget: HandoffBudget | None = None
    run_file: _RunFile | None = None

    def stopped(self, why: str) -> str:
        budget, run_file = self.budget, self.run_file
        if budget is None or run_file is None or not budget.sent:
            return f"the live run stopped on {why} before it sent anything"
        return (
            f"the live run stopped on {why} after it began sending: ${budget.billed:.4f} billed "
            f"so far; {run_file.said()}; the answers received are also recorded under "
            f"{self.recordings}; {_held_line(budget)}"
        )

    @property
    def sending(self) -> bool:
        return self.budget is not None and bool(self.budget.sent)


async def _live(
    args: argparse.Namespace,
    config: HandoffConfig,
    cases: Sequence[HandoffCase],
    services: Services,
    progress: _Progress,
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
        unwritable = _unwritable(args.out, "results") or _unwritable(
            arm_dir(args.recordings, config), "recordings"
        )
        if unwritable is not None:
            return services.fail(unwritable)
        model = _live_model(os.environ["ANTHROPIC_API_KEY"], config)
        recorded = RunRecordings(args.recordings, config)
        budget = HandoffBudget(ledger, got, lambda slot: recorded.model_for(slot, model))
        run_file = _RunFile(args.out)
        progress.budget, progress.run_file = budget, run_file

        def saved(results: HandoffResults) -> None:
            try:
                run_file.save(results)
            finally:  # a complete handoff's recording takes its place whatever the file does
                recorded.handoff_saved(results)

        results = await run_handoffs(
            config,
            cases,
            model_for=budget.model_for,
            handoff_ended=budget.handoff_ended,
            handoff_saved=saved,
            label=args.label,
        )
        path = run_file.save(results)
        print(*summary(results, path, budget.billed), sep="\n")
        check = budget.spend()
        if budget.held or check.needs_a_fresh_ok:
            print(_held_line(budget))
        if check.needs_a_fresh_ok:
            print(*check.lines(), sep="\n")
            return NEEDS_A_FRESH_OK
        return 0


def live_run(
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
    progress = _Progress(args.recordings)
    try:
        return asyncio.run(_live(args, config, cases, services, progress, *settings))
    except (KeyboardInterrupt, asyncio.CancelledError) as err:
        return services.fail(progress.stopped(type(err).__name__))
    except Exception as err:
        if progress.sending:
            return services.fail(progress.stopped(what(err)))
        if isinstance(err, services.database_error):
            return services.fail(f"error: {err}; the live run sent nothing")
        if ours_to_print(err):
            return services.fail(f"live run refused: {err}")
        # Only the type: a provider or database message is not ours to print.
        return services.fail(progress.stopped(type(err).__name__))
