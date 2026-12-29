"""The command line: `python -m nursing_evals run ...`, `resume <id>`, `gate`, `baseline` and
`report`; for handoff drafts `handoffs`, `handoffs-report` and `handoffs-baseline`, and `gate`
checks those too.

A live run (`--provider anthropic`) is estimated first, held against the monthly cap and recorded
in the app's usage table. `--dry-run` prints the estimate and the chunk plan and builds no client.
A live run that billed past one and a half times its estimate, or stopped early, exits 3: going
on needs a fresh OK.

The retrieved glossary arm searches the glossary as the app does, in a migrated pgvector database
(named by the environment's `EVAL_GLOSSARY_DATABASE_URL` only, as a command line shows in `ps`)
with the local embedding model (`--embedding-cache-dir`; nothing is downloaded), after importing
the packaged seed into it. A live run, its dry run and its resume all search; a replay builds each
request with the entries its recording sent.
"""

import argparse
import asyncio
import os
import re
import sys
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

import anthropic
from nursing_core.db import create_engine
from nursing_core.domain.errors import AiBudgetReached
from nursing_core.glossary.local_embedder import local_embedder_if_present
from nursing_core.glossary.retrieval import MIN_FUSED, HybridRetriever
from nursing_core.glossary.seed import SEED_PATH, load_glossary
from nursing_core.ports import EmbeddingProvider, GlossaryRetriever
from nursing_core.providers.anthropic import MAX_OUTPUT_TOKENS, AnthropicProvider
from nursing_core.storage.glossary import PgGlossaryRepository, import_glossary
from nursing_core.storage.usage import PgUsageRepository
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncEngine

from nursing_evals.batches import AnthropicBatchClient, BatchClient, judge_batch, resume, run_batch
from nursing_evals.cases import GoldCase, labelled_phrases, load_cases
from nursing_evals.echo import EchoProvider
from nursing_evals.gate import (
    BASELINE_PATH,
    BaselineRefused,
    build_baseline,
    load_baseline,
    run_gate,
)
from nursing_evals.handoffs import cli as handoffs
from nursing_evals.handoffs.gate import HANDOFF_BASELINE_PATH, run_handoff_gate
from nursing_evals.handoffs.recordings import HANDOFF_RECORDINGS_DIR
from nursing_evals.metrics import compute_metrics
from nursing_evals.money import (
    CAP_NAME,
    NEEDS_A_FRESH_OK,
    Estimate,
    LiveRefused,
    RunPlan,
    SpendCheck,
    UsageLedger,
    approve_amount,
    batch_spend,
    chunk_plan,
    describe,
    estimate,
    expected_total,
    guard_live,
    judge_plan,
    judge_spend,
    planning_cap,
    sync_spend,
)
from nursing_evals.recordings import (
    RECORDINGS_DIR,
    EvalReplayProvider,
    RecordedRetriever,
    RecordingProvider,
    writes_recordings,
)
from nursing_evals.report import render_report, render_results_json
from nursing_evals.results import (
    RESULTS_DIR,
    RunConfig,
    RunResults,
    arm_key,
    load_results,
    make_run_id,
    save_results,
)
from nursing_evals.runner import EvalProvider, HoldNotReleased, plain, run
from nursing_evals.sections.claude import claude_scores, read_run

_LIVE_NAMES = ("AI_MODE", "AI_MONTHLY_CAP_USD", "DATABASE_URL", "ANTHROPIC_API_KEY")
# The retrieved arm's search database. Never DATABASE_URL, the usage ledger's: the search
# replaces the glossary table of the database it is given.
_SEARCH_URL_NAME = "EVAL_GLOSSARY_DATABASE_URL"
# The embedding model's folder on a developer's machine, as the retrieval eval and the core tests
# read it (fastembed's cache layout).
DEFAULT_EMBEDDING_CACHE_DIR = Path("~/.cache/nursing-ai-models/intfloat--multilingual-e5-small")
_BATCH_OR_TIMING = (
    "batch and timing runs are live: use --provider anthropic, where the money guards apply"
)
# Errors whose own words are ours to print; any other error is named by its type only, as a
# provider's or a database's message is not ours to print.
_OUR_WORDS = (AiBudgetReached, LiveRefused, ValueError, FileExistsError, HoldNotReleased)


def _decimal(text: str) -> Decimal:
    try:
        return Decimal(text)
    except InvalidOperation:
        raise argparse.ArgumentTypeError(f"not a number: {text!r}") from None


