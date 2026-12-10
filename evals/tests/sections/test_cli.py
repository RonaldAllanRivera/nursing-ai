"""The command line, on the real cases: one experiment run is shared by the tests that need one."""

import contextlib
import io
import json
import re
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from nursing_core.domain.notes import (
    DraftLine,
    FdarDraft,
    FdarEntry,
    FdarSection,
    GenerationInfo,
    LineReview,
    LineStatus,
    SourceQuote,
    Span,
)
from nursing_evals.cases import load_cases
from nursing_evals.results import DraftRecord, RunConfig, RunResults, save_results
from nursing_evals.sections.cli import main

REPO = Path(__file__).resolve().parents[3]
PAGE = REPO / "docs" / "evals" / "sections.md"


def _line(line_id: str, section: FdarSection, text: str, span: Span | None) -> DraftLine:
    return DraftLine(
        id=line_id,
        section=section,
        text=text,
        ai_text=text,
        status=LineStatus.SOURCE_FOUND,
        review=LineReview.PENDING,
        source_quotes=[] if span is None else [SourceQuote(text=text, span=span)],
        number_mismatches=[],
        ambiguous_terms=[],
    )


def _saved_run(
    directory: Path,
    provider: str = "anthropic",
    run_id: str = "run-1",
    model: str = "claude-opus-5-5",
) -> Path:
    """A results file with one drafted note whose one Data line quotes the first gold phrase."""
    case = load_cases()[0]
    quote = case.facts[0].quote
    start = case.notes[0].text.find(quote)
    assert start >= 0
    line = _line("l1", FdarSection.DATA, quote, Span(start=start, end=start + len(quote)))
    entry = FdarEntry(
        focus=_line("f1", FdarSection.FOCUS, "Focus", None), data=[line], action=[], response=[]
    )
    generation = GenerationInfo(
        provider=provider,  # pyright: ignore[reportArgumentType]
        model=model,
        prompt_version="fdar-v1",
        input_tokens=10,
        output_tokens=5,
        cost_usd=Decimal("0.10"),
        latency_ms=1000,
        batch=False,
    )
    record = DraftRecord(
        case_id=case.id,
        note_index=0,
        repeat=1,
        failure=None,
        draft=FdarDraft(entries=[entry]),
        checklist=[],
        generation=generation,
        request_hits=[],
        output_hits=[],
    )
    now = datetime(2026, 11, 22, 9, 0, tzinfo=UTC)
    run = RunResults(
        run_id=run_id,
        config=RunConfig(provider="fake", model=model, repeats=1, case_ids=(case.id,)),
        prompt_sha256="0" * 64,
        sdk_version="0",
        git_commit="abc",
        started_at=now,
        finished_at=now,
        records=[record],
    )
    return save_results(run, directory)


@pytest.fixture(scope="module")
def shared_run(tmp_path_factory: pytest.TempPathFactory) -> tuple[int, str, str, Path]:
    """One real run with a results file, printed and written; the tests below only read it."""
    folder = tmp_path_factory.mktemp("report")
    results = _saved_run(folder)
    target = folder / "nested" / "sections.md"
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = main(["--results", str(results), "--write", str(target)])
    return code, out.getvalue(), err.getvalue(), target


def test_cli_prints_and_writes_the_report(shared_run: tuple[int, str, str, Path]) -> None:
    code, out, err, target = shared_run
    assert code == 0
    assert err == ""
    assert out.startswith("# Section labels: a plain classifier and Claude")
    assert target.read_text(encoding="utf-8") == out


def test_cli_reads_claude_from_a_results_file_alone(
    shared_run: tuple[int, str, str, Path],
) -> None:
    out = shared_run[1]
    assert "Not measured yet" not in out
    assert "claude-opus-5-5" in out
    assert re.search(r"\| Claude .* \| 1 of \d+ \(\d+ %\) \|", out)


