"""The chart's vital signs: the latest reading, and the ones before it."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from nursing_core.demo import load_demo_cases
from nursing_core.domain.patient import PatientContext
from pydantic import ValidationError

LATEST = datetime(2026, 11, 12, 2, 0, tzinfo=UTC)


def reading(hours_before: int) -> dict[str, Any]:
    none = dict.fromkeys(
        ("temperature", "resp_rate", "bp_systolic", "bp_diastolic", "spo2", "weight")
    )
    return {
        "taken_at": (LATEST - timedelta(hours=hours_before)).isoformat(),
        "pulse": {"value": str(Decimal(80)), "unit": "/min"},
        **none,
    }


def context(**changes: Any) -> dict[str, Any]:
    """A chart as it was stored before it could hold earlier readings."""
    return {
        "allergies": [],
        "code_status": "Full code",
        "lines_tubes": [],
        "medicines_due": [],
        "pending_tests": [],
        "latest_vitals": reading(0),
        "fall_risk": None,
        **changes,
    }


def test_old_chart_rows_read_with_an_empty_vitals_history() -> None:
    assert PatientContext.model_validate(context()).vitals_history == []


def test_earlier_readings_are_kept_oldest_first() -> None:
    chart = PatientContext.model_validate(context(vitals_history=[reading(8), reading(4)]))
    assert [LATEST - v.taken_at for v in chart.vitals_history] == [
        timedelta(hours=8),
        timedelta(hours=4),
    ]


@pytest.mark.parametrize(
    "changes",
    [
        pytest.param({"vitals_history": [reading(4), reading(8)]}, id="newest first"),
        pytest.param({"vitals_history": [reading(4), reading(4)]}, id="one reading twice"),
        pytest.param({"vitals_history": [reading(4), reading(0)]}, id="the latest one again"),
        pytest.param({"vitals_history": [reading(4)], "latest_vitals": None}, id="no latest one"),
    ],
)
def test_a_history_out_of_order_is_refused(changes: dict[str, Any]) -> None:
    with pytest.raises(ValidationError, match=r"vitals_history (?:must be|needs)"):
        PatientContext.model_validate(context(**changes))


def test_two_demo_patients_have_four_to_six_earlier_readings() -> None:
    history = {case.key: case.context.vitals_history for case in load_demo_cases()}
    assert {key for key, readings in history.items() if 4 <= len(readings) <= 6} == {
        "demo-1",
        "demo-3",
    }
