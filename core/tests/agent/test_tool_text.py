"""The words each chart tool answers with: plain lines made by code, never by a model."""

from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

import pytest
from nursing_core.agent import tool_text
from nursing_core.agent.tool_text import Block, Display
from nursing_core.demo import DEMO_FACILITIES, DemoCase, load_demo_cases
from nursing_core.domain.handoff import Handoff, HandoffDraft, HandoffMode
from nursing_core.domain.jobs import JobStatus
from nursing_core.domain.patient import PatientContext, PatientRecord, PatientSummary, Vitals
from nursing_core.domain.units import Quantity, Ucum
from nursing_core.glossary.lookup import TermLookup

CASE = load_demo_cases()[0]
PH = next(f for f in DEMO_FACILITIES if f.key == "ph-demo")
US = next(f for f in DEMO_FACILITIES if f.key == "us-demo")
INSTANT = datetime(2026, 11, 12, 21, 10, tzinfo=UTC)  # 05:10 on 13 Nov in Manila
EMPTY = PatientContext(
    allergies=None,
    code_status="Full code",
    lines_tubes=[],
    medicines_due=[],
    pending_tests=[],
    latest_vitals=None,
    fall_risk=None,
)


def keep(text: str) -> str:
    return text


def record(case: DemoCase = CASE, age: int | None = None) -> PatientRecord:
    return PatientRecord(
        summary=PatientSummary(
            id=case.patient_id,
            display_name=case.display_name,
            age=case.age if age is None else age,
            sex=case.sex,
            ward=case.ward,
            bed_label=case.bed_label,
            facility_key=case.facility_key,
        ),
        encounter_id=case.rough_note.encounter_id,
        identity=case.patient,
        context=case.context,
        facility=PH,
    )


def test_a_time_is_shown_in_the_facilitys_zone_with_a_month_name() -> None:
    assert tool_text.when(Display.of(PH), INSTANT) == "13 Nov 2026 05:10"


def test_a_twelve_hour_clock_has_no_leading_zero_and_am_pm() -> None:
    us = Display.of(US.model_copy(update={"clock": "12h"}))  # Los Angeles, UTC-8 in November
    assert tool_text.when(us, datetime(2026, 11, 12, 13, 5, tzinfo=UTC)) == "12 Nov 2026 5:05 AM"
    assert tool_text.when(us, datetime(2026, 11, 13, 0, 0, tzinfo=UTC)) == "12 Nov 2026 4:00 PM"
    assert tool_text.when(us, datetime(2026, 11, 12, 8, 0, tzinfo=UTC)) == "12 Nov 2026 12:00 AM"
    assert tool_text.when(us, datetime(2026, 11, 12, 20, 0, tzinfo=UTC)) == "12 Nov 2026 12:00 PM"


@pytest.mark.parametrize(
    ("unit", "shown"),
    [
        (Ucum.CEL, "°C"),
        (Ucum.DEG_F, "°F"),
        (Ucum.MM_HG, "mmHg"),
        (Ucum.LB, "lb"),
        (Ucum.KG, "kg"),
        (Ucum.PER_MIN, "/min"),
        (Ucum.PERCENT, "%"),
        (Ucum.ML, "mL"),
    ],
)
def test_units_are_shown_readably(unit: Ucum, shown: str) -> None:
    assert tool_text.unit(unit) == shown


def test_an_age_of_ninety_or_more_is_not_written_as_a_number() -> None:
    assert "Age: 90 or older" in tool_text.patient_summary(record(age=93), keep)[0].body
    assert "Age: 90 or older" in tool_text.patient_summary(record(age=90), keep)[0].body
    assert "Age: 89" in tool_text.patient_summary(record(age=89), keep)[0].body


def test_a_summary_without_lines_or_a_fall_risk_says_so() -> None:
    bare = record().model_copy(update={"context": EMPTY})
    assert tool_text.patient_summary(bare, keep)[0].body.splitlines()[4:] == [
        "Code status: Full code",
        "Lines and tubes: none charted",
        "Fall risk: none charted",
    ]


def test_an_empty_answer_is_still_one_block_with_a_plain_sentence() -> None:
    shown = Display.of(PH)
    assert tool_text.shift_notes([], shown, keep) == [
        Block("shift_notes", "chart", "Rough notes this shift", "No rough notes on this shift yet.")
    ]
    assert tool_text.vitals_trend(EMPTY, shown)[0].body == "No vital signs are charted."
    assert tool_text.meds_due(EMPTY, shown, keep)[0].body == "Nothing is listed as due."
    assert tool_text.pending_tests(EMPTY, shown, keep)[0].body == "No tests are listed as pending."
    assert tool_text.allergies(EMPTY, keep)[0].body == "No allergy record."
    none_known = EMPTY.model_copy(update={"allergies": []})
    assert tool_text.allergies(none_known, keep)[0].body == "None known."
    assert tool_text.handoff_draft(None, shown, keep) == [
        Block(
            "latest_handoff_draft",
            "chart",
            "Latest handoff draft",
            "No handoff draft yet. This tool never starts one.",
        )
    ]