def _glossary_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--embedding-cache-dir",
        type=Path,
        help="the embedding model's folder, for the retrieved glossary arm (default: "
        f"$EMBEDDING_CACHE_DIR, else {DEFAULT_EMBEDDING_CACHE_DIR})",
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
    cmd.add_argument("--label", help="a name for the run, kept in its results")
    cmd.add_argument("--recordings", type=Path, default=RECORDINGS_DIR)
    cmd.add_argument("--out", type=Path, default=RESULTS_DIR)
    cmd.add_argument(
        "--dry-run", action="store_true", help="print the estimate and chunk plan; send nothing"
    )
    cmd.add_argument(
        "--cap-left", type=_decimal, metavar="USD", help="plan against this, in a dry run"
    )
    cmd.add_argument("--expected-output-tokens", type=int, metavar="N")
    cmd.add_argument("--judge", action="store_true", help="after a batch run, judge it in a batch")
    cmd.add_argument(
        "--approve-usd",
        type=_decimal,
        metavar="USD",
        help="the most the estimate may expect, as seen in a dry run; a live run needs it",
    )
    _glossary_options(cmd)
    again = commands.add_parser(
        "resume", help="finish a batched run that stopped and was left saved"
    )
    again.add_argument("run_id")
    again.add_argument("--recordings", type=Path, default=RECORDINGS_DIR)
    again.add_argument("--out", type=Path, default=RESULTS_DIR)
    _glossary_options(again)
    check = commands.add_parser("gate", help="replay the committed recordings and compare")
    check.add_argument("--baseline", type=Path, default=BASELINE_PATH)
    check.add_argument("--recordings", type=Path, default=RECORDINGS_DIR)
    check.add_argument("--allow-empty", action="store_true")
    check.add_argument("--handoff-baseline", type=Path, default=HANDOFF_BASELINE_PATH)
    check.add_argument("--handoff-recordings", type=Path, default=HANDOFF_RECORDINGS_DIR)
    make = commands.add_parser("report", help="write the comparison report for saved runs")
    make.add_argument("results", nargs="+", type=Path)
    make.add_argument("--out", type=Path, required=True)
    make.add_argument(
        "--json", type=Path, help="also write the numbers as JSON, for the evals page"
    )
    base = commands.add_parser(
        "baseline", help="build the gate's baseline from the recordings, at repeat 1"
    )
    base.add_argument(
        "--spread-from",
        type=Path,
        action="append",
        required=True,
        metavar="RESULTS",
        help="a repeated full run of one gate arm, once for each arm: its spreads set that arm's "
        "tolerances",
    )
    base.add_argument("--recordings", type=Path, default=RECORDINGS_DIR)
    base.add_argument("--out", type=Path, default=BASELINE_PATH)
    handoffs.add_arguments(
        commands.add_parser("handoffs", help="draft every handoff case with one arm"),
        amount=_decimal,
    )
    handoffs.add_report_arguments(
        commands.add_parser("handoffs-report", help="write the handoff comparison page")
    )
    handoffs.add_baseline_arguments(
        commands.add_parser(
            "handoffs-baseline", help="build the gate's handoff baseline from the recordings"
        )
    )
    return parser


def _gate(args: argparse.Namespace) -> int:
    try:
        baseline = load_baseline(args.baseline)
    except (OSError, ValueError) as err:
        return _fail(f"the baseline can't be read: {err}")
    notes = run_gate(baseline, args.recordings, allow_empty=args.allow_empty)
    drafts = run_handoff_gate(args.handoff_baseline, args.handoff_recordings)
    for warning in (*notes.warnings, *drafts.warnings):
        print(f"warning: {warning}")
    for reason in (*notes.reasons, *drafts.reasons):
        print(f"FAIL: {reason}")
    passed = notes.passed and drafts.passed
    print("gate passed" if passed else "gate failed")
    return 0 if passed else 1


