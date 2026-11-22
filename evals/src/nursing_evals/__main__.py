"""The command line: `python -m nursing_evals run --provider fake|replay ...`."""

import argparse
import asyncio
import sys
from collections.abc import Sequence
from pathlib import Path

from nursing_evals.cases import load_cases
from nursing_evals.echo import EchoProvider
from nursing_evals.recordings import RECORDINGS_DIR, EvalReplayProvider
from nursing_evals.results import RESULTS_DIR, RunConfig, save_results
from nursing_evals.runner import EvalProvider, plain, run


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
    cmd.add_argument("--cases", default="", help="comma-separated case ids, such as GC-01,GC-04")
    cmd.add_argument("--recordings", type=Path, default=RECORDINGS_DIR)
    cmd.add_argument("--out", type=Path, default=RESULTS_DIR)
    return parser


def _fail(message: str) -> int:
    print(message, file=sys.stderr)
    return 2


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.provider == "anthropic":
        return _fail("live runs need the money guards")
    if args.glossary == "retrieved" and args.provider != "replay":
        return _fail("the retrieved glossary arm needs a retriever; only a replay run can skip it")
    try:
        config = RunConfig(
            provider=args.provider,
            model=args.model,
            effort=args.effort,
            prompt_version=args.prompt_version,
            glossary=args.glossary,
            repeats=args.repeats,
            case_ids=tuple(c.strip() for c in args.cases.split(",") if c.strip()),
        )
    except ValueError as err:
        return _fail(f"bad settings: {err}")
    provider: EvalProvider = (
        EvalReplayProvider(args.recordings, config)
        if args.provider == "replay"
        else plain(EchoProvider())
    )
    results = asyncio.run(run(config, load_cases(), provider=provider))
    path = save_results(results, args.out)
    failures = sum(1 for r in results.records if r.failure is not None)
    cost = sum(r.generation.cost_usd for r in results.records if r.generation is not None)
    print(f"drafts: {len(results.records)}")
    print(f"failures: {failures}")
    print(f"cost: ${cost}")
    print(f"results: {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
