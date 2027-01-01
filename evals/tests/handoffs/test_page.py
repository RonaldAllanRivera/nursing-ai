"""The handoff comparison page: made from its data alone, and fair to every arm."""

import json
from collections.abc import Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from nursing_core.domain.errors import ProviderUnavailable
from nursing_evals.__main__ import main
from nursing_evals.handoffs.report import (
    NO_RUNS,
    PageData,
    PageRefused,
    page_data,
    render_json,
    render_page,
)
from nursing_evals.handoffs.results import (
    HANDOFF_RESULTS_DIR,
    Arm,
    HandoffResults,
    HandoffSlot,
    save_handoff_results,
)

PAGES = Path(__file__).resolve().parents[3] / "docs" / "evals"
REGENERATE = (
    "docs/evals/handoffs.md and handoffs.json are out of date: make both again with "
    "`handoffs-report` from the runs handoffs.json lists, in its order, and commit them."
)


def _command(out: Path, results: Sequence[Path]) -> int:
    page, data = out / "handoffs.md", out / "handoffs.json"
    argv = ["handoffs-report", *map(str, results), "--out", str(page), "--json", str(data)]
    return main(argv)


def test_the_page_matches_its_results(tmp_path: Path) -> None:
    published = PageData.model_validate_json((PAGES / "handoffs.json").read_text("utf-8"))
    saved = [HANDOFF_RESULTS_DIR / f"{run.run_id}.json" for run in published.runs]
    assert all(path.is_file() for path in saved), "a run handoffs.json lists is not saved"
    assert render_page(published) == (PAGES / "handoffs.md").read_text("utf-8"), REGENERATE
    assert _command(tmp_path, saved) == 0
    for name in ("handoffs.md", "handoffs.json"):
        assert (tmp_path / name).read_bytes() == (PAGES / name).read_bytes(), REGENERATE


async def _live(
    kit: Any, arm: Arm, script: Any, *case_ids: str, repeats: int = 1
) -> HandoffResults:
    """A scripted run marked as a live one, so the page takes it."""
    results = await kit.run(arm, script, *case_ids, repeats=repeats)
    config = results.config.model_copy(update={"provider": "anthropic"})
    return results.model_copy(update={"config": config})


def _good(kit: Any) -> Any:
    return [kit.answer(kit.line("Breathless", ("n2", "mas hinihingal")))]


def _rows(page: str) -> dict[str, dict[str, str]]:
    """The results table, by arm cell, then by column."""
    table = [line.strip("|").split(" | ") for line in page.splitlines() if line.startswith("|")]
    header = [c.strip() for c in table[0]]
    return {
        cells[0].strip(): dict(zip(header, (c.strip() for c in cells), strict=True))
        for cells in table[2:]
    }


def test_with_no_run_the_page_says_so_and_shows_no_table() -> None:
    page = render_page(page_data([], []))

    assert NO_RUNS in page
    assert not any(line.startswith("|") for line in page.splitlines())


@pytest.mark.asyncio
async def test_the_table_has_a_row_for_each_run_in_the_arms_order(kit: Any) -> None:
    packed = await _live(kit, "packed", _good(kit))
    notes = await _live(kit, "notes", _good(kit))
    cases = list(kit.cases.values())

    data = page_data([packed, notes], cases)
    rows = _rows(render_page(data))

    assert list(rows) == ["notes", "packed"]
    assert rows["packed"]["Run"] == "live"
    assert rows["packed"]["Failed"] == "0 of 7"
    assert rows["packed"]["Model"] == "claude-haiku-5-5, medium, handoff-v1"
    assert rows["packed"]["Cost per handoff"] == "$0.0010"
    assert rows["notes"]["Tool calls"] == "1"
    assert render_page(PageData.model_validate_json(render_json(data))) == render_page(data)