def _baseline(args: argparse.Namespace) -> int:
    paths: list[Path] = args.spread_from
    spread_runs: dict[str, RunResults] = {}
    for path in paths:
        try:
            spread_run = load_results(path)
        except (OSError, ValueError) as err:
            return _fail(f"the results file can't be read: {err}")
        key = arm_key(spread_run.config)
        if key in spread_runs:
            return _fail(f"two repeated runs of {key}: give one for each gate arm")
        spread_runs[key] = spread_run
    try:
        baseline = build_baseline(spread_runs, args.recordings)
    except BaselineRefused as err:
        print("baseline refused:", *err.problems, sep="\n  ", file=sys.stderr)
        return 2
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(baseline.model_dump_json(indent=2) + "\n", encoding="utf-8")
    for key, arm in baseline.arms.items():
        recall = "—" if arm.metrics.fact_recall is None else f"{arm.metrics.fact_recall:.3f}"
        print(f"{key}: {arm.metrics.drafts} drafts, fact recall {recall}")
        numbers = ", ".join(f"{name} {value:.3f}" for name, value in arm.number_spreads.items())
        print(f"  spreads: fact_recall {arm.recall_spread:.3f}, {numbers}")
    print(f"wrote {args.out}")
    return 0


def _labelled_by_claude(run: RunResults) -> bool:
    """Whether the run's section labels are Claude's to score: not a timing sample, whose quality
    numbers are dashes, and drafted by the anthropic provider (a fake run's labels are not)."""
    if run.config.latency_sample:
        return False
    return any(
        r.repeat == 1 and r.generation is not None and r.generation.provider == "anthropic"
        for r in run.records
    )


def _report(args: argparse.Namespace) -> int:
    try:
        runs = [load_results(path) for path in args.results]
    except (OSError, ValueError) as err:
        return _fail(f"a results file can't be read: {err}")
    cases = load_cases()
    gold = labelled_phrases(cases)
    accuracy: dict[str, float] = {}
    for path, run_ in zip(args.results, runs, strict=True):
        if not _labelled_by_claude(run_):
            continue
        try:
            scored = claude_scores(gold, read_run(cases, results=path))
        except ValueError as err:  # a run that no longer matches the gold: say so, name the file
            return _fail(f"error: {err}" if str(path) in str(err) else f"error: {path}: {err}")
        if scored is not None:
            accuracy[run_.run_id] = scored.accuracy
    metrics = [compute_metrics(run_, cases) for run_ in runs]
    text = render_report(runs, metrics, section_accuracy=accuracy)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(text, encoding="utf-8")
    print(f"wrote {args.out}")
    if args.json is not None:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(
            render_results_json(runs, metrics, section_accuracy=accuracy), encoding="utf-8"
        )
        print(f"wrote {args.json}")
    return 0


def _fail(message: str) -> int:
    print(message, file=sys.stderr)
    return 2


# the live services (tests replace these) --------------------------------------------------------


class _DatabaseUnusable(Exception):
    """A database could not be opened or read. The message names the error's class only: the
    message of SQLAlchemy or of the driver can quote the URL, its password included."""

    def __init__(self, what: str, error: BaseException) -> None:
        super().__init__(f"{what} ({type(error).__name__})")


_LEDGER_DATABASE = "the usage ledger's database (DATABASE_URL) can't be used"
_SEARCH_DATABASE = f"the glossary search's database ({_SEARCH_URL_NAME}) can't be used"


def _engine(database_url: str, what: str, *, null_pool: bool = False) -> AsyncEngine:
    """An engine for the URL. A URL that can't be read (a password's unencoded "@" puts its tail
    where the port goes) raises an error that quotes none of it."""
    try:
        return create_engine(database_url, null_pool=null_pool)
    except Exception as err:
        raise _DatabaseUnusable(what, err) from None


@asynccontextmanager
async def _ledger(database_url: str, cap: Decimal) -> AsyncGenerator[UsageLedger]:
    engine = _engine(database_url, _LEDGER_DATABASE)
    try:
        yield UsageLedger(PgUsageRepository(engine), cap)
    finally:
        await engine.dispose()


def _batch_client(api_key: str) -> BatchClient:
    # The adapter sends a create once only, and retries the reads.
    return AnthropicBatchClient(anthropic.AsyncAnthropic(api_key=api_key, max_retries=0))


def _sync_provider(api_key: str, config: RunConfig) -> EvalProvider:
    return plain(AnthropicProvider(SecretStr(api_key), config.model, effort=config.effort))


def _embedder(cache_dir: Path) -> EmbeddingProvider | None:
    """The local embedding model read from `cache_dir`, or None when it is not there: nothing is
    downloaded."""
    return local_embedder_if_present(cache_dir)