def test_a_reading_with_one_blood_pressure_figure_and_one_with_no_measures() -> None:
    latest = Vitals(
        taken_at=INSTANT,
        temperature=None,
        pulse=None,
        resp_rate=Quantity(value=Decimal(18), unit=Ucum.PER_MIN),
        bp_systolic=Quantity(value=Decimal(90), unit=Ucum.MM_HG),
        bp_diastolic=None,
        spo2=Quantity(value=Decimal(97), unit=Ucum.PERCENT),
        weight=Quantity(value=Decimal("60.5"), unit=Ucum.KG),
    )
    bare = Vitals(
        taken_at=datetime(2026, 11, 12, 8, 0, tzinfo=UTC),
        temperature=None,
        pulse=None,
        resp_rate=None,
        bp_systolic=None,
        bp_diastolic=None,
        spo2=None,
        weight=None,
    )
    context = EMPTY.model_copy(update={"latest_vitals": latest, "vitals_history": [bare]})
    body = tool_text.vitals_trend(context, Display.of(PH))[0].body
    assert body.splitlines() == [
        "12 Nov 2026 16:00: no measures are charted",
        "13 Nov 2026 05:10: respiratory rate 18 /min, systolic blood pressure 90 mmHg,"
        " SpO2 97 %, weight 60.5 kg",
    ]


def _handoff(draft: HandoffDraft | None) -> Handoff:
    return Handoff(
        id=uuid4(),
        encounter_id=CASE.rough_note.encounter_id,
        requested_by=uuid4(),
        shift=CASE.rough_note.shift,
        mode=HandoffMode.AGENT,
        status=JobStatus.SUCCEEDED if draft else JobStatus.QUEUED,
        failure=None,
        draft=draft,
        generation=None,
        created_at=INSTANT,
    )


def _line(id_: str, section: str, text: str, status: str) -> dict[str, object]:
    return {
        "id": id_,
        "section": section,
        "text": text,
        "status": status,
        "source_quotes": [],
        "number_mismatches": [],
        "ambiguous_terms": [],
    }


def test_a_handoff_says_it_is_an_unsigned_ai_draft_and_labels_lines_without_a_quote() -> None:
    draft = HandoffDraft.model_validate(
        {
            "lines": [
                _line("S1", "S", "Weak since 2am.", "source_found"),
                _line("S2", "S", "Slept little.", "summary"),
                _line("A1", "A", "BP 90/60.", "number_mismatch"),
                _line("R1", "R", "Fluids.", "no_source"),
            ],
            "empty_sections": ["B"],
            "source_text": "x",
            "sources": [],
        }
    )
    block = tool_text.handoff_draft(_handoff(draft), Display.of(PH), keep)[0]
    assert block.title == "Latest handoff draft"
    assert block.body.splitlines() == [
        "This is an unsigned draft written by an AI. It is not part of the record.",
        "Requested: 13 Nov 2026 05:10",
        "S: Weak since 2am.",
        "S: Slept little. (a summary, not a quote)",
        "B: no lines",
        "A: BP 90/60. (a number differs from its source)",
        "R: Fluids. (no source found)",
    ]


def test_a_matched_term_lists_its_meanings_and_says_when_there_are_several() -> None:
    one = TermLookup(term="hilo", meanings=("dizzy",), ambiguous=False, close=())
    assert tool_text.term(one, keep, "lookup_term")[0].body == "Entry: hilo\nMeaning: dizzy"
    many = TermLookup(term="RA", meanings=("room air", "right arm"), ambiguous=True, close=())
    block = tool_text.term(many, keep, "lookup_term-2")[0]
    assert block.id == "lookup_term-2"
    assert block.body.splitlines() == [
        "Entry: RA",
        "It has 2 meanings here, and the word alone doesn't say which one the note means.",
        "Meaning 1: room air",
        "Meaning 2: right arm",
    ]


def test_no_match_says_so_and_lists_close_spellings_without_the_search_term() -> None:
    none = TermLookup(term=None, meanings=(), ambiguous=False, close=("hilo", "hila"))
    block = tool_text.term(none, keep, "lookup_term")[0]
    assert block.title == "Word list, no match"
    assert block.body == "No entry matches that word.\nClose spellings: hilo, hila"
    nothing = TermLookup(term=None, meanings=(), ambiguous=False, close=())
    assert tool_text.term(nothing, keep, "lookup_term")[0].body == (
        "No entry matches that word.\nNo close spellings."
    )


def test_blocks_are_framed_and_every_block_has_one_doc() -> None:
    blocks = [
        Block("n1", "note", "Rough note at 13 Nov 2026 05:10", "weak"),
        Block("shift_notes", "chart", "Rough notes", "none"),
    ]
    assert tool_text.render(blocks) == (
        '<source id="n1" title="Rough note at 13 Nov 2026 05:10">\nweak\n</source>\n'
        '<source id="shift_notes" title="Rough notes">\nnone\n</source>'
    )
    assert [(d.id, d.kind, d.title, d.text) for d in tool_text.docs(blocks)] == [
        ("n1", "note", "Rough note at 13 Nov 2026 05:10", "weak"),
        ("shift_notes", "chart", "Rough notes", "none"),
    ]
