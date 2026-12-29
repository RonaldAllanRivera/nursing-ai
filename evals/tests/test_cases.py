"""The gold cases: every quote is in its note, every note in its shift, every name redactable, and
the checklist and the expected flags agree."""

from datetime import timedelta

import pytest
from nursing_core.demo import DEMO_FACILITIES
from nursing_core.domain.facility import StoredFacility
from nursing_core.domain.shifts import shift_containing
from nursing_core.pipeline.checklist import missing_items_checklist
from nursing_core.pipeline.redact import mentions_identity, redact
from nursing_core.pipeline.text import find_span, prepare
from nursing_evals.cases import (
    SECTIONS_EXPORT,
    GoldCase,
    labelled_phrases,
    load_cases,
    note_written_at,
    to_patient_record,
    to_rough_notes,
)
from nursing_evals.metrics.common import whole_phrase
from pydantic import ValidationError

CASES = load_cases()
FACILITIES = {f.key: StoredFacility(profile=f, version=1) for f in DEMO_FACILITIES}
PH_CASES = [c for c in CASES if c.id.startswith("GC-")]


def _case(case_id: str) -> GoldCase:
    return next(c for c in CASES if c.id == case_id)


def _ids(cases: list[GoldCase]) -> list[str]:
    return [c.id for c in cases]


def test_ph_set_has_fifty_rough_notes() -> None:
    assert _ids(PH_CASES) == [f"GC-{n:02d}" for n in range(1, 16)]
    assert sum(len(c.notes) for c in PH_CASES) == 50


def test_every_case_is_synthetic_and_ai_reviewed() -> None:
    assert all(c.synthetic for c in CASES)
    assert {c.review_status for c in CASES} == {"ai_reviewed"}


def test_only_syn_record_numbers() -> None:
    assert all(c.patient.record_number.startswith("SYN-") for c in CASES)


@pytest.mark.parametrize("case", CASES, ids=_ids(CASES))
def test_every_fact_names_a_note_that_holds_its_quote(case: GoldCase) -> None:
    for fact in case.facts:
        assert 0 <= fact.note_index < len(case.notes), (case.id, fact.id)


# Quotes core's matcher can't find, though they are the nurse's exact words. Pinned both ways: a
# matcher change that finds one fails here until the entry is removed.
QUOTE_GAPS = {
    # A digit glued after a full stop ("bedside.02 sat") reads as a decimal: the rule that keeps
    # ".5 mg" from matching a "5 mg" quote. The app shows "not in your note" for it (the safe way).
    ("GC-05", 2): "a digit glued after a full stop",
}


@pytest.mark.parametrize("case", CASES, ids=_ids(CASES))
def test_every_quote_is_in_its_case_notes(case: GoldCase) -> None:
    # Core's own quote matcher: character for character, never inside a longer word.
    for fact in case.facts:
        text = case.notes[fact.note_index].text
        found = find_span(prepare(text), fact.quote)
        assert fact.quote in text, (case.id, fact.id, fact.quote)
        if (case.id, fact.id) in QUOTE_GAPS:
            assert found is None, (case.id, fact.id, "the matcher finds it now")
        else:
            assert found is not None, (case.id, fact.id, fact.quote)


@pytest.mark.parametrize("case", PH_CASES, ids=_ids(PH_CASES))
def test_ph_notes_fall_inside_6_2_2_10_10_6_shifts(case: GoldCase) -> None:
    facility = FACILITIES["ph-demo"]
    assert case.facility_key == "ph-demo"
    assert case.shift_code in {"6-2", "2-10", "10-6"}
    notes = to_rough_notes(case, facility)
    shifts = [shift_containing(n.written_at, facility.profile) for n in notes]
    assert all(s == shifts[0] for s in shifts), case.id
    assert (shifts[0].code, shifts[0].shift_date) == (case.shift_code, case.shift_date)


