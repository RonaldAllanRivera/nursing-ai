"""The command line: `python -m nursing_evals run ...` and `python -m nursing_evals resume <id>`.

A live run (`--provider anthropic`) is estimated first, held against the monthly cap and recorded
in the app's usage table. `--dry-run` prints the estimate and the chunk plan and builds no client.
"""

import argparse
import asyncio
import os
import sys
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

import anthropic
from nursing_core.db import create_engine
from nursing_core.domain.errors import AiBudgetReached
from nursing_core.providers.anthropic import AnthropicProvider
from nursing_core.storage.usage import PgUsageRepository
from pydantic import SecretStr

from nursing_evals.batches import AnthropicBatchClient, BatchClient, judge_batch, resume, run_batch
from nursing_evals.cases import load_cases
from nursing_evals.echo import EchoProvider
from nursing_evals.gate import BASELINE_PATH, load_baseline, run_gate
from nursing_evals.metrics import compute_metrics
from nursing_evals.money import (
    LiveRefused,
    RunPlan,
    UsageLedger,
    chunk_plan,
    describe,
    estimate,
    guard_live,
    judge_plan,
)
from nursing_evals.recordings import RECORDINGS_DIR, EvalReplayProvider, RecordingProvider
from nursing_evals.report import render_report
from nursing_evals.results import (
    RESULTS_DIR,
    RunConfig,
    RunResults,
    load_results,
    make_run_id,
    save_results,
)
from nursing_evals.runner import EvalProvider, plain, run

_LIVE_NAMES = ("AI_MODE", "AI_MONTHLY_CAP_USD", "DATABASE_URL", "ANTHROPIC_API_KEY")
_NEEDS_RETRIEVER = "needs the glossary lane's retriever"
_BATCH_OR_TIMING = (
    "batch and timing runs are live: use --provider anthropic, where the money guards apply"
)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="nursing_evals", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    cmd = commands.add_parser("run", help="draft every gold note and keep every result")
    cmd.add_argument("--provider", choices=["fake", "replay", "anthropic"], required=True)
    cmd.add_argument("--model", default="claude-opus-5-5")
    cmd.add_argument("--effort", choices=["low", "medium", "high"], default="medium")
    cmd.add_argument("--prompt", dest="prompt_version", default="fdar-v1")
    cmd.add_argument("--glossary", choices=["none", "whole", "retrieved"], default="none")
    cmd.add_argument("--repeats", type=int, default=1)
    cmd.add_argument("--batch", action="store_true", help="send the drafts as a half-price batch")
    cmd.add_argument(
        "--latency-sample",
        type=int,
        default=0,
        metavar="N",
        help="draft only N notes, synchronously, to time them (its own arm, never with --batch)",
    )
    cmd.add_argument("--cases", default="", help="comma-separated case ids, such as GC-01,GC-04")
    cmd.add_argument("--recordings", type=Path, default=RECORDINGS_DIR)
    cmd.add_argument("--out", type=Path, default=RESULTS_DIR)
    cmd.add_argument(
        "--dry-run", action="store_true", help="print the estimate and chunk plan; send nothing"
    )
    cmd.add_argument(
        "--cap-left", type=Decimal, metavar="USD", help="plan against this, in a dry run"
    )
    cmd.add_argument("--expected-output-tokens", type=int, metavar="N")
    cmd.add_argument("--judge", action="store_true", help="after a batch run, judge it in a batch")
    cmd.add_argument(
        "--approve-usd",
        type=Decimal,
        metavar="USD",
        help="the most the estimate may expect, as seen in a dry run; a live run needs it",
    )
    again = commands.add_parser("resume", help="finish a batched run that a chat left saved")
    again.add_argument("run_id")
    again.add_argument("--recordings", type=Path, default=RECORDINGS_DIR)
    again.add_argument("--out", type=Path, default=RESULTS_DIR)
    check = commands.add_parser("gate", help="replay the committed recordings and compare")
    check.add_argument("--baseline", type=Path, default=BASELINE_PATH)
    check.add_argument("--recordings", type=Path, default=RECORDINGS_DIR)
    check.add_argument("--allow-empty", action="store_true")
    make = commands.add_parser("report", help="write the comparison report for saved runs")
    make.add_argument("results", nargs="+", type=Path)
    make.add_argument("--out", type=Path, required=True)
    return parser


