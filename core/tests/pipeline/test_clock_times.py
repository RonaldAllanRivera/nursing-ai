"""Which words of a line or a note are read as clock times."""

import pytest
from nursing_core.pipeline.clock_times import clock_times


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