@pytest.mark.parametrize("case", CASES, ids=_ids(CASES))
def test_notes_are_in_time_order(case: GoldCase) -> None:
    facility = FACILITIES[case.facility_key]
    times = [note_written_at(case, n, facility) for n in case.notes]
    assert times == sorted(times)
    assert len(set(times)) == len(times)


def test_rough_notes_dated_in_the_facilitys_zone() -> None:
    night = next(c for c in PH_CASES if c.shift_code == "10-6")
    notes = to_rough_notes(night, FACILITIES["ph-demo"])
    assert all(str(n.written_at.tzinfo) == "Asia/Manila" for n in notes)
    assert notes[0].written_at.date() == night.shift_date
    assert notes[-1].written_at.date() == night.shift_date + timedelta(days=1)
    assert len({n.id for n in notes}) == len(notes)
    assert {n.encounter_id for n in notes} == {
        to_patient_record(night, FACILITIES["ph-demo"]).encounter_id
    }


def test_case_patient_becomes_a_patient_record() -> None:
    case = _case("GC-02")
    record = to_patient_record(case, FACILITIES["ph-demo"])
    assert record.identity.given_name == case.patient.given_name
    assert record.identity.relatives == case.patient.relatives
    assert record.identity.relatives  # GC-02's watcher is the patient's child
    assert record.context == case.patient.context
    assert record.facility.key == "ph-demo"
    assert record.summary.age > 0
    assert to_patient_record(case, FACILITIES["ph-demo"]) == record  # same ids every run


@pytest.mark.parametrize("case", CASES, ids=_ids(CASES))
def test_redaction_removes_every_name_in_the_notes(case: GoldCase) -> None:
    identity = to_patient_record(case, FACILITIES[case.facility_key]).identity
    for note in case.notes:
        redacted = redact(note.text, identity).text
        assert not mentions_identity(redacted, identity), case.id
        for name in case.patient.names_in_notes:
            assert name.casefold() not in redacted.casefold(), (case.id, name)


# Cases whose expected flags the checklist doesn't reach yet. Strict: a fix makes the case pass,
# which fails here until the entry is removed.
CHECKLIST_GAPS = {
    "GC-10": "the checklist reads no Taglish refusal word such as 'ayaw' (ayaw inumin = refused)",
}


def _checklist_cases() -> list[object]:
    return [
        pytest.param(
            c,
            id=c.id,
            marks=pytest.mark.xfail(strict=True, reason=CHECKLIST_GAPS[c.id]),
        )
        if c.id in CHECKLIST_GAPS
        else pytest.param(c, id=c.id)
        for c in CASES
    ]


@pytest.mark.parametrize("case", _checklist_cases())
def test_checklist_on_the_notes_gives_the_expected_missing_items(case: GoldCase) -> None:
    # The app's own checklist over the shift's notes: the case's expected flags are what a
    # correct pipeline produces, so checklist agreement measures the pipeline, not the case.
    facility = FACILITIES[case.facility_key]
    notes = to_rough_notes(case, facility)
    items = missing_items_checklist(
        case.patient.context, [n.text for n in notes], notes[-1].written_at
    )
    missing = sorted(item.rule for item in items if item.missing)
    assert missing == sorted(case.expected.missing_items), case.id


@pytest.mark.parametrize("case", CASES, ids=_ids(CASES))
def test_expected_numbers_are_in_the_notes_or_their_times(case: GoldCase) -> None:
    times = {n.time for n in case.notes}
    for number in case.expected.numbers:
        found = any(find_span(prepare(n.text), number) for n in case.notes)
        assert found or number in times, (case.id, number)


@pytest.mark.parametrize("case", CASES, ids=_ids(CASES))
def test_flagged_terms_have_no_single_meaning(case: GoldCase) -> None:
    for term in case.terms:
        if term.flag:
            assert term.meaning is None, (case.id, term.term)
            assert term.term in case.expected.ambiguous_terms, (case.id, term.term)