@asynccontextmanager
async def _glossary_search(
    database_url: str, embedder: EmbeddingProvider
) -> AsyncGenerator[GlossaryRetriever]:
    """The glossary search over a migrated pgvector database, as the retrieval eval builds
    it: the packaged seed is imported first, so the glossary table holds exactly this checkout's
    seed. An error while it is built names its class only; the engine is disposed on the way out,
    also on an error."""
    engine = _engine(database_url, _SEARCH_DATABASE, null_pool=True)
    try:
        try:
            repo = PgGlossaryRepository(engine)
            await import_glossary(SEED_PATH, embedder, repo, datetime.now(UTC))
            retriever = HybridRetriever(repo, embedder, min_fused=MIN_FUSED, seed=load_glossary())
        except Exception as err:
            raise _DatabaseUnusable(_SEARCH_DATABASE, err) from None
        yield retriever
    finally:
        await engine.dispose()


# the retrieved glossary arm's search ------------------------------------------------------------

type _SearchSettings = tuple[str, EmbeddingProvider]


def _search_settings(args: argparse.Namespace, config: RunConfig) -> _SearchSettings | str | None:
    """The search database's url and the embedding model for a retrieved arm; None for an arm
    that searches nothing; or one `error:` line naming what is missing. No value is printed.

    The database is only ever the one `EVAL_GLOSSARY_DATABASE_URL` names, never `DATABASE_URL`:
    the search replaces its glossary table with this checkout's seed, and `DATABASE_URL` is the
    usage ledger's database."""
    if config.glossary != "retrieved":
        return None
    database_url = os.environ.get(_SEARCH_URL_NAME)
    folder = args.embedding_cache_dir or Path(
        os.environ.get("EMBEDDING_CACHE_DIR") or DEFAULT_EMBEDDING_CACHE_DIR
    )
    folder = folder.expanduser()
    embedder = _embedder(folder)
    missing: list[str] = []
    if not database_url:
        missing.append(
            f"{_SEARCH_URL_NAME} set in the environment, naming the database whose glossary "
            "table it replaces with this checkout's seed (it never uses DATABASE_URL)"
        )
    if embedder is None:
        missing.append(
            f"the embedding model, which is not in {folder} (nothing is downloaded here): "
            "pass --embedding-cache-dir or set EMBEDDING_CACHE_DIR"
        )
    if not database_url or embedder is None:
        return "error: the retrieved glossary arm needs " + "; and ".join(missing)
    return database_url, embedder


@asynccontextmanager
async def _search(settings: _SearchSettings | None) -> AsyncGenerator[GlossaryRetriever | None]:
    """The glossary search for the command's run, open while it runs; none for an arm that
    searches nothing, which never touches a database."""
    if settings is None:
        yield None
        return
    async with _glossary_search(*settings) as retriever:
        yield retriever


# a live run -------------------------------------------------------------------------------------


def _env_cap() -> Decimal | str:
    """The monthly cap from the environment, or what is wrong with it: it must be a finite amount
    above 0 (NaN, Infinity, 0 or a negative would switch the cap off or refuse everything)."""
    try:
        cap = Decimal(os.environ[CAP_NAME])
    except InvalidOperation:
        cap = None
    if cap is None or not cap.is_finite() or cap <= 0:
        return f"{CAP_NAME} must be a finite amount above 0"
    return cap


def _bad_amount(args: argparse.Namespace) -> str | None:
    """`--approve-usd` and `--cap-left` must each be a finite amount, 0 or more, and an expected
    answer length must be a real one: 0 or less would shrink the approval and the stop rule."""
    for flag, value in (("--approve-usd", args.approve_usd), ("--cap-left", args.cap_left)):
        if value is not None and (not value.is_finite() or value < 0):
            return f"{flag} must be a finite amount, 0 or more"
    tokens = args.expected_output_tokens
    if tokens is not None and not 1 <= tokens <= MAX_OUTPUT_TOKENS:
        return (
            f"error: --expected-output-tokens must be from 1 to {MAX_OUTPUT_TOKENS} "
            "(the model's answer ceiling)"
        )
    return None