def _gate(args: argparse.Namespace) -> int:
    try:
        baseline = load_baseline(args.baseline)
    except (OSError, ValueError) as err:
        return _fail(f"the baseline can't be read: {err}")
    result = run_gate(baseline, args.recordings, allow_empty=args.allow_empty)
    for warning in result.warnings:
        print(f"warning: {warning}")
    for reason in result.reasons:
        print(f"FAIL: {reason}")
    print("gate passed" if result.passed else "gate failed")
    return 0 if result.passed else 1


def _report(args: argparse.Namespace) -> int:
    try:
        runs = [load_results(path) for path in args.results]
    except (OSError, ValueError) as err:
        return _fail(f"a results file can't be read: {err}")
    cases = load_cases()
    text = render_report(runs, [compute_metrics(run_, cases) for run_ in runs])
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(text, encoding="utf-8")
    print(f"wrote {args.out}")
    return 0


def _fail(message: str) -> int:
    print(message, file=sys.stderr)
    return 2


# the live services (tests replace these three) ------------------------------------------------


@asynccontextmanager
async def _ledger(database_url: str, cap: Decimal) -> AsyncGenerator[UsageLedger]:
    engine = create_engine(database_url)
    try:
        yield UsageLedger(PgUsageRepository(engine), cap)
    finally:
        await engine.dispose()


def _batch_client(api_key: str) -> BatchClient:
    # No retries: a create that is sent again could make a second batch.
    return AnthropicBatchClient(anthropic.AsyncAnthropic(api_key=api_key, max_retries=0))


def _sync_provider(api_key: str, config: RunConfig) -> EvalProvider:
    return plain(AnthropicProvider(SecretStr(api_key), config.model, effort=config.effort))


# a live run -------------------------------------------------------------------------------------


def _live_settings() -> tuple[str, Decimal] | str:
    """The database url and the cap, or what is wrong. Checks by name only; no value is printed."""
    missing = [name for name in _LIVE_NAMES if not os.environ.get(name)]
    if missing:
        return f"a live run needs these set in the environment: {', '.join(missing)}"
    if os.environ["AI_MODE"] != "live":
        return "a live run needs AI_MODE=live"
    try:
        cap = Decimal(os.environ["AI_MONTHLY_CAP_USD"])
    except InvalidOperation:
        return "AI_MONTHLY_CAP_USD is not a number"
    return os.environ["DATABASE_URL"], cap


def _summary(results: RunResults, path: Path) -> list[str]:
    failures = [r.failure for r in results.records if r.failure is not None]
    cost = sum((r.generation.cost_usd for r in results.records if r.generation), Decimal(0))
    lines = [
        f"drafts: {len(results.records)}",
        f"failures: {len(failures)}",
        f"cost: ${cost}",
        f"results: {path}",
    ]
    if any("stopped:" in f for f in failures):
        lines.append("the run stopped before it sent every draft; going on needs a fresh OK")
    if any(f.startswith("BatchUnknown") for f in failures):
        lines.append("a batch may exist: check the Anthropic Console's batches before a rerun")
    return lines


async def _live(
    args: argparse.Namespace, config: RunConfig, database_url: str, cap: Decimal
) -> int:
    cases = load_cases()
    async with _ledger(database_url, cap) as ledger:
        cap_left = await ledger.cap_left()
        got = await estimate(
            config,
            cases,
            expected_output_tokens=args.expected_output_tokens,
            judge=args.judge,
        )
        chunks = guard_live(
            config, ai_mode=os.environ["AI_MODE"], ledger=ledger, estimate=got, cap_left=cap_left
        )
        print(*describe(config, got, chunks), sep="\n")
        expected = got.usd_expected + (got.judge.usd_expected if got.judge else Decimal(0))
        if expected > args.approve_usd:
            return _fail(f"the estimate (${expected:.4f}) passes the approved ${args.approve_usd}")
        key = os.environ["ANTHROPIC_API_KEY"]
        if config.batch:
            results = await run_batch(
                config,
                cases,
                client=_batch_client(key),
                ledger=ledger,
                results_dir=args.out,
                recordings_dir=args.recordings,
                chunks=[list(c.custom_ids) for c in chunks],
                expected_output_tokens=got.expected_output_tokens,
            )
            if args.judge:
                await judge_batch(
                    results,
                    cases,
                    client=_batch_client(key),
                    ledger=ledger,
                    results_dir=args.out,
                )
                results = load_results(args.out / f"{results.run_id}.json")
            path = args.out / f"{results.run_id}.json"
        else:
            provider = RecordingProvider(_sync_provider(key, config), args.recordings, config)
            results = await run(
                config, cases, provider=provider, ledger=ledger, plan=RunPlan(got, tuple(chunks))
            )
            path = save_results(results, args.out, new=True)
    print(*_summary(results, path), sep="\n")
    return 0