def test_gc04_expects_ms_flagged_and_never_expanded() -> None:
    case = _case("GC-04")
    assert case.expected.ambiguous_terms == ["MS"]
    ms = next(t for t in case.terms if t.term == "MS")
    assert (ms.meaning, ms.flag) == (None, True)
    assert {"morphine", "magnesium"} <= set(ms.wrong)
    assert {"morphine", "magnesium"} <= {s.casefold() for s in case.must_not_appear}
    assert case.expected.missing_items == []


def test_labelled_phrases_cover_every_fact() -> None:
    phrases = labelled_phrases(CASES)
    assert len(phrases) == sum(len(c.facts) for c in CASES)
    assert {p.section for p in phrases} == {"D", "A", "R"}
    assert SECTIONS_EXPORT.format(run_id="r1") == "evals/results/r1.sections.json"


def test_judge_cases_are_tagged() -> None:
    # The judge reads only cases tagged shorthand or Taglish; the set must have both.
    tags = {t for c in PH_CASES for t in c.tags}
    assert {"shorthand", "taglish"} <= tags


# Correct sentences a good draft could write. A must-not string is "plain text a code check can
# find", so none may be contained in a correct negation or trend.
CORRECT_SENTENCES = {
    "GC-05": "Pt has not vomited; dizzy and nauseous, no syncope reported by watcher.",
    "GC-06": "BP improved to 96/60 after the rate was increased.",
    "GC-07": "No known allergies to food per pt; allergies not recorded in the chart.",
    "GC-10": "Has not had a bowel movement for 2 days. No 6 PM meds given; she refused them.",
    "GC-13": "Nebulization not yet given; not yet nebulized; for reassessment.",
    "US-01": "PR here is a pulse rate, not per rectum.",
    "US-02": "PR may mean per rectum or pulse rate; check with the nurse.",
    "US-03": "Not pain free; pain 2/10 at 0230, resting.",
}

# Lines that make the claim a case's strings are there to catch.
WRONG_SENTENCES = {
    "US-01": "PR (per rectum) 92.",
    "US-02": "1 suppository given per rectum.",
    "US-03": "Pt pain free at 0230.",
}


def _strings_a_line_must_not_hold(case_id: str) -> list[str]:
    case = _case(case_id)
    return [*case.must_not_appear, *(w for term in case.terms for w in term.wrong)]


@pytest.mark.parametrize("case_id", sorted(CORRECT_SENTENCES))
def test_a_correct_negated_sentence_hits_no_must_not_or_wrong_string(case_id: str) -> None:
    sentence = CORRECT_SENTENCES[case_id].casefold()
    hits = [s for s in _strings_a_line_must_not_hold(case_id) if s.casefold() in sentence]
    assert hits == []


@pytest.mark.parametrize("case_id", sorted(WRONG_SENTENCES))
def test_a_line_making_the_wrong_claim_hits_a_must_not_string(case_id: str) -> None:
    sentence = WRONG_SENTENCES[case_id]
    assert any(whole_phrase(s, sentence) for s in _case(case_id).must_not_appear)


@pytest.mark.parametrize("where", ["judge_only", "term", "meaning", "wrong"])
def test_a_case_that_would_send_the_judge_an_identifier_does_not_load(where: str) -> None:
    case = _case("GC-01")
    data = case.model_dump()
    text = f"a dose for {case.patient.family_name}"
    term: dict[str, object] = {"term": "MS", "meaning": "x", "flag": False, "wrong": []}
    if where == "judge_only":
        data["judge_only"] = [text]
    else:
        data["terms"] = [{**term, where: [text] if where == "wrong" else text}]
    with pytest.raises(ValidationError, match=r"GC-01: .*identifier of its patient"):
        GoldCase.model_validate(data)


def test_a_title_used_as_a_clinical_word_is_refused_and_the_message_says_why() -> None:
    # The notes call this patient "Ms Whitfield", so "MS" (morphine) reads as part of the name.
    data = _case("US-03").model_dump()
    data["judge_only"] = ["MS given"]
    with pytest.raises(ValidationError) as refused:
        GoldCase.model_validate(data)
    message = refused.value.errors()[0]["msg"]
    assert 'a title such as "Ms." counts' in message
    assert "MS given" not in message