def _live_settings() -> tuple[str, Decimal] | str:
    """The database url and the cap, or what is wrong. Checks by name only; no value is printed."""
    missing = [name for name in _LIVE_NAMES if not os.environ.get(name)]
    if missing:
        return f"a live run needs these set in the environment: {', '.join(missing)}"
    if os.environ["AI_MODE"] != "live":
        return "a live run needs AI_MODE=live"
    cap = _env_cap()
    if isinstance(cap, str):
        return cap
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
    if any(f.startswith("BatchUnknown") for f in failures):
        lines.append("a batch may exist: check the Anthropic Console's batches before a rerun")
    judged = results.judge
    if judged is not None:
        lines.append(
            f"judge: {len(judged.verdicts)} verdicts, {len(judged.failures)} failures, "
            f"cost ${judged.total_cost_usd}"
        )
        stops = sorted({f.reason for f in judged.failures.values() if "stopped:" in f.reason})
        lines.extend(f"judge {reason}" for reason in stops)
    return lines


def _billed(results: RunResults) -> Decimal:
    """Every billed answer of a saved run: its drafts' and its judge's."""
    drafts = sum((r.generation.cost_usd for r in results.records if r.generation), Decimal(0))
    return drafts + (results.judge.total_cost_usd if results.judge is not None else Decimal(0))


def _saved_runs(directory: Path) -> set[Path]:
    return set(directory.glob("*.json")) if directory.is_dir() else set()


def _stopped_after_sending(err: Exception, directory: Path, before: set[Path]) -> int:
    """An error once the run had begun to send: money may have been spent, so this is never
    called a refusal. Says what the saved file holds as billed, and where it is."""
    what = f"{type(err).__name__}: {err}" if isinstance(err, _OUR_WORDS) else type(err).__name__
    new = sorted(_saved_runs(directory) - before)
    if len(new) != 1:
        return _fail(
            f"the live run stopped on {what} after it began sending; look in {directory} for "
            "its results file and check the Anthropic Console's usage"
        )
    path = new[0]
    saved = load_results(path)
    message = (
        f"the live run stopped on {what} after it began sending: ${_billed(saved):.4f} billed "
        f"so far; the results file is saved: {path}"
    )
    if saved.config.batch:
        message += f"\nfinish any batch still open with: python -m nursing_evals resume {path.stem}"
    return _fail(message)


def _ended(
    results: RunResults,
    path: Path,
    checks: Sequence[SpendCheck | None],
    judge_skipped: bool = False,
) -> int:
    """Print the summary and, for each part that billed past its estimate or stopped early, what
    it billed and why it needs a fresh OK; exit 3 then, else 0."""
    print(*_summary(results, path), sep="\n")
    over = [check for check in checks if check is not None and check.needs_a_fresh_ok]
    for check in over:
        print(*check.lines(), sep="\n")
    if judge_skipped and over:
        print("the judge was not sent: the drafts need a fresh OK first")
    return NEEDS_A_FRESH_OK if over else 0


async def _live(
    args: argparse.Namespace,
    config: RunConfig,
    database_url: str,
    cap: Decimal,
    search: _SearchSettings | None,
) -> int:
    cases = load_cases()
    async with _ledger(database_url, cap) as ledger, _search(search) as retriever:
        cap_left = await ledger.cap_left()
        got = await estimate(
            config,
            cases,
            expected_output_tokens=args.expected_output_tokens,
            judge=args.judge,
            retriever=retriever,
        )
        chunks = guard_live(
            config, ai_mode=os.environ["AI_MODE"], ledger=ledger, estimate=got, cap_left=cap_left
        )
        print(*describe(config, got, chunks, judge_plan(got, cap_left)), sep="\n")
        expected = expected_total(got)
        if expected > args.approve_usd:
            return _fail(f"the estimate (${expected:.4f}) passes the approved ${args.approve_usd}")
        before = _saved_runs(args.out)
        plan = RunPlan(got, tuple(chunks))
        try:
            return await _send(args, config, cases, ledger, plan, retriever)
        except Exception as err:
            return _stopped_after_sending(err, args.out, before)


