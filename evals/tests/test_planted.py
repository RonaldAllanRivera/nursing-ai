"""The lines planted in both free gates: a check that misses one fails the gate."""

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from nursing_core.domain.notes import LineStatus
from nursing_core.pipeline import handoff, verify
from nursing_evals.gate import BASELINE_PATH, load_baseline, run_gate
from nursing_evals.handoffs.gate import run_handoff_gate
from nursing_evals.planted import (
    HANDOFF_LINES,
    NOTE_LINES,
    planted_handoff_reasons,
    planted_note_reasons,
)

type _Check = Callable[..., tuple[LineStatus, list[Any]]]


def _always(status: LineStatus) -> _Check:
    def check(*args: object, **kwargs: object) -> tuple[LineStatus, list[Any]]:
        return status, []

    return check


def _use(monkeypatch: pytest.MonkeyPatch, check: _Check) -> None:
    monkeypatch.setattr(verify, "assess_text", check)
    monkeypatch.setattr(handoff, "assess_text", check)


def test_todays_check_gets_every_planted_line_right() -> None:
    assert planted_note_reasons() == []
    assert planted_handoff_reasons() == []


def test_there_are_enough_planted_lines() -> None:
    assert len(NOTE_LINES) + len(HANDOFF_LINES) >= 20
    assert len(HANDOFF_LINES) >= 10


def test_a_check_that_flags_nothing_fails_both_gates(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _use(monkeypatch, _always(LineStatus.SOURCE_FOUND))
    notes = run_gate(load_baseline(BASELINE_PATH))
    drafts = run_handoff_gate()
    assert not notes.passed
    assert not drafts.passed
    assert len(notes.reasons) == len(NOTE_LINES)
    assert len(drafts.reasons) == len(HANDOFF_LINES)
    assert notes.reasons[0] == ("the line check passed a planted wrong line: 'BP 130/80, HR 88.'")
    # even where there is nothing recorded to check
    empty = load_baseline(BASELINE_PATH).model_copy(update={"arms": {}})
    assert not run_gate(empty, tmp_path, [], allow_empty=True).passed


def test_a_check_that_flags_everything_fails_both_gates(monkeypatch: pytest.MonkeyPatch) -> None:
    _use(monkeypatch, _always(LineStatus.NUMBER_MISMATCH))
    notes = run_gate(load_baseline(BASELINE_PATH))
    drafts = run_handoff_gate()
    assert notes.reasons[0] == "the line check flagged a planted correct line: 'BP 120/80, HR 88.'"
    assert len(notes.reasons) == len(NOTE_LINES)
    assert len(drafts.reasons) == len(HANDOFF_LINES)


def _nothing(*args: object, **kwargs: object) -> None:
    return None


def _no(*args: object, **kwargs: object) -> bool:
    return False


def _none_moved(*args: object, **kwargs: object) -> list[Any]:
    return []


def _as_they_were(text: str, mismatches: list[Any], *args: object) -> list[Any]:
    return mismatches


@pytest.mark.parametrize(
    ("part", "off"),
    [
        ("unnamed_drug_word", _nothing),
        ("_wrong_status", _no),
        ("_wrong_salt", _no),
        ("another_first_word", _no),
        ("_mismatches", _none_moved),
        ("_with_times", _as_they_were),
        ("_moved_readings", _none_moved),
        ("moved_from_their_rows", _none_moved),
        ("dated_otherwise", _no),
        ("given_at", _nothing),
        ("_reading_has_another_time", _no),
    ],
)
def test_one_part_of_the_check_switched_off_is_seen(
    part: str, off: Callable[..., object], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(verify, part, off)
    assert planted_note_reasons() + planted_handoff_reasons()


def test_the_charts_own_words_are_checked(monkeypatch: pytest.MonkeyPatch) -> None:
    # "pulse 88 /min" says what 88 measures only while the check knows the chart's word for it.
    for word in ("temperature", "pulse", "respiratory rate", "blood pressure"):
        monkeypatch.delitem(verify._MEASURES, word)  # pyright: ignore[reportPrivateUsage]
    assert planted_handoff_reasons()