@pytest.mark.parametrize("flag", ["--export", "--results"])
def test_cli_refuses_a_missing_file(
    flag: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = tmp_path / "nope.json"
    assert main([flag, str(missing)]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert str(missing) in captured.err
    assert len(captured.err.strip().splitlines()) == 1


def test_cli_refuses_an_export_that_does_not_match_the_gold_cases(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    export = tmp_path / "old.sections.json"
    export.write_text(
        json.dumps([{"case_id": "GC-01", "quote": "not in the gold", "section": "D"}]),
        encoding="utf-8",
    )
    assert main(["--export", str(export)]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    lines = captured.err.strip().splitlines()
    assert len(lines) == 1
    assert lines[0].startswith("error:")
    assert "doesn't match the gold cases" in lines[0]


def test_cli_refuses_a_bad_results_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    assert main(["--results", str(bad)]) == 2
    err = capsys.readouterr().err
    assert str(bad) in err
    assert len(err.strip().splitlines()) == 1


def test_cli_reports_a_replay_run_with_cost_and_time_not_measured(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["--results", str(_saved_run(tmp_path, "replay"))]) == 0
    row = next(line for line in capsys.readouterr().out.splitlines() if line.startswith("| Claude"))
    assert row.count("not measured") == 2


def test_cli_refuses_a_run_drafted_by_the_fake_provider(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["--results", str(_saved_run(tmp_path, "fake"))]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    lines = captured.err.strip().splitlines()
    assert len(lines) == 1
    assert lines[0].startswith("error:")
    assert "fake" in lines[0]


def _why_to_claude(report: str) -> str:
    start = report.index("## Why D, A and R")
    return report[start : report.index("## Against Claude")]


def test_committed_page_matches_what_the_command_prints(
    shared_run: tuple[int, str, str, Path],
) -> None:
    """The part of the page that doesn't depend on a date, a timing or a Claude run is the same."""
    printed = _why_to_claude(shared_run[1])
    # What is compared holds no date, timing or Claude content, or it could never match.
    assert not re.search(r"\d{4}-\d{2}-\d{2}", printed)
    assert "run-1" not in printed
    assert "microseconds" not in printed
    assert "seconds" not in printed
    committed = _why_to_claude(PAGE.read_text(encoding="utf-8"))
    assert committed == printed, (
        "docs/evals/sections.md is out of date. Regenerate it with "
        "`uv run python -m nursing_evals.sections --write docs/evals/sections.md "
        f"{_results_flags(PAGE.read_text(encoding='utf-8'))}`, then commit it."
    )


def _claude_table(report: str) -> list[str]:
    """The "Against Claude" table's rows without the last column (the classifier's time, which
    changes with the machine; Claude's is "not measured")."""
    section = report[report.index("## Against Claude") :]
    rows = [line for line in section.splitlines() if line.startswith("|")]
    return [row.rsplit(" | ", 1)[0] for row in rows]


def test_committed_page_keeps_one_claude_row_for_each_run_it_names() -> None:
    """The page quoted by the README and ADR 0015 holds its Claude rows, and they are what the
    command prints for the runs on its "Generated by" line, apart from the timing column."""
    page = PAGE.read_text(encoding="utf-8")
    named = re.findall(
        r"--results (\S+)", next(ln for ln in page.splitlines() if "Generated" in ln)
    )
    assert named, "the page names no --results run: its Claude rows would be missing"
    out = io.StringIO()
    args = [arg for path in named for arg in ("--results", str(REPO / path))]
    with contextlib.redirect_stdout(out):
        assert main(args) == 0
    committed = _claude_table(page)
    assert sum(row.startswith("| Claude") for row in committed) == len(named)
    assert committed == _claude_table(out.getvalue()), (
        "the Against Claude table in docs/evals/sections.md is out of date: run "
        "`make eval-sections WRITE=1` and commit the page"
    )


def _results_flags(page: str) -> str:
    """The `--results` files the committed page was made from, one flag for each."""
    generated = next(line for line in page.splitlines() if line.startswith("Generated by"))
    return " ".join(re.findall(r"--results \S+", generated))


def test_cli_compares_the_classifier_with_each_results_file_given(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    first = _saved_run(tmp_path, run_id="run-a", model="claude-haiku-5-5")
    second = _saved_run(tmp_path, run_id="run-b", model="claude-opus-5-5")
    assert main(["--results", str(first), "--results", str(second)]) == 0
    out = capsys.readouterr().out
    rows = [line for line in out.splitlines() if line.startswith(("| Logistic", "| Claude"))]
    assert [r.split(" | ")[0] for r in rows] == [
        "| Logistic regression (never saw the case)",
        "| Claude (claude-haiku-5-5, run run-a)",
        "| Claude (claude-opus-5-5, run run-b)",
    ]
    assert "--results evals/results/run-a.json --results evals/results/run-b.json" in out


def test_cli_refuses_an_export_beside_several_results_files(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    first = _saved_run(tmp_path, run_id="run-a")
    second = _saved_run(tmp_path, run_id="run-b")
    export = tmp_path / "run-a.sections.json"
    export.write_text("[]", encoding="utf-8")
    args = ["--results", str(first), "--results", str(second), "--export", str(export)]
    assert main(args) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith("error:")
    assert len(captured.err.strip().splitlines()) == 1
