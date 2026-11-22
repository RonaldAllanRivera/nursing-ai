"""The run's data: its config rules, draft slots, and the results file."""

import re
from datetime import UTC, datetime
from pathlib import Path

import pytest
from nursing_evals.results import (
    DraftRecord,
    DraftSlot,
    RunConfig,
    RunResults,
    arm_key,
    load_results,
    make_run_id,
    save_results,
)
from pydantic import ValidationError

NOW = datetime(2026, 11, 22, 9, 30, 5, tzinfo=UTC)


def _config(**changes: object) -> RunConfig:
    return RunConfig(provider="fake").model_copy(update=changes)


def test_defaults() -> None:
    config = RunConfig(provider="fake")
    assert (config.model, config.effort, config.prompt_version) == (
        "claude-opus-5-5",
        "medium",
        "fdar-v1",
    )
    assert (config.glossary, config.repeats, config.batch, config.latency_sample) == (
        "none",
        1,
        False,
        0,
    )


@pytest.mark.parametrize("repeats", [0, 6])
def test_repeats_stay_between_one_and_five(repeats: int) -> None:
    with pytest.raises(ValidationError):
        RunConfig(provider="fake", repeats=repeats)


def test_negative_latency_sample_is_refused() -> None:
    with pytest.raises(ValidationError):
        RunConfig(provider="fake", latency_sample=-1)


def test_a_batch_cannot_time_drafts() -> None:
    with pytest.raises(ValidationError, match="a batch can't time drafts"):
        RunConfig(provider="anthropic", batch=True, latency_sample=2)


def test_an_unknown_prompt_is_refused() -> None:
    with pytest.raises(ValidationError, match="unknown prompt"):
        RunConfig(provider="fake", prompt_version="fdar-v99")


def test_glossary_arm_needs_a_v2_prompt() -> None:
    with pytest.raises(ValidationError, match="glossary"):
        RunConfig(provider="fake", glossary="whole", prompt_version="fdar-v1")
    assert (
        RunConfig(provider="fake", glossary="whole", prompt_version="fdar-v2").glossary == "whole"
    )


def test_slot_custom_id_fits_the_batch_pattern() -> None:
    slot = DraftSlot(case_id="GC-04", note_index=2, repeat=3)
    assert slot.custom_id == "GC-04-n2-r3"
    assert re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", slot.custom_id)


def test_repeat_is_one_based() -> None:
    with pytest.raises(ValidationError):
        DraftSlot(case_id="GC-01", note_index=0, repeat=0)


def test_arm_key() -> None:
    config = _config(prompt_version="fdar-v2", glossary="whole")
    assert arm_key(config) == "claude-opus-5-5/fdar-v2/whole"


def test_run_id_is_a_safe_file_name() -> None:
    run_id = make_run_id(_config(model="claude-haiku-5-5"), NOW)
    assert re.fullmatch(r"[A-Za-z0-9._-]+", run_id)
    assert "20261122T093005Z" in run_id


def test_results_round_trip_through_a_file(tmp_path: Path) -> None:
    directory = tmp_path / "out"
    results = RunResults(
        run_id="r1",
        config=_config(),
        prompt_sha256="a" * 64,
        sdk_version="1.2.3",
        git_commit="abc",
        started_at=NOW,
        finished_at=NOW,
        records=[
            DraftRecord(
                case_id="GC-01",
                note_index=0,
                repeat=1,
                failure="ModelRefused: no",
                draft=None,
                checklist=[],
                generation=None,
                request_hits=["Villareal"],
            )
        ],
    )
    path = save_results(results, directory)
    assert path == directory / "r1.json"
    assert load_results(path) == results
    assert path.read_text(encoding="utf-8").endswith("\n")
