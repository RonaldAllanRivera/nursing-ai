"""`python -m nursing_evals.sections`: run the experiment and print its Markdown report."""

import argparse
import sys
from collections.abc import Sequence
from datetime import date
from pathlib import Path

from nursing_evals.cases import CASES_DIR, labelled_phrases, load_cases
from nursing_evals.sections.claude import ClaudeRun, read_run
from nursing_evals.sections.dataset import SEED
from nursing_evals.sections.evaluate import run_experiment
from nursing_evals.sections.report import render


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m nursing_evals.sections",
        description="Score a plain section classifier on the gold phrases and print the report.",
    )
    parser.add_argument("--cases", type=Path, default=CASES_DIR, help="folder of gold cases")
    parser.add_argument(
        "--results",
        type=Path,
        action="append",
        help="a live run's results file (Claude's side); give it once per run to compare several",
    )
    parser.add_argument(
        "--export",
        type=Path,
        help="a run's sections export; its results file is looked for beside it",
    )
    parser.add_argument("--seed", type=int, default=SEED)
    parser.add_argument("--write", type=Path, help="also write the report to this file")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    cases = load_cases(args.cases)
    phrases = labelled_phrases(cases)
    results: list[Path] = args.results or []
    claude: list[ClaudeRun] = []
    if len(results) > 1 and args.export is not None:
        print("error: --export goes with one --results file, not several", file=sys.stderr)
        return 2
    if results or args.export is not None:
        try:
            if results:
                claude = [read_run(cases, results=r, export=args.export) for r in results]
            else:
                claude = [read_run(cases, export=args.export)]
        except ValueError as error:
            print("error: " + " ".join(str(error).split()), file=sys.stderr)  # one line
            return 2
    report = render(run_experiment(phrases, args.seed, claude), date.today())
    sys.stdout.write(report)
    if args.write is not None:
        args.write.parent.mkdir(parents=True, exist_ok=True)
        args.write.write_text(report, encoding="utf-8")
    return 0