async def _send(
    args: argparse.Namespace,
    config: RunConfig,
    cases: list[GoldCase],
    ledger: UsageLedger,
    plan: RunPlan,
    retriever: GlossaryRetriever | None,
) -> int:
    """Send the drafts (and, after a batch, the judge); check each part's bill at its end."""
    key = os.environ["ANTHROPIC_API_KEY"]
    if config.batch:
        results = await run_batch(
            config,
            cases,
            client=_batch_client(key),
            ledger=ledger,
            retriever=retriever,
            results_dir=args.out,
            recordings_dir=args.recordings,
            chunks=[list(c.custom_ids) for c in plan.chunks],
            expected_output_tokens=plan.estimate.expected_output_tokens,
            label=args.label,
        )
        path = args.out / f"{results.run_id}.json"
        # The stop rule only looks before a chunk: the drafts' end is checked here, and an
        # overspend or an early stop keeps the judge from being sent at all.
        drafts = batch_spend(results)
        skip_judge = args.judge and drafts is not None and drafts.needs_a_fresh_ok
        checks = [drafts]
        if args.judge and not skip_judge:
            await judge_batch(
                results, cases, client=_batch_client(key), ledger=ledger, results_dir=args.out
            )
            results = load_results(path)
            checks.append(judge_spend(results))
        return _ended(results, path, checks, judge_skipped=skip_judge)
    inner = _sync_provider(key, config)
    # A timing sample or a run of chosen cases keeps its records but writes no recordings: the
    # arm's recordings come from its full run only.
    provider = (
        RecordingProvider(inner, args.recordings, config) if writes_recordings(config) else inner
    )
    try:
        results = await run(
            config,
            cases,
            provider=provider,
            retriever=retriever,
            ledger=ledger,
            plan=plan,
            label=args.label,
        )
    except HoldNotReleased as err:
        save_results(err.results, args.out, new=True)  # every billed answer is kept on disk
        raise
    path = save_results(results, args.out, new=True)
    return _ended(results, path, [sync_spend(results, plan.estimate)])


def _live_run(args: argparse.Namespace, config: RunConfig) -> int:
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
    search = _search_settings(args, config)
    if isinstance(search, str):
        return _fail(search)
    try:
        return asyncio.run(_live(args, config, *settings, search))
    except _DatabaseUnusable as err:
        return _fail(f"error: {err}; the live run sent nothing")
    except _OUR_WORDS as err:
        return _fail(f"live run refused: {err}")
    except Exception as err:
        # Only the type: a provider or database message is not ours to print.
        return _fail(f"the live run stopped on {type(err).__name__} before it sent anything")


def _to_approve(got: Estimate) -> str:
    parts = "drafts plus judge" if got.judge is not None else "drafts"
    total = approve_amount(expected_total(got))
    return f"to approve this run: --approve-usd {total} (the expected cost, {parts})"


async def _estimate(
    args: argparse.Namespace, config: RunConfig, search: _SearchSettings | None
) -> Estimate:
    async with _search(search) as retriever:
        return await estimate(
            config,
            load_cases(),
            expected_output_tokens=args.expected_output_tokens,
            judge=args.judge,
            retriever=retriever,
        )


def _dry_run(args: argparse.Namespace, config: RunConfig) -> int:
    """The estimate and the plan, from the request text alone: no client and no key, and no
    database but the retrieved arm's glossary search."""
    search = _search_settings(args, config)
    if isinstance(search, str):
        return _fail(search)
    planned = planning_cap(args.cap_left, _env_cap)
    if isinstance(planned, str):
        return _fail(planned)
    cap_left, basis = planned
    try:
        got = asyncio.run(_estimate(args, config, search))
    except _DatabaseUnusable as err:
        return _fail(f"error: {err}")
    except _OUR_WORDS as err:
        return _fail(f"error: the dry run was refused: {err}")
    except Exception as err:
        # Only the type: the glossary database's message can hold its address and password.
        return _fail(f"error: the dry run stopped on {type(err).__name__}")
    if cap_left is None:
        print(*describe(config, got, None), _to_approve(got), sep="\n")
        return 0
    try:
        chunks = chunk_plan(got, cap_left)
        judge_chunks = judge_plan(got, cap_left)
    except AiBudgetReached as err:
        print(*describe(config, got, None), sep="\n")
        return _fail(f"refused: {err}")
    print(*describe(config, got, chunks, judge_chunks), basis, _to_approve(got), sep="\n")
    return 0