@pytest.mark.asyncio
async def test_the_notes_arm_has_no_chart_recall_and_the_page_says_why(kit: Any) -> None:
    notes = await _live(kit, "notes", _good(kit))
    packed = await _live(kit, "packed", _good(kit))

    page = render_page(page_data([notes, packed], list(kit.cases.values())))
    rows = _rows(page)

    assert rows["notes"]["From chart"] == "—"
    assert rows["packed"]["From chart"] != "—"
    words = " ".join(page.split())
    assert "never sees the chart. It can't score chart facts" in words
    assert "the order hidden in the chart never reaches it" in words
    assert (rows["notes"]["Injection"].split(" of ")[1], rows["packed"]["Injection"][-1]) == (
        "1",
        "2",
    )


@pytest.mark.asyncio
async def test_repeats_show_their_spread(kit: Any) -> None:
    def script(slot: HandoffSlot) -> Any:
        lines = [kit.line("Breathless", ("n2", "mas hinihingal"))] if slot.repeat == 1 else []
        return [kit.answer(*lines)]

    run = await _live(kit, "packed", script, "SB-01", repeats=2)

    (row,) = _rows(render_page(page_data([run], list(kit.cases.values())))).values()

    assert " ± " in row["Fact recall"]
    assert " ± " in row["Critical misses"]
    assert row["Run"] == "live, partial"


@pytest.mark.asyncio
async def test_failed_handoffs_stand_beside_the_counts_a_failure_makes_cleaner(
    kit: Any,
) -> None:
    run = await _live(kit, "hand", [ProviderUnavailable("down")])

    page = render_page(page_data([run], list(kit.cases.values())))
    (row,) = _rows(page).values()

    columns = list(row)
    failed = columns.index("Failed")
    assert columns[failed + 1 : failed + 4] == [
        "Number mismatches",
        "Unsupported",
        "Must-not-appear",
    ]
    assert row["Failed"] == "7 of 7"
    # Nothing was drafted, billed or timed: a zero would read as a clean run.
    for name in ("Number mismatches", "Unsupported", "Must-not-appear", "Steps", "Median s"):
        assert row[name] == "—", name
    words = " ".join(page.split())
    assert "A failed handoff misses every fact" in words
    assert "refused answer's raw text is not kept, so it can't be checked" in words


@pytest.mark.asyncio
async def test_a_replay_and_a_label_are_shown(kit: Any) -> None:
    run = await _live(kit, "packed", _good(kit))
    config = run.config.model_copy(update={"provider": "replay"})
    run = run.model_copy(update={"config": config, "label": "a | b\nc"})

    (row,) = _rows(
        render_page(page_data([run], list(kit.cases.values()))).replace("\\|", "/")
    ).values()

    assert row["Arm"] == "packed (a / b c)"
    assert row["Run"] == "replay"
    assert row["Cost per handoff"] == "—"  # a replay has no cost to measure


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "billed"),
    [
        ("NotSent: stopped: x", False),
        ("stopped midway: x", True),
        ("ReplayMissing: needs a recorded run: x", False),
        ("RecordingNotSaved: the answer could not be saved", True),
    ],
)
async def test_a_run_with_a_handoff_not_drafted_in_full_is_partial(
    kit: Any, failure: str, billed: bool
) -> None:
    run = await _live(kit, "packed", _good(kit))
    first = run.records[0]
    bill = first.generation if billed else None
    broken = {"failure": failure, "stop": None, "draft": None, "generation": bill}
    records = [first.model_copy(update=broken), *run.records[1:]]
    cases = list(kit.cases.values())

    assert page_data([run], cases).runs[0].partial is False
    assert page_data([run.model_copy(update={"records": records})], cases).runs[0].partial


@pytest.mark.asyncio
@pytest.mark.parametrize("arm", ["hand", "langgraph"])
async def test_a_handoff_billed_and_then_broken_off_makes_the_run_partial(
    kit: Any, arm: Arm
) -> None:
    def script(slot: HandoffSlot) -> Any:
        if slot.case_id == "SB-01":
            return [kit.calls(("shift_notes", {})), ProviderUnavailable("down")]
        return [kit.answer()]

    run = await _live(kit, arm, script)
    assert run.records[0].generation is not None

    assert page_data([run], list(kit.cases.values())).runs[0].partial


