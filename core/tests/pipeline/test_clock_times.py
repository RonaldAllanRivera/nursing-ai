"""Which words of a line or a note are read as clock times."""

import pytest
from nursing_core.pipeline.clock_times import clock_times, possible_times, same_time


def _times(text: str) -> list[str]:
    return [f"{t.minutes // 60:02d}:{t.minutes % 60:02d}" for t in clock_times(text)]


@pytest.mark.parametrize(
    ("text", "times"),
    [
        ("BP 124/76 (1430), 106/64 (1800)", ["14:30", "18:00"]),
        ("By 2030 BP 98/58", ["20:30"]),
        ("From 1430 to 2030 BP dropped.", ["14:30", "20:30"]),
        ("Between 1430 and 2030, BP dropped.", ["14:30", "20:30"]),
        ("1800 BP 106/64", ["18:00"]),
        ("1800 - BP 106/64", ["18:00"]),
        ("0600 BP 132/80; 2030 BP 98/58.", ["06:00", "20:30"]),
        ("Notes at 1430, 1800 and 2030.", ["14:30", "18:00", "20:30"]),
        ("paracetamol 500mg PO given 1810", ["18:10"]),
        ("acetaminophen 650 mg PO given 2015.", ["20:15"]),
        ("wala nang LBM simula 1800", ["18:00"]),
        ("ROD notified 1805", ["18:05"]),
        ("Latest vitals 2030: BP 98/58.", ["20:30"]),
    ],
)
def test_four_digits_that_a_ward_reads_as_a_time(text: str, times: list[str]) -> None:
    assert _times(text) == times


@pytest.mark.parametrize(
    "text",
    [
        "UO up from 1500 to 1800",
        "UO increased by 1800",
        "BP 106/64 1800",
        "UO 1800",
        "UO (1800)",
        "CBG 1800",
        "given 1800 mL",
        "Paracetamol 1800 mg",
        "1500 mL to 1800 mL",
        "seen at 14:00, 1800 mL infused",
    ],
)
def test_a_dose_or_a_reading_is_no_time(text: str) -> None:
    assert [t for t in _times(text) if t != "14:00"] == []


@pytest.mark.parametrize(
    ("text", "times"),
    [
        ("BP stable 0100-0500", ["01:00", "05:00"]),
        ("from 10:00-11:30 PM", ["10:00", "23:30"]),
        ("between 8-9 AM", ["09:00"]),
        ("NPO from 24:00", ["00:00"]),
        ("NPO from 12MN", ["00:00"]),
        ("lunch at 12 noon", ["12:00"]),
        ("lunch at 12NN", ["12:00"]),
    ],
)
def test_ranges_noon_and_midnight_are_times(text: str, times: list[str]) -> None:
    assert _times(text) == times


def _possible(text: str) -> list[str]:
    return [f"{t.minutes // 60:02d}:{t.minutes % 60:02d}" for t in possible_times(text)]


@pytest.mark.parametrize(
    ("text", "times"),
    [
        ("ROD informed 1805", ["18:05"]),
        ("PNSS started 1430", ["14:30"]),
        ("CBC sent 1400", ["14:00"]),
        ("FC inserted 1600", ["16:00"]),
        ("paracetamol PO 1400", ["14:00"]),
        ("turned 1400/1600/1800", ["14:00", "16:00", "18:00"]),
        ("given @ 8", ["08:00"]),
        ("NPO post midnight", ["00:00"]),
        ("NPO p MN", ["00:00"]),
    ],
)
def test_a_note_may_write_a_time_after_any_word(text: str, times: list[str]) -> None:
    assert _possible(text) == times


@pytest.mark.parametrize(
    "text",
    [
        "UO 1800",
        "UO (1800)",
        "total output 1500",
        "IVF 1200",
        "UO up from 1500 to 1800",
        "given 1800 mL",
        "Paracetamol 1000 mg",
        "drained 1200",
        "seen 11/18/2026",
        "18 Nov 2026",
        "pain at 8/10",
        "SpO2 at 92%",
        "O2 at 2 L",
        "CBG 1400",
    ],
)
def test_a_quantity_is_not_even_a_possible_time(text: str) -> None:
    assert _possible(text) == []


@pytest.mark.parametrize(
    ("one", "other", "same"),
    [
        ("10:00 AM", "10:00", True),
        ("10:00 PM", "10:00", True),
        ("8:00", "8 PM", True),
        ("10:00 AM", "10:00 PM", False),
        # A zero in front, or four digits, is a 24-hour time.
        ("08:00", "8 PM", False),
        ("0800", "8 PM", False),
        ("20:00", "8 PM", True),
        # Two times with no AM or PM are compared as written.
        ("9:00", "21:00", False),
        ("9:00", "09:00", True),
    ],
)
def test_a_time_with_no_am_or_pm_may_be_either(one: str, other: str, same: bool) -> None:
    (a,), (b,) = clock_times(f"at {one}"), clock_times(f"at {other}")
    assert same_time(a, b) is same
    assert same_time(b, a) is same