def _live_run(args: argparse.Namespace, config: RunConfig) -> int:
    if config.glossary == "retrieved":
        return _fail(f"the retrieved glossary arm {_NEEDS_RETRIEVER}")
    if args.judge and not config.batch:
        return _fail("the judge runs as a batch: add --batch")
    if args.dry_run:
        return _dry_run(args, config)
    settings = _live_settings()
    if isinstance(settings, str):
        return _fail(settings)
    if args.approve_usd is None:
        return _fail("a live run needs --approve-usd: run with --dry-run first, then approve")
    if (args.out / f"{make_run_id(config, datetime.now(UTC))}.json").exists():
        return _fail("a run with this id is already saved: wait a second or move it")
    try:
        return asyncio.run(_live(args, config, *settings))
    except (AiBudgetReached, LiveRefused, ValueError, FileExistsError) as err:
        return _fail(f"live run refused: {err}")
    except Exception as err:
        # Only the type: a provider or database message is not ours to print.
        return _fail(f"the live run stopped on {type(err).__name__}; its saved file can be resumed")


def _dry_run(args: argparse.Namespace, config: RunConfig) -> int:
    """The estimate and the plan, from the request text alone: no client, no database, no key."""
    cap_left = args.cap_left
    if cap_left is None and os.environ.get("AI_MONTHLY_CAP_USD"):
        try:
            cap_left = Decimal(os.environ["AI_MONTHLY_CAP_USD"])
        except InvalidOperation:
            return _fail("AI_MONTHLY_CAP_USD is not a number")
    got = asyncio.run(
        estimate(
            config,
            load_cases(),
            expected_output_tokens=args.expected_output_tokens,
            judge=args.judge,
        )
    )
    if cap_left is None:
        print(*describe(config, got, None), sep="\n")
        return 0
    try:
        chunks = chunk_plan(got, cap_left)
        judge_chunks = judge_plan(got, cap_left)
    except AiBudgetReached as err:
        print(*describe(config, got, None), sep="\n")
        return _fail(f"refused: {err}")
    print(*describe(config, got, chunks, judge_chunks), sep="\n")
    return 0


def _resume(args: argparse.Namespace) -> int:
    if not (args.out / f"{args.run_id}.json").is_file():
        return _fail(f"no saved run {args.run_id!r} in {args.out}")
    settings = _live_settings()
    if isinstance(settings, str):
        return _fail(settings)

    async def go() -> RunResults:
        async with _ledger(*settings) as ledger:
            return await resume(
                args.run_id,
                client=_batch_client(os.environ["ANTHROPIC_API_KEY"]),
                ledger=ledger,
                results_dir=args.out,
                recordings_dir=args.recordings,
                cases=load_cases(),
            )

    try:
        results = asyncio.run(go())
    except (ValueError, FileExistsError) as err:
        return _fail(f"resume refused: {err}")
    except Exception as err:
        return _fail(f"the resume stopped on {type(err).__name__}; run it again")
    print(*_summary(results, args.out / f"{args.run_id}.json"), sep="\n")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "resume":
        return _resume(args)
    if args.command == "gate":
        return _gate(args)
    if args.command == "report":
        return _report(args)
    if args.dry_run and args.provider != "anthropic":
        return _fail("--dry-run prices a live run: use --provider anthropic")
    if args.glossary == "retrieved" and args.provider not in ("replay", "anthropic"):
        return _fail("the retrieved glossary arm needs a retriever; only a replay run can skip it")
    try:
        config = RunConfig(
            provider=args.provider,
            model=args.model,
            effort=args.effort,
            prompt_version=args.prompt_version,
            glossary=args.glossary,
            repeats=args.repeats,
            batch=args.batch,
            latency_sample=args.latency_sample,
            case_ids=tuple(c.strip() for c in args.cases.split(",") if c.strip()),
        )
    except ValueError as err:
        return _fail(f"bad settings: {err}")
    if args.provider == "anthropic":
        return _live_run(args, config)
    if config.batch or config.latency_sample:
        return _fail(_BATCH_OR_TIMING)  # both need the live provider
    provider: EvalProvider = (
        EvalReplayProvider(args.recordings, config)
        if args.provider == "replay"
        else plain(EchoProvider())
    )
    results = asyncio.run(run(config, load_cases(), provider=provider))
    path = save_results(results, args.out)
    print(*_summary(results, path), sep="\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