def _resume(args: argparse.Namespace) -> int:
    saved = args.out / f"{args.run_id}.json"
    if not saved.is_file():
        return _fail(f"no saved run {args.run_id!r} in {args.out}")
    settings = _live_settings()
    if isinstance(settings, str):
        return _fail(settings)
    try:
        saved_run = load_results(saved)
    except (OSError, ValueError) as err:
        return _fail(f"resume refused: the results file can't be read: {err}")
    # A retrieved arm's drafts are built again, with the same search, only to read a draft
    # batch's answers (`resume` asks for the search by the same rule): once every draft batch is
    # recorded, a resume that has only the judge left needs no database and no model.
    drafts_open = not all(b.recorded for b in saved_run.batches)
    search = _search_settings(args, saved_run.config) if drafts_open else None
    if isinstance(search, str):
        return _fail(search)

    async def go() -> RunResults:
        async with _ledger(*settings) as ledger, _search(search) as retriever:
            return await resume(
                args.run_id,
                client=_batch_client(os.environ["ANTHROPIC_API_KEY"]),
                ledger=ledger,
                retriever=retriever,
                results_dir=args.out,
                recordings_dir=args.recordings,
                cases=load_cases(),
            )

    try:
        results = asyncio.run(go())
    except _DatabaseUnusable as err:
        return _fail(f"error: {err}; the resume read nothing")
    except (ValueError, FileExistsError) as err:
        return _fail(f"resume refused: {err}")
    except Exception as err:
        return _fail(f"the resume stopped on {type(err).__name__}; run it again")
    path = args.out / f"{args.run_id}.json"
    return _ended(results, path, [batch_spend(results), judge_spend(results)])


def _handoff_services() -> handoffs.Services:
    """What the handoff command shares with a note run."""
    return handoffs.Services(
        live_settings=_live_settings,
        ledger=_ledger,
        env_cap=_env_cap,
        bad_amount=_bad_amount,
        fail=_fail,
        database_error=_DatabaseUnusable,
    )


def _old_search_flag(word: str) -> bool:
    """`--database-url`, alone or with its value in the same shell word."""
    return word == "--database-url" or word.startswith(("--database-url=", "--database-url "))


def _parse(argv: Sequence[str] | None) -> argparse.Namespace:
    """The command line. An old `--database-url` carries a password, and argparse would print it:
    the flag is refused before parsing, wherever it stands, and any other unknown argument after
    the subcommand is named only when it reads as a long flag's name."""
    parser = _parser()
    words = list(sys.argv[1:] if argv is None else argv)
    if any(_old_search_flag(word) for word in words):
        parser.error(f"--database-url is gone: set {_SEARCH_URL_NAME} in the environment instead")
    args, unknown = parser.parse_known_args(words)
    if unknown:
        names = [word.partition("=")[0] for word in unknown]
        shown = [name for name in names if re.fullmatch(r"--[a-z][a-z_-]*", name)]
        hidden = len(unknown) - len(shown)
        if hidden:
            words_hidden = f"word{'' if hidden == 1 else 's'} not shown"
            count = f"({hidden} other {words_hidden})" if shown else f"{hidden} {words_hidden}"
            shown.append(count)
        parser.error(f"unrecognized arguments: {' '.join(shown)}")
    return args


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse(argv)
    if args.command == "resume":
        return _resume(args)
    if args.command == "gate":
        return _gate(args)
    if args.command == "report":
        return _report(args)
    if args.command == "baseline":
        return _baseline(args)
    if args.command == "handoffs":
        return handoffs.run(args, _handoff_services())
    if args.command == "handoffs-report":
        return handoffs.report(args, _fail)
    if args.command == "handoffs-baseline":
        return handoffs.baseline(args, _fail)
    bad = _bad_amount(args)
    if bad is not None:
        return _fail(bad)
    if args.dry_run and args.provider != "anthropic":
        return _fail("--dry-run prices a live run: use --provider anthropic")
    if args.glossary == "retrieved" and args.provider not in ("replay", "anthropic"):
        return _fail(
            "error: the retrieved glossary arm searches the glossary database: draft it with "
            "--provider anthropic, or replay its recordings with --provider replay"
        )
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
    known = {c.id for c in load_cases()}
    unknown = [c for c in config.case_ids if c not in known]
    if unknown:
        return _fail(f"error: unknown case id: {', '.join(unknown)} (see evals/cases)")
    if args.provider == "anthropic":
        return _live_run(args, config)
    if config.batch or config.latency_sample:
        return _fail(_BATCH_OR_TIMING)  # both need the live provider
    provider: EvalProvider = (
        EvalReplayProvider(args.recordings, config)
        if args.provider == "replay"
        else plain(EchoProvider())
    )
    # A replay searches nothing: the retrieved arm's entries come from its own recordings.
    retriever = (
        RecordedRetriever(args.recordings, config) if config.glossary == "retrieved" else None
    )
    results = asyncio.run(
        run(config, load_cases(), provider=provider, retriever=retriever, label=args.label)
    )
    path = save_results(results, args.out)
    print(*_summary(results, path), sep="\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
