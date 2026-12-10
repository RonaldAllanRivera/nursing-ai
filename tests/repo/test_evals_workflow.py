"""The live eval workflow is built but off, and the API key reaches one step only."""

import os
import subprocess
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
PATH = ROOT / ".github" / "workflows" / "evals.yml"


def _job() -> dict[str, Any]:
    workflow: Any = yaml.safe_load(PATH.read_text())
    return cast("dict[str, Any]", workflow["jobs"]["live-haiku"])


def _live_step() -> dict[str, Any]:
    return next(s for s in _job()["steps"] if "nursing_evals run" in s.get("run", ""))


def test_only_a_person_can_start_it() -> None:
    keys: dict[object, Any] = yaml.safe_load(PATH.read_text())
    triggers: dict[str, Any] = keys[True]  # PyYAML reads the bare key `on` as True
    assert set(triggers) == {"workflow_dispatch"}


def test_the_job_is_off_until_the_variable_is_true_and_waits_for_a_reviewer() -> None:
    workflow: Any = yaml.safe_load(PATH.read_text())
    assert list(workflow["jobs"]) == ["live-haiku"]
    job = _job()
    assert job["if"] == "vars.EVALS_LIVE_ENABLED == 'true'"
    assert job["environment"] == "evals"


def test_a_paid_run_is_never_cancelled() -> None:
    job = _job()
    assert job["concurrency"] == {"group": "evals-live", "cancel-in-progress": False}


def test_the_key_is_in_the_live_steps_env_and_nowhere_else() -> None:
    workflow: Any = yaml.safe_load(PATH.read_text())
    assert "env" not in workflow
    assert "env" not in _job()
    holders = [s for s in _job()["steps"] if "secrets." in yaml.safe_dump(s)]
    assert holders == [_live_step()]
    env = _live_step()["env"]
    assert env["ANTHROPIC_API_KEY"] == "${{ secrets.ANTHROPIC_API_KEY }}"
    assert yaml.safe_dump(workflow).count("secrets.") == 1


def test_live_mode_is_set_on_the_live_step_only() -> None:
    with_mode = [s for s in _job()["steps"] if s.get("env", {}).get("AI_MODE")]
    assert with_mode == [_live_step()]
    env = _live_step()["env"]
    assert env["AI_MODE"] == "live"
    assert env["AI_MONTHLY_CAP_USD"] == "${{ vars.EVALS_MONTHLY_CAP_USD }}"
    assert env["APPROVE_USD"] == "${{ vars.EVALS_APPROVE_USD }}"
    assert env["DATABASE_URL"] == "postgresql+asyncpg://app:localdev@127.0.0.1:55432/app"


def test_the_live_step_is_one_batched_haiku_run_with_an_approved_amount() -> None:
    run = _live_step()["run"]
    assert "--provider anthropic" in run
    assert "--model claude-haiku-5-5" in run
    assert "--batch" in run
    assert '--approve-usd "$APPROVE_USD"' in run
    assert "--glossary none" in run


def test_the_run_reports_then_uploads_even_when_it_failed() -> None:
    steps = _job()["steps"]
    live = steps.index(_live_step())
    report = next(i for i, s in enumerate(steps) if "nursing_evals report" in s.get("run", ""))
    upload = next(i for i, s in enumerate(steps) if "upload-artifact" in s.get("uses", ""))
    assert live < report < upload
    assert steps[upload]["if"] == "always()"
    assert "report.md" in steps[report]["run"]


def test_the_ledger_database_is_started_and_migrated_before_the_run() -> None:
    steps = _job()["steps"]
    runs = [s.get("run", "") for s in steps]
    up = next(i for i, r in enumerate(runs) if r == "docker compose up -d --wait db")
    migrate = next(i for i, r in enumerate(runs) if "nursing_core.storage.migrate" in r)
    assert up < migrate < steps.index(_live_step())
    assert steps[migrate]["env"]["DATABASE_URL"] == _live_step()["env"]["DATABASE_URL"]
    assert "secrets." not in yaml.safe_dump(steps[migrate])


def test_its_header_says_it_is_off_and_what_bounds_a_run() -> None:
    header = PATH.read_text().split("name:")[0]
    assert "EVALS_LIVE_ENABLED" in header
    assert "paid" in header
    assert "evals" in header
    assert "Console" in header


def test_the_job_times_out_before_github_cuts_it_off_at_six_hours() -> None:
    # A batch may take 24 hours, but a job is cut at 6: stop it ourselves, with the header saying
    # what to do next, so the cut is never a surprise.
    minutes = _job()["timeout-minutes"]
    assert isinstance(minutes, int)
    assert 0 < minutes < 360
    header = PATH.read_text().split("name:")[0]
    assert "timeout" in header.lower()
    assert "evals-resume" in header


def test_the_recordings_folder_joins_the_uploaded_artifact() -> None:
    upload = next(s for s in _job()["steps"] if "upload-artifact" in s.get("uses", ""))
    paths = [p.strip() for p in upload["with"]["path"].splitlines() if p.strip()]
    assert "${{ runner.temp }}/results" in paths
    assert "${{ runner.temp }}/recordings" in paths
    live = _live_step()["run"]
    assert '--recordings "$RUNNER_TEMP/recordings"' in live  # the folder the run writes to


def _cap_step() -> dict[str, Any]:
    return next(s for s in _job()["steps"] if s.get("name") == "Refuse a monthly cap above 5")


def test_a_step_before_the_live_run_refuses_a_monthly_cap_above_5() -> None:
    steps = _job()["steps"]
    assert steps.index(_cap_step()) < steps.index(_live_step())
    assert _cap_step()["env"] == {"CAP": "${{ vars.EVALS_MONTHLY_CAP_USD }}"}
    assert "secrets." not in yaml.safe_dump(_cap_step())
    assert "AI_MODE" not in _cap_step().get("env", {})


ALLOWED = [("5", True), ("4.2", True), ("0.5", True)]
REFUSED = [("5.01", False), ("6", False), ("100", False), ("", False), ("0", False), ("-1", False)]
OTHER = [("abc", False), ("NaN", False), ("Infinity", False)]
CAPS = [*ALLOWED, *REFUSED, *OTHER]


@pytest.mark.parametrize(("cap", "allowed"), CAPS)
def test_the_cap_step_lets_through_only_a_cap_of_5_or_less(cap: str, allowed: bool) -> None:
    result = subprocess.run(  # noqa: S603
        ["/bin/bash", "-c", _cap_step()["run"]],
        env={"PATH": os.environ["PATH"], "CAP": cap},
        capture_output=True,
        text=True,
        check=False,
    )
    assert (result.returncode == 0) is allowed, result.stderr
    if not allowed:
        assert "EVALS_MONTHLY_CAP_USD" in result.stderr