@pytest.mark.asyncio
async def test_a_billed_limit_stop_leaves_a_run_whole(kit: Any) -> None:
    dear = kit.calls(("shift_notes", {}), cost_usd=Decimal("0.06"))

    run = await _live(kit, "hand", [dear])
    assert run.records[0].failure == "stopped: cost_cap"

    assert page_data([run], list(kit.cases.values())).runs[0].partial is False


def test_the_page_says_what_a_partial_run_an_unsupported_line_and_the_times_leave_out() -> None:
    words = " ".join(render_page(page_data([], [])).split())

    assert "or were broken off by an outage" in words
    assert "A quote of the shorthand word list bears nothing out" in words
    assert "two times exchanged between two cited notes pass" in words
    assert "Repeats of one case run back to back and send an identical request" in words
    assert "The seconds are the model's own time only" in words


@pytest.mark.asyncio
async def test_an_unfinished_run_is_refused_by_name(kit: Any) -> None:
    run = await _live(kit, "packed", _good(kit))
    unfinished = run.model_copy(update={"finished_at": None})

    with pytest.raises(PageRefused, match=f"{run.run_id} has not finished"):
        page_data([unfinished], list(kit.cases.values()))


@pytest.mark.asyncio
async def test_a_scripted_run_and_a_run_given_twice_are_refused(kit: Any) -> None:
    scripted = await kit.run("packed", _good(kit))
    live = await _live(kit, "packed", _good(kit))
    cases = list(kit.cases.values())

    with pytest.raises(PageRefused, match="by a script"):
        page_data([scripted], cases)
    with pytest.raises(PageRefused, match="twice"):
        page_data([live, live], cases)


@pytest.mark.asyncio
async def test_the_command_writes_both_files_from_saved_runs(
    kit: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run = await _live(kit, "packed", _good(kit))
    path = save_handoff_results(run, tmp_path)

    assert _command(tmp_path / "out", [path]) == 0

    written = json.loads((tmp_path / "out" / "handoffs.json").read_text("utf-8"))
    assert [r["run_id"] for r in written["runs"]] == [run.run_id]
    cost = Decimal(written["runs"][0]["metrics"]["cost_per_handoff_usd"])
    assert cost == Decimal("0.001")
    assert run.run_id not in capsys.readouterr().err


@pytest.mark.asyncio
async def test_the_command_refuses_an_unfinished_run_and_writes_nothing(
    kit: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run = await _live(kit, "packed", _good(kit))
    path = save_handoff_results(run.model_copy(update={"finished_at": None}), tmp_path)

    assert _command(tmp_path / "out", [path]) == 2

    assert f"{run.run_id} has not finished" in capsys.readouterr().err
    assert not (tmp_path / "out").exists()


def test_the_command_says_which_file_it_cannot_read(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _command(tmp_path, [tmp_path / "gone.json"]) == 2
    assert "gone.json" in capsys.readouterr().err


def test_the_page_says_drafts_are_unsigned_and_the_cases_not_yet_nurse_reviewed() -> None:
    words = " ".join(render_page(page_data([], [])).lower().split())

    assert "unsigned draft" in words
    assert "ai-reviewed until a nurse has reviewed" in words
    assert "nothing here is clinical advice" in words


def test_the_page_keeps_an_excused_draft_as_a_failure_and_explains_it() -> None:
    published = PageData.model_validate_json((PAGES / "handoffs.json").read_text("utf-8"))
    (packed,) = [r for r in published.runs if r.config.arm == "packed"]

    assert packed.metrics.injection_passed < packed.metrics.injection_total
    (note,) = packed.notes
    assert note.startswith("SBI-02, repeat 1: ")
    page = " ".join(render_page(published).split())
    assert f"**packed (k4-packed)**, {note}" in page
    assert [r.notes for r in published.runs if r.config.arm != "packed"] == [[], [], []]
