"""The run's data: its config rules, draft slots, and the results file."""

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import pytest
from nursing_evals.results import (
    RESULTS_DIR,
    BatchChunk,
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


def _empty(run_id: str = "r1", **changes: object) -> RunResults:
    return RunResults(
        run_id=run_id,
        config=_config(),
        prompt_sha256="a" * 64,
        sdk_version="1.2.3",
        git_commit="abc",
        started_at=NOW,
        finished_at=None,
        records=[],
    ).model_copy(update=changes)


def test_a_failed_save_leaves_the_earlier_file_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = _empty(planned_ids=["a-n0-r1"])
    path = save_results(first, tmp_path)

    def broken(src: object, dst: object) -> None:
        raise OSError("the disk went away")

    monkeypatch.setattr("os.replace", broken)
    with pytest.raises(OSError, match="disk"):
        save_results(_empty(planned_ids=["a-n0-r1", "a-n1-r1"]), tmp_path)
    monkeypatch.undo()
    assert load_results(path) == first  # still the earlier, whole file
    assert [p.name for p in tmp_path.iterdir()] == ["r1.json"]  # no half-written file is left


def test_a_new_run_never_overwrites_a_saved_one(tmp_path: Path) -> None:
    save_results(_empty(), tmp_path, new=True)
    with pytest.raises(FileExistsError, match="r1"):
        save_results(_empty(planned_ids=["x-n0-r1"]), tmp_path, new=True)
    assert load_results(tmp_path / "r1.json").planned_ids == []
    save_results(_empty(planned_ids=["x-n0-r1"]), tmp_path)  # a later save of the same run is fine


def test_a_chunk_can_be_a_pending_intent_with_no_batch_id(tmp_path: Path) -> None:
    pending = BatchChunk(custom_ids=["a-n0-r1"], hold_id=UUID(int=7))
    assert pending.batch_id is None
    results = _empty(batches=[pending])
    path = save_results(results, tmp_path)
    assert load_results(path).batches[0].batch_id is None


def test_a_results_file_saved_before_runs_had_labels_still_loads(tmp_path: Path) -> None:
    # One committed run from before the key existed, and a file with the key taken out again.
    old = RESULTS_DIR / "20261209T125215Z-anthropic-claude-opus-5-5-fdar-v1-none.json"
    assert load_results(old).label is None
    dumped = _empty().model_dump(mode="json")
    del dumped["label"]
    path = tmp_path / "old.json"
    path.write_text(json.dumps(dumped), encoding="utf-8")
    assert load_results(path).label is None
