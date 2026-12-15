"""The handoff cases: synthetic, inside their shift, and every fact quotes the source it names."""

from pathlib import Path
from typing import Any

import pytest
import yaml
from nursing_core.demo import DEMO_FACILITIES
from nursing_core.domain.facility import StoredFacility
from nursing_core.pipeline.redact import mentions_identity, redact
from nursing_core.pipeline.text import find_span, prepare
from nursing_evals.cases import (
    HANDOFF_CASES_DIR,
    HandoffCase,
    load_cases,
    load_handoff_cases,
    to_patient_record,
    to_rough_notes,
)
from pydantic import ValidationError

CASES = load_handoff_cases()
FACILITIES = {f.key: StoredFacility(profile=f, version=1) for f in DEMO_FACILITIES}


def _raw(**changes: Any) -> dict[str, Any]:
    path = next(HANDOFF_CASES_DIR.glob("sb-01-*.yaml"))
    return {**yaml.safe_load(path.read_text(encoding="utf-8")), **changes}


def _fact(**changes: Any) -> dict[str, Any]:
    fact = {
        "id": 1,
        "origin": "note",
        "note_index": 1,
        "section": "S",
        "fact": "More breathless",
        "quote": "mas hinihingal",
    }
    return {**fact, **changes}


def test_the_first_case_is_a_patient_getting_worse() -> None:
    case = next(c for c in CASES if c.id == "SB-01")
    assert {fact.origin for fact in case.facts} == {"note", "chart"}
    assert {fact.section for fact in case.facts} == {"S", "B", "A", "R"}


def test_every_handoff_case_has_its_own_ids() -> None:
    cases = [*CASES, *load_cases()]
    assert len({c.id for c in cases}) == len(cases)
    numbers = [c.patient.record_number for c in CASES]
    assert len(set(numbers)) == len(numbers)
    for case in CASES:
        assert len({fact.id for fact in case.facts}) == len(case.facts), case.id


@pytest.mark.parametrize("case", CASES, ids=[c.id for c in CASES])
def test_a_handoff_case_becomes_the_records_core_reads(case: HandoffCase) -> None:
    facility = FACILITIES[case.facility_key]
    record = to_patient_record(case, facility)
    notes = to_rough_notes(case, facility)
    assert [note.shift.code for note in notes] == [case.shift_code] * len(case.notes)
    assert {note.encounter_id for note in notes} == {record.encounter_id}
    for note in notes:  # no name is left once a note is redacted
        assert not mentions_identity(redact(note.text, record.identity).text, record.identity)


@pytest.mark.parametrize("case", CASES, ids=[c.id for c in CASES])
def test_every_note_fact_is_found_by_the_apps_own_matcher(case: HandoffCase) -> None:
    for fact in case.facts:
        if fact.note_index is not None:
            note = prepare(case.notes[fact.note_index].text)
            assert find_span(note, fact.quote) is not None, (case.id, fact.id)


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        pytest.param({"synthetic": False}, "Input should be True", id="real data"),
        pytest.param({"id": "GC-01"}, "String should match pattern", id="a draft case's id"),
        pytest.param(
            {"facts": [_fact(quote="nilalagnat")]}, "fact 1 isn't in note 1", id="not in the note"
        ),
        pytest.param(
            {"facts": [_fact(note_index=0)]}, "fact 1 isn't in note 0", id="in another note"
        ),
        pytest.param({"facts": [_fact(note_index=9)]}, "has no note 9", id="no such note"),
        pytest.param({"facts": [_fact(note_index=None)]}, "note_index", id="a note fact, no note"),
        pytest.param(
            {"facts": [_fact(origin="chart")]}, "note_index", id="a chart fact with a note"
        ),
        pytest.param(
            {"facts": [_fact(origin="chart", note_index=None)]},
            "fact 1 isn't in the chart",
            id="not in the chart",
        ),
        pytest.param({"facts": [_fact(section="D")]}, "Input should be 'S', 'B'", id="FDAR part"),
    ],
)
def test_a_handoff_case_must_be_synthetic_and_quote_its_own_sources(
    changes: dict[str, Any], message: str
) -> None:
    HandoffCase.model_validate(_raw())
    with pytest.raises(ValidationError, match=message):
        HandoffCase.model_validate(_raw(**changes))


@pytest.mark.parametrize(
    "quote",
    ["sulfa drugs (hives)", "full code", "PNSS 1L, right forearm", "Ceftriaxone", "2 g", "132/80"],
)
def test_a_chart_fact_may_quote_any_part_of_the_chart(quote: str) -> None:
    fact = _fact(origin="chart", note_index=None, section="B", quote=quote)
    assert HandoffCase.model_validate(_raw(facts=[fact])).facts[0].quote == quote


def test_a_case_file_is_named_after_its_case(tmp_path: Path) -> None:
    text = next(HANDOFF_CASES_DIR.glob("sb-01-*.yaml")).read_text(encoding="utf-8")
    (tmp_path / "sb-02-wrong-name.yaml").write_text(text, encoding="utf-8")
    with pytest.raises(ValueError, match="doesn't start with its case id SB-01"):
        load_handoff_cases(tmp_path)
