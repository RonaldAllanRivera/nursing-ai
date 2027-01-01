"""Deciding each line's status from its quotes, numbers and units."""

import re
import time
from collections.abc import Iterator

import pytest
from hypothesis import given
from hypothesis import strategies as st
from nursing_core.demo import DEMO_FACILITIES, load_demo_cases
from nursing_core.domain.model_output import ModelLine
from nursing_core.domain.notes import (
    DraftLine,
    FdarSection,
    LineReview,
    LineStatus,
    MismatchKind,
    SourceQuote,
    Span,
)
from nursing_core.domain.units import Ucum, UnitDefaults
from nursing_core.pipeline import drug_words as drug_words_module
from nursing_core.pipeline import verify as verify_module
from nursing_core.pipeline.redact import redact, restore
from nursing_core.pipeline.text import prepare
from nursing_core.pipeline.unit_check import CLAUSE_END, WrittenFrequency, written_unit
from nursing_core.pipeline.verify import (
    assess_text,
    check_line,
    default_unit,
    recheck_line,
    restore_line,
)

PH = UnitDefaults(temperature=Ucum.CEL, weight=None, volume=Ucum.ML)
US = UnitDefaults(temperature=Ucum.DEG_F, weight=None, volume=Ucum.ML)
US_LB = UnitDefaults(temperature=Ucum.DEG_F, weight=Ucum.LB, volume=Ucum.ML)


def _check(
    note: str,
    text: str,
    quotes: list[str],
    *,
    own: bool = False,
    units: UnitDefaults = PH,
) -> DraftLine:
    model_line = ModelLine(text=text, source_quotes=quotes, own_wording=own)
    return check_line("l1", FdarSection.DATA, model_line, prepare(note), units)


def test_quote_found_and_numbers_match_is_source_found() -> None:
    line = _check("pt dizzy since 2 AM, BP 90/60", "BP 90/60.", ["BP 90/60"])
    assert line.status is LineStatus.SOURCE_FOUND
    assert line.number_mismatches == []
    assert line.review is LineReview.PENDING
    assert line.id == "l1"
    assert line.section is FdarSection.DATA
    assert line.text == line.ai_text == "BP 90/60."
    assert line.source_quotes[0].text == "BP 90/60"
    assert line.source_quotes[0].span == Span(start=21, end=29)


@pytest.mark.parametrize(
    ("text", "own", "span", "status"),
    [
        ("BP 90/60.", False, Span(start=21, end=29), LineStatus.SOURCE_FOUND),
        ("Low reading.", True, Span(start=21, end=29), LineStatus.SUMMARY),
        ("BP 90/80.", False, Span(start=21, end=29), LineStatus.NUMBER_MISMATCH),
        ("BP 90/60.", False, None, LineStatus.NO_SOURCE),
    ],
)
def test_any_line_can_be_assessed_against_any_source_text(
    text: str, own: bool, span: Span | None, status: LineStatus
) -> None:
    # What a handoff line uses: the same rules, with quotes whose spans the caller has found.
    source = prepare("pt dizzy since 2 AM, BP 90/60")
    quotes = [SourceQuote(text="BP 90/60", span=span)]
    found, mismatches = assess_text(text, quotes, own, source, PH)
    assert found is status
    assert bool(mismatches) is (status is LineStatus.NUMBER_MISMATCH)


def test_own_wording_with_found_quotes_is_summary() -> None:
    line = _check("pt dizzy since 2 AM", "Dizziness.", ["pt dizzy"], own=True)
    assert line.status is LineStatus.SUMMARY


def test_wrong_number_is_number_mismatch() -> None:
    line = _check("RR 18 calm", "RR 20.", ["RR 18"])
    assert line.status is LineStatus.NUMBER_MISMATCH
    [mismatch] = line.number_mismatches
    assert mismatch.kind is MismatchKind.VALUE
    assert mismatch.draft_text == "20"
    assert mismatch.draft_span == Span(start=3, end=5)
    assert (mismatch.note_text, mismatch.note_span) == ("18", Span(start=3, end=5))


def test_quote_not_in_note_is_no_source() -> None:
    line = _check("pt dizzy", "Vomiting.", ["pt vomited"])
    assert line.status is LineStatus.NO_SOURCE
    assert line.source_quotes[0].span is None


def test_line_without_quotes_is_no_source() -> None:
    line = _check("pt dizzy", "Physician notified.", [])
    assert line.status is LineStatus.NO_SOURCE


def test_own_wording_without_quotes_is_summary() -> None:
    line = _check("pt dizzy", "Dizziness.", [], own=True)
    assert line.status is LineStatus.SUMMARY


def test_no_source_beats_number_mismatch() -> None:
    line = _check("RR 18 calm", "RR 20, vomited 3 times.", ["RR 18", "vomited 3 times"])
    assert line.status is LineStatus.NO_SOURCE
    assert line.number_mismatches == []


def test_summary_with_a_wrong_number_is_number_mismatch() -> None:
    line = _check("RR 18 calm", "Breathing at 20.", ["RR 18"], own=True)
    assert line.status is LineStatus.NUMBER_MISMATCH


def test_mismatch_pairs_by_label() -> None:
    note = "BP 90/60 HR 112"
    line = _check(note, "BP 90/60 mmHg, HR 121 bpm.", ["BP 90/60 HR 112"])
    [mismatch] = line.number_mismatches
    assert mismatch.kind is MismatchKind.VALUE
    assert (mismatch.draft_text, mismatch.draft_span) == ("121", Span(start=18, end=21))
    assert (mismatch.note_text, mismatch.note_span) == ("112", Span(start=12, end=15))


def test_mismatch_pairs_by_label_with_a_colon_and_digits_in_the_label() -> None:
    line = _check("hr: 80 spo2=96", "SpO2 : 91.", ["hr: 80 spo2=96"])
    [mismatch] = line.number_mismatches
    assert (mismatch.note_text, mismatch.note_span) == ("96", Span(start=12, end=14))


def test_mismatch_without_a_matching_label_has_no_note_side() -> None:
    line = _check("HR 112 and 3 stools", "Temp 38.", ["HR 112", "3 stools"])
    [mismatch] = line.number_mismatches
    assert (mismatch.note_text, mismatch.note_span) == (None, None)
    line = _check("112 bpm", "HR 121.", ["112 bpm"])
    assert line.number_mismatches[0].note_text is None
    line = _check("HR 112", "121 bpm.", ["HR 112"])
    assert line.number_mismatches[0].note_text is None


def test_label_must_be_a_whole_word() -> None:
    line = _check("CHR 112", "HR 121.", ["CHR 112"])
    assert line.number_mismatches[0].note_text is None


def test_number_compared_by_value() -> None:
    line = _check("temp 37.90 at 0330", "Temp 37.9 at 330.", ["temp 37.90 at 0330"])
    assert line.status is LineStatus.SOURCE_FOUND


def test_edit_that_fixes_the_number_is_source_found_and_edited() -> None:
    note = prepare("RR 18 calm")
    line = check_line(
        "l1",
        FdarSection.DATA,
        ModelLine(text="RR 20.", source_quotes=["RR 18"], own_wording=False),
        note,
        PH,
    )
    edited = recheck_line(line, "RR 18, calm.", note, PH)
    assert edited.status is LineStatus.SOURCE_FOUND
    assert edited.number_mismatches == []
    assert edited.review is LineReview.EDITED
    assert edited.text == "RR 18, calm."
    assert edited.ai_text == "RR 20."
    assert edited.source_quotes == line.source_quotes


def test_edit_is_the_nurses_own_words_not_ai_wording() -> None:
    note = prepare("pt dizzy")
    line = _check("pt dizzy", "Dizziness.", ["pt dizzy"], own=True)
    assert line.status is LineStatus.SUMMARY
    assert recheck_line(line, "Dizzy.", note, PH).status is LineStatus.SOURCE_FOUND


def test_edit_that_fixes_one_of_two_numbers_keeps_the_other_marked_in_the_new_text() -> None:
    # The edit fixes the first number and changes the line's length, so the second mismatch's
    # old draft span no longer points at its number: the re-check must find it again.
    note = prepare("HR 112 BP 130/80 resting")
    line = check_line(
        "l1",
        FdarSection.DATA,
        ModelLine(text="HR 121, BP 140/80.", source_quotes=["HR 112 BP 130/80"], own_wording=False),
        note,
        PH,
    )
    assert [m.draft_text for m in line.number_mismatches] == ["121", "140/80"]
    new_text = "Heart rate 112 bpm, BP 140/80."
    edited = recheck_line(line, new_text, note, PH)
    assert edited.status is LineStatus.NUMBER_MISMATCH
    [left] = edited.number_mismatches
    assert (left.draft_text, left.note_text) == ("140/80", "130/80")
    assert left.draft_span is not None
    assert new_text[left.draft_span.start : left.draft_span.end] == "140/80"


def test_ph_temperature_without_unit_may_be_celsius() -> None:
    line = _check("BT 37.4 at 3 AM", "Temperature 37.4 °C.", ["BT 37.4"])
    assert line.status is LineStatus.SOURCE_FOUND


def test_ph_temperature_written_as_fahrenheit_is_unit_mismatch() -> None:
    line = _check("BT 37.4 at 3 AM", "Temperature 37.4 °F.", ["BT 37.4"])
    assert line.status is LineStatus.NUMBER_MISMATCH
    [mismatch] = line.number_mismatches
    assert mismatch.kind is MismatchKind.UNIT
    assert (mismatch.draft_text, mismatch.draft_span) == ("37.4 °F", Span(start=12, end=19))
    assert (mismatch.note_text, mismatch.note_span) == ("37.4", Span(start=3, end=7))


def test_cc_and_ml_are_one_unit() -> None:
    line = _check("drank 600cc", "Drank 600 mL.", ["drank 600cc"])
    assert line.status is LineStatus.SOURCE_FOUND


def test_a_different_written_unit_is_unit_mismatch_and_pairs_with_its_unit() -> None:
    line = _check("T 37.4 C, later T 37.4", "T 37.4 F.", ["T 37.4 C, later T 37.4"], units=PH)
    [mismatch] = line.number_mismatches
    assert mismatch.draft_text == "37.4 F"
    assert (mismatch.note_text, mismatch.note_span) == ("37.4 C", Span(start=2, end=8))


def test_us_fahrenheit_kept_passes() -> None:
    line = _check("T 100.2F at noon", "T 100.2 °F.", ["T 100.2F"], units=US)
    assert line.status is LineStatus.SOURCE_FOUND


def test_us_default_fahrenheit_without_a_written_unit_passes() -> None:
    line = _check("T 100.2 at noon", "T 100.2 °F.", ["T 100.2"], units=US)
    assert line.status is LineStatus.SOURCE_FOUND


def test_weight_unit_the_nurse_did_not_write_is_flagged_in_the_us() -> None:
    line = _check("wt 176 this am", "Weight 176 lb.", ["wt 176"], units=US)
    [mismatch] = line.number_mismatches
    assert mismatch.kind is MismatchKind.UNIT
    assert (mismatch.draft_text, mismatch.note_text) == ("176 lb", "176")
    assert (
        _check("wt 176 this am", "Weight 176 lb.", ["wt 176"], units=US_LB).number_mismatches == []
    )
    assert _check("wt 176 lb", "Weight 176 lb.", ["wt 176 lb"], units=US).number_mismatches == []


def test_converted_number_is_value_mismatch() -> None:
    line = _check("T 37.4", "T 99.3 °F.", ["T 37.4"])
    [mismatch] = line.number_mismatches
    assert mismatch.kind is MismatchKind.VALUE
    assert mismatch.draft_text == "99.3"


def test_number_folded_by_normalisation_is_still_a_mismatch() -> None:
    line = _check("pt took ½ tab", "2 tab given", ["2 tab"])
    assert line.source_quotes[0].span is not None
    [mismatch] = line.number_mismatches
    assert mismatch.kind is MismatchKind.VALUE
    assert mismatch.draft_text == "2"
    assert line.status is LineStatus.NUMBER_MISMATCH
    line = _check("wbc 10³ cells", "WBC 103 cells.", ["103 cells"])
    assert line.source_quotes[0].span is not None
    assert line.status is LineStatus.NUMBER_MISMATCH
    assert line.number_mismatches[0].draft_text == "103"


def test_a_number_outside_the_found_quotes_does_not_count() -> None:
    line = _check("RR 18 and HR 90", "HR 90.", ["RR 18"])
    assert line.status is LineStatus.NUMBER_MISMATCH


def test_restore_puts_back_the_ai_text_pending() -> None:
    note = prepare("RR 18 calm")
    line = _check("RR 18 calm", "RR 20.", ["RR 18"])
    edited = recheck_line(line, "RR 18.", note, PH)
    restored = restore_line(edited, note, PH)
    assert restored.text == "RR 20."
    assert restored.review is LineReview.PENDING
    assert restored.status is LineStatus.NUMBER_MISMATCH
    assert restored == line


def test_restore_takes_the_cautious_reading() -> None:
    note = prepare("pt dizzy")
    line = _check("pt dizzy", "Dizziness.", ["pt dizzy"], own=True)
    edited = recheck_line(line, "Dizzy.", note, PH)
    assert edited.status is LineStatus.SOURCE_FOUND
    assert restore_line(edited, note, PH).status is LineStatus.SUMMARY
    assert restore_line(edited, note, PH).text == "Dizziness."
    plain = _check("pt dizzy", "Dizzy.", ["pt dizzy"])
    assert restore_line(plain, note, PH).status is LineStatus.SUMMARY


def test_restore_keeps_the_mismatches_of_the_cautious_reading() -> None:
    note = prepare("RR 18 calm")
    line = _check("RR 18 calm", "RR 20.", ["RR 18"], own=True)
    assert restore_line(line, note, PH).number_mismatches == line.number_mismatches


def test_demo_lines_check_to_their_expected_lines() -> None:
    facilities = {facility.key: facility for facility in DEMO_FACILITIES}
    cases = load_demo_cases()
    assert cases
    for case in cases:
        units = facilities[case.facility_key].units
        mapping = redact(case.rough_note.text, case.patient).mapping
        note = prepare(case.rough_note.text)
        assert len(case.model_output.entries) == len(case.expected_draft.entries)
        for model_entry, expected_entry in zip(
            case.model_output.entries, case.expected_draft.entries, strict=True
        ):
            model_lines = [
                model_entry.focus,
                *model_entry.data,
                *model_entry.action,
                *model_entry.response,
            ]
            expected_lines = list(expected_entry.lines())
            assert len(model_lines) == len(expected_lines)
            for model_line, expected in zip(model_lines, expected_lines, strict=True):
                restored = ModelLine(
                    text=restore(model_line.text, mapping),
                    source_quotes=[restore(q, mapping) for q in model_line.source_quotes],
                    own_wording=model_line.own_wording,
                )
                # The source check gives a line its status; the glossary is added after it.
                unglossed = expected.model_copy(update={"glossary_refs": [], "ambiguous_terms": []})
                assert (
                    check_line(expected.id, expected.section, restored, note, units) == unglossed
                ), (
                    case.key,
                    expected.id,
                )


def _kinds(line: DraftLine) -> list[MismatchKind]:
    return [m.kind for m in line.number_mismatches]


def test_a_dose_fraction_is_not_matched_by_one_of_its_digits() -> None:
    line = _check("gave 1/2 tab PO", "Gave 2 tabs PO.", ["gave 1/2 tab PO"])
    assert line.status is LineStatus.NUMBER_MISMATCH
    assert _kinds(line) == [MismatchKind.VALUE]
    assert line.number_mismatches[0].note_text == "1/2"


def test_a_leading_dot_decimal_is_not_matched_by_a_whole_number() -> None:
    line = _check("lorazepam .5 mg IV", "Lorazepam 5 mg IV given.", ["lorazepam .5 mg IV"])
    assert _kinds(line) == [MismatchKind.VALUE]
    ok = _check("lorazepam .5 mg IV", "Lorazepam 0.50 mg IV given.", ["lorazepam .5 mg IV"])
    assert ok.status is LineStatus.SOURCE_FOUND


def test_digits_inside_a_word_are_not_a_number_to_match() -> None:
    line = _check(
        "insulin D5LR running",
        "5 units insulin given, D5LR running.",
        ["insulin D5LR running"],
    )
    assert _kinds(line) == [MismatchKind.VALUE]
    assert line.number_mismatches[0].draft_text == "5"
    ok = _check("D5LR running", "D5LR running.", ["D5LR running"])
    assert ok.status is LineStatus.SOURCE_FOUND


def test_a_number_glued_to_a_label_still_counts() -> None:
    line = _check("HR120 SpO2 95", "HR 120, SpO2 95.", ["HR120 SpO2 95"])
    assert line.status is LineStatus.SOURCE_FOUND


def test_a_draft_vulgar_fraction_is_a_number_to_check() -> None:
    line = _check("gave 1 tab", "Gave ½ tab.", ["gave 1 tab"])
    assert line.status is LineStatus.NUMBER_MISMATCH
    [mismatch] = line.number_mismatches
    assert mismatch.kind is MismatchKind.VALUE
    assert (mismatch.draft_text, mismatch.draft_span) == ("½", Span(start=5, end=6))
    assert (mismatch.note_text, mismatch.note_span) == ("1", Span(start=5, end=6))


def test_a_vulgar_fraction_matches_its_slash_form_both_ways() -> None:
    assert _check("gave 1/2 tab", "Gave ½ tab.", ["gave 1/2 tab"]).status is LineStatus.SOURCE_FOUND
    assert _check("gave ½ tab", "Gave 1/2 tab.", ["gave ½ tab"]).status is LineStatus.SOURCE_FOUND


def test_a_group_is_not_matched_by_a_standalone_number() -> None:
    line = _check("BP 90/60", "BP 90 systolic.", ["BP 90/60"])
    assert _kinds(line) == [MismatchKind.VALUE]
    assert (line.number_mismatches[0].note_text) == "90/60"
    line = _check("BP 90 then 60", "BP 90/60.", ["BP 90 then 60"])
    assert _kinds(line) == [MismatchKind.VALUE]


def test_the_unit_is_read_past_the_end_of_the_quote() -> None:
    line = _check("T 37.4 F at 3am", "T 37.4 °C.", ["T 37.4"])
    [mismatch] = line.number_mismatches
    assert mismatch.kind is MismatchKind.UNIT
    assert (mismatch.draft_text, mismatch.draft_span) == ("37.4 °C", Span(start=2, end=9))
    assert (mismatch.note_text, mismatch.note_span) == ("37.4 F", Span(start=2, end=8))


def test_a_weight_unit_written_after_the_quote_is_flagged() -> None:
    units = US_LB
    line = _check("wt 80 kg today", "Weight 80 lb.", ["wt 80"], units=units)
    assert _kinds(line) == [MismatchKind.UNIT]
    assert line.number_mismatches[0].note_text == "80 kg"


def test_unit_spellings_outside_the_exact_table_are_checked() -> None:
    for drafted in ("T 37.4 \u2109", "T 37.4\u00b0 F", "T 37.4\u00a0\u00b0F", "T 37.4\u00baF"):
        line = _check("BT 37.4", drafted, ["BT 37.4"])
        assert _kinds(line) == [MismatchKind.UNIT], drafted
        assert line.number_mismatches[0].draft_text == drafted[2:]
    assert _check("BT 37.4", "T 37.4 \u2103", ["BT 37.4"]).status is LineStatus.SOURCE_FOUND


def test_a_unit_spelled_oddly_in_the_note_counts_as_written() -> None:
    line = _check("BT 37.4 \u2109", "T 37.4 °C.", ["BT 37.4"])
    assert _kinds(line) == [MismatchKind.UNIT]
    assert line.number_mismatches[0].note_text == "37.4 \u2109"


def test_a_label_glued_to_a_digit_is_not_a_label() -> None:
    line = _check("5HR 112", "HR 121.", ["5HR 112"])
    assert line.number_mismatches[0].note_text is None
    line = _check("HR_ 112", "HR 121.", ["HR_ 112"])
    assert line.number_mismatches[0].note_text is None


def test_any_occurrence_with_the_right_unit_passes() -> None:
    note = "T 37.4 F then T 37.4 C"
    assert _check(note, "T 37.4 °C.", [note]).status is LineStatus.SOURCE_FOUND


def test_a_unit_outside_every_measure_has_no_default() -> None:
    assert default_unit(Ucum.PERCENT, PH) is None


def test_a_value_glued_to_its_label_and_unit_is_still_checked() -> None:
    cases = [
        ("BT 37.4C", "BT37.9C.", PH, MismatchKind.VALUE),
        ("BT 37.4", "BT37.4F.", PH, MismatchKind.UNIT),
        ("HR 112 bpm", "HR121bpm.", PH, MismatchKind.VALUE),
        ("BP 90/60 mmHg", "BP120/80mmHg.", PH, MismatchKind.VALUE),
        ("wt 80 kg", "Wt80lb.", US_LB, MismatchKind.UNIT),
    ]
    for note, drafted, units, kind in cases:
        line = _check(note, drafted, [note], units=units)
        assert _kinds(line) == [kind], drafted
        assert line.status is LineStatus.NUMBER_MISMATCH, drafted


def test_an_edit_with_glued_values_is_checked() -> None:
    note = prepare("BT 37.4C, HR 112 bpm")
    line = _check("BT 37.4C, HR 112 bpm", "BT 37.4C, HR 112 bpm.", ["BT 37.4C, HR 112 bpm"])
    edited = recheck_line(line, "BT37.9C, HR121bpm.", note, PH)
    assert _kinds(edited) == [MismatchKind.VALUE, MismatchKind.VALUE]
    assert [m.note_text for m in edited.number_mismatches] == ["37.4", "112"]


def test_glued_note_and_spaced_line_pass_and_the_other_way_round() -> None:
    cases = [
        ("BT37.8C", "BT 37.8 °C"),
        ("T37.8C", "T 37.8C"),
        ("HR120bpm", "HR 120 bpm"),
        ("wt80kg", "Wt 80 kg"),
        ("BP90/60mmHg", "BP 90/60 mmHg"),
        ("BT 37.8 C", "BT37.8C"),
        ("HR 120 bpm", "HR120bpm"),
    ]
    for note, drafted in cases:
        line = _check(note, drafted, [note])
        assert line.status is LineStatus.SOURCE_FOUND, (note, drafted)


def test_a_quote_that_stops_inside_a_group_brings_in_the_whole_group() -> None:
    for quote in ("2 tab PO", "gave 1", "gave 1/"):
        line = _check(
            "gave 1/2 tab PO", "Gave 2 tabs PO." if quote[0] == "2" else "Gave 1 tab PO.", [quote]
        )
        assert line.source_quotes[0].span is not None, quote
        assert line.status is LineStatus.NUMBER_MISMATCH, quote
        assert _kinds(line) == [MismatchKind.VALUE], quote
    line = _check("gave 1/2 tab PO", "Gave 1 tab PO.", ["gave 1"])
    assert (line.number_mismatches[0].note_text, line.number_mismatches[0].note_span) == (
        "1/2",
        Span(start=5, end=8),
    )


def test_a_quote_that_stops_inside_a_group_still_passes_the_whole_group() -> None:
    line = _check("gave 1/2 tab PO", "Gave 1/2 tab PO.", ["2 tab PO"])
    assert line.status is LineStatus.SOURCE_FOUND


def test_a_quote_that_stops_inside_a_word_has_no_number() -> None:
    line = _check("insulin D5LR running", "5 units insulin, D5 running.", ["insulin D5"])
    assert line.status is LineStatus.NUMBER_MISMATCH
    assert _kinds(line)[0] is MismatchKind.VALUE


def test_a_mixed_number_is_not_matched_by_its_whole_part() -> None:
    for note in ("gave 1\u00bd tab", "gave 1 1/2 tab"):
        line = _check(note, "Gave 1 tab.", [note])
        assert _kinds(line) == [MismatchKind.VALUE], note
        assert line.number_mismatches[0].note_text is not None
    assert _check("gave 1\u00bd tab", "Gave 1 1/2 tab.", ["gave 1\u00bd tab"]).status is (
        LineStatus.SOURCE_FOUND
    )
    assert _check("gave 1\u00bd tab", "Gave 1.5 tab.", ["gave 1\u00bd tab"]).status is (
        LineStatus.NUMBER_MISMATCH
    )


def test_a_fraction_slash_group_is_not_matched_by_a_whole_number() -> None:
    line = _check("gave 1\u20442 tab", "Gave 2 tabs.", ["gave 1\u20442 tab"])
    assert _kinds(line) == [MismatchKind.VALUE]


def test_a_superscript_zero_degree_sign_is_a_unit() -> None:
    line = _check("T 37.4", "T 37.4\u2070F.", ["T 37.4"])
    assert _kinds(line) == [MismatchKind.UNIT]


def test_a_spaced_or_worded_mixed_number_is_not_matched_by_its_whole_part() -> None:
    for note in (
        "gave 1 \u00bd tab",
        "gave 1\u00a0\u00bd tab",
        "gave 1 and 1/2 tab",
        "gave 1 and \u00bd tab",
    ):
        line = _check(note, "Gave 1 tab.", [note])
        assert line.status is LineStatus.NUMBER_MISMATCH, note
        assert _kinds(line) == [MismatchKind.VALUE], note
        assert _check(note, "Gave 1\u00bd tab.", [note]).status is LineStatus.SOURCE_FOUND, note


def test_a_degree_lookalike_after_a_glued_value_is_still_checked() -> None:
    for drafted in ("T38\u00baC.", "T38\u02daC.", "T38\u2070C."):
        line = _check("T 39 C", drafted, ["T 39 C"])
        assert _kinds(line) == [MismatchKind.VALUE], drafted


def test_a_number_with_thousands_separators_is_compared_whole() -> None:
    for note, drafted in (
        ("heparin 5,000 units SC", "Heparin 5 units SC given."),
        ("IVF PNSS 1,000 mL", "IVF PNSS 1 mL"),
        ("enoxaparin 4,000 units", "enoxaparin 4 units"),
        ("heparin 5,000 units", "Heparin 5,000,000 units"),
        ("WBC 12,500", "WBC 12"),
    ):
        line = _check(note, drafted, [note])
        assert line.status is LineStatus.NUMBER_MISMATCH, (note, drafted)
        assert _kinds(line) == [MismatchKind.VALUE], (note, drafted)
    [mismatch] = _check("WBC 12,500", "WBC 12", ["WBC 12,500"]).number_mismatches
    assert (mismatch.note_text, mismatch.note_span) == ("12,500", Span(start=4, end=10))
    for drafted in ("Heparin 5000 units", "Heparin 5,000 units"):
        line = _check("heparin 5,000 units", drafted, ["heparin 5,000 units"])
        assert line.status is LineStatus.SOURCE_FOUND, drafted


def test_a_unit_spelling_the_table_does_not_read_still_counts_as_written() -> None:
    for note in ("IVF D5LR 1L", "IVF 1 L"):
        line = _check(note, "IVF 1 mL.", [note])
        assert line.status is LineStatus.NUMBER_MISMATCH, note
        assert _kinds(line) == [MismatchKind.UNIT], note
    line = _check("IVF D5LR 1L", "IVF D5LR 1 mL.", ["IVF D5LR 1L"])
    assert (line.number_mismatches[0].note_text, line.number_mismatches[0].note_span) == (
        "1L",
        Span(start=9, end=11),
    )
    assert _check("drank 600 cc", "Drank 600 mL.", ["drank 600 cc"]).status is (
        LineStatus.SOURCE_FOUND
    )
    assert _check("drank 600", "Drank 600 mL.", ["drank 600"]).status is LineStatus.SOURCE_FOUND


def test_digits_inside_a_word_must_appear_whole_in_a_quote() -> None:
    line = _check("IVF D5W", "IVF D10W.", ["IVF D5W"])
    assert [m.draft_text for m in line.number_mismatches] == ["D10W"]
    line = _check("HR 121 bpm RR 20", "HR121bpmRR20.", ["HR 121 bpm RR 20"])
    assert [m.draft_text for m in line.number_mismatches] == ["HR121bpmRR20"]
    line = _check("d5lr running", "D5LR running.", ["d5lr running"])
    assert line.status is LineStatus.SOURCE_FOUND


def _status(note: str, text: str) -> LineStatus:
    return _check(note, text, [note]).status


def test_an_hours_interval_belongs_to_its_own_drug() -> None:
    line = _check("paracetamol q4h PRN", "Paracetamol q6h PRN.", ["paracetamol q4h PRN"])
    assert line.status is LineStatus.NUMBER_MISMATCH
    [mismatch] = line.number_mismatches
    assert mismatch.kind is MismatchKind.VALUE
    assert (mismatch.draft_text, mismatch.draft_span) == ("q6h", Span(start=12, end=15))
    assert (mismatch.note_text, mismatch.note_span) == (None, None)
    line = _check("morphine 2mg IV", "Morphine 2 mg IV every 2 hours.", ["morphine 2mg IV"])
    assert line.status is LineStatus.NUMBER_MISMATCH
    [mismatch] = line.number_mismatches
    assert mismatch.kind is MismatchKind.VALUE
    assert (mismatch.draft_text, mismatch.draft_span) == ("every 2 hours", Span(start=17, end=30))
    assert (mismatch.note_text, mismatch.note_span) == (None, None)
    for note, drafted in (
        ("q4h", "q4hr."),
        ("paracetamol q4h PRN", "Paracetamol q4h PRN."),
    ):
        assert _status(note, drafted) is LineStatus.SOURCE_FOUND, drafted
    for note, writings in (
        ("paracetamol 500 mg q6h, ibuprofen 400 mg q8h", ("q6h", "q8h")),
        ("paracetamol 500 mg q 6 hrs, ibuprofen 400 mg q 8 hrs", ("q 6 hrs", "q 8 hrs")),
        (
            "paracetamol 500 mg every 6 hours, ibuprofen 400 mg every 8 hours",
            ("every 6 hours", "every 8 hours"),
        ),
    ):
        six, eight = writings
        line = _check(note, f"Paracetamol 500 mg {eight}.", [note])
        assert line.status is LineStatus.NUMBER_MISMATCH, note
        assert [m.draft_text for m in line.number_mismatches] == [eight], note
        assert _status(note, f"Paracetamol 500 mg {six}.") is LineStatus.SOURCE_FOUND, note
        assert _status(note, f"Ibuprofen 400 mg {eight}.") is LineStatus.SOURCE_FOUND, note
        assert _status(note, f"Ibuprofen 400 mg {six}.") is LineStatus.NUMBER_MISMATCH, note
    for note, text in (
        ("paracetamol 500 mg q6h", "Paracetamol 500 mg every 6 hours."),
        ("paracetamol 500 mg q6h", "Paracetamol 500 mg q 6 hrs."),
        ("paracetamol 500 mg q6h", "Paracetamol 500 mg q6hrs."),
        ("paracetamol 500 mg q6h", "Paracetamol 500 mg Q6H."),
        ("paracetamol 500 mg every 6 hours", "Paracetamol 500 mg q6h."),
        ("turned q1h", "Turned hourly."),
        ("turned every hour", "Turned q1h."),
    ):
        assert _status(note, text) is LineStatus.SOURCE_FOUND, (note, text)
    for note, text in (
        ("paracetamol 500 mg q6h", "Paracetamol 500 mg q4h."),
        ("paracetamol 500 mg q6h", "Paracetamol 500 mg every 4 hours."),
        ("paracetamol 500 mg q6h", "Paracetamol 500 mg daily."),
        ("paracetamol 500 mg q6h", "Paracetamol 500 mg q4-6h."),
        ("paracetamol 500 mg daily", "Paracetamol 500 mg q24h."),
        ("MTX 15 mg weekly", "MTX 15 mg q6h."),
        # How often is not how long, or how many: the interval's number is the interval's own.
        ("turned every 2 hours", "Turned for 2 hours."),
        ("paracetamol 500 mg every 6 hours", "Paracetamol 500 mg for 6 hours."),
        ("paracetamol 500 mg q 6 hrs", "BP checked 6 times."),
        ("paracetamol 500 mg q4-6h", "Paracetamol 500 mg for 4 hours."),
        ("O2 6L, paracetamol every 6 hours", "UO 6 L."),
        # A range read backwards is a different range, not a mix-up of the same one.
        ("paracetamol 500 mg q4-6h", "Paracetamol 500 mg q6-8h."),
    ):
        assert _status(note, text) is LineStatus.NUMBER_MISMATCH, (note, text)
    # A range reads the same whichever number is written first.
    for note, text in (
        ("paracetamol 500 mg q4-6h", "Paracetamol 500 mg q6-4h."),
        ("paracetamol 500 mg q6-4h", "Paracetamol 500 mg q4-6h."),
        ("paracetamol 500 mg every 6 to 4 hours", "Paracetamol 500 mg every 4-6 hours."),
    ):
        assert _status(note, text) is LineStatus.SOURCE_FOUND, (note, text)
    ranged = "paracetamol 500 mg q4-6h PRN, ibuprofen 400 mg q8h"
    assert _status(ranged, "Paracetamol 500 mg q8h PRN.") is LineStatus.NUMBER_MISMATCH
    assert _status(ranged, "Paracetamol 500 mg q4-6h PRN.") is LineStatus.SOURCE_FOUND
    assert _status(ranged, "Paracetamol 500 mg every 4-6 hours PRN.") is LineStatus.SOURCE_FOUND


def test_dotted_and_spaced_abbreviations_are_read() -> None:
    for text in ("MTX 15 mg q.d.", "MTX 15 mg q d.", "MTX 15 mg t.i.d.", "MTX 15 mg b.i.d."):
        assert _status("MTX 15 mg weekly", text) is LineStatus.NUMBER_MISMATCH, text
    assert _status("metformin 500 mg b.i.d.", "Metformin 500 mg BID.") is LineStatus.SOURCE_FOUND
    assert _status("metformin 500 mg BID", "Metformin 500 mg b.i.d.") is LineStatus.SOURCE_FOUND
    mixed = "metformin 500 mg b.i.d., MTX 15 mg weekly"
    assert _status(mixed, "MTX 15 mg BID.") is LineStatus.NUMBER_MISMATCH


def test_a_dotted_abbreviation_ends_its_own_clause_and_is_read_whole() -> None:
    # The full stop of "q.d." ends its clause: it takes no dose from the next sentence.
    for note, text in (
        ("Folic acid q.d. MTX 15 mg weekly.", "MTX 15 mg QD."),
        ("metformin 500 mg p.o. b.i.d. MTX 15 mg weekly.", "MTX 15 mg BID."),
        # "q.d.s." (four times a day) is not "q.d"; "q.h.s." is not "h.s.".
        ("paracetamol 1 g q.d.s.", "Paracetamol 1 g QD."),
        ("zolpidem 5 mg q.h.s.", "Zolpidem 5 mg HS."),
        # "q d" before "/" or "-" is no frequency.
        ("MTX 15 mg q d/c", "MTX 15 mg QD."),
    ):
        assert _status(note, text) is LineStatus.NUMBER_MISMATCH, (note, text)
    assert _status("MTX 15 mg weekly", "Hgb q d/c.") is LineStatus.SOURCE_FOUND
    assert _status("zolpidem 5 mg qhs", "Zolpidem 5 mg q.h.s.") is LineStatus.SOURCE_FOUND


def test_a_dotted_route_does_not_end_the_clause() -> None:
    # The stop inside "p.o." is no sentence end: the frequency after it is still the dose's.
    for note, text in (
        ("metformin 500 mg p.o. b.i.d.", "Metformin 500 mg PO BID."),
        ("metformin 500 mg PO BID", "Metformin 500 mg p.o. b.i.d."),
        ("heparin 5000 units s.c. t.i.d.", "Heparin 5000 units SC TID."),
        ("morphine 2 mg i.v. q4h", "Morphine 2 mg IV q4h."),
        ("morphine 2 mg I.M. q4h", "Morphine 2 mg IM q4h."),
        ("nitroglycerin 0.4 mg s.l. PRN", "Nitroglycerin 0.4 mg SL PRN."),
        ("metformin 500 mg P.O. B.I.D.", "Metformin 500 mg BID."),
        ("metformin 500 mg p.o. BID", "Metformin 500 mg BID."),
    ):
        assert _status(note, text) is LineStatus.SOURCE_FOUND, (note, text)
    # A whole word, a lone initial and a dotted frequency still end their clause.
    for note, text in (
        # So does any dotted run that is no route ("d.c.", "a.c.", "p.c.", "a.m.").
        ("MTX 15 mg d.c. Daily folic acid 1 mg.", "MTX 15 mg daily."),
        ("Heparin 5000 units d.c. Daily weights done.", "Heparin 5000 units daily."),
        ("Paracetamol 500 mg given p.c. Daily weights done.", "Paracetamol 500 mg daily."),
        ("Insulin 10 units a.c. Weekly labs.", "Insulin 10 units weekly."),
        # A route's stop before a sentence's first word (capital, then lowercase) ends it.
        ("MTX 15 mg p.o. Daily folic acid 1 mg.", "MTX 15 mg daily."),
        ("MTX 15 mg P.O. Daily folic acid 1 mg.", "MTX 15 mg daily."),
        ("Enoxaparin 40 mg s.c. Daily weights done.", "Enoxaparin 40 mg daily."),
        ("Vitamin K 10 mg i.m. Daily INR ordered.", "Vitamin K 10 mg daily."),
        ("Morphine 2 mg i.v. Hourly obs.", "Morphine 2 mg hourly."),
        ("Gave 400 mg p.o. Paracetamol 500 mg p.o.", "Gave paracetamol 400 mg."),
        # The accepted cost: "p.o. Weekly." is a sentence end, so the dose lends nothing.
        ("MTX 15 mg p.o. Weekly. Folic acid 1 mg p.o. Daily.", "MTX 15 mg weekly."),
        ("metformin 500 mg PO. MTX 15 mg weekly.", "MTX 15 mg BID."),
        ("Vitamin K 1 mg. MTX 15 mg weekly.", "MTX 15 mg BID."),
        ("Folic acid q.d. MTX 15 mg weekly.", "MTX 15 mg QD."),
    ):
        assert _status(note, text) is LineStatus.NUMBER_MISMATCH, (note, text)


def test_a_dotted_medicine_abbreviation_is_the_medicine_the_nurse_wrote() -> None:
    assert _status("PCM 500 mg PO", "P.C.M. 500 mg given.") is LineStatus.SOURCE_FOUND
    assert _status("P.C.M. 500 mg PO", "PCM 500 mg given.") is LineStatus.SOURCE_FOUND


def test_a_route_before_a_clock_time_is_not_a_pulse() -> None:
    # "PR 1400" is rectal at 1400h, not a pulse of 1400.
    for text in (
        "Paracetamol 1 g PR 1400.",
        "Paracetamol 1 g P.R. 1400.",
        "Paracetamol 1 g PR 2:30.",
    ):
        note = "HR 88, paracetamol 1 g rectally at 1400, 2:30"
        assert _status(note, text) is LineStatus.SOURCE_FOUND, text
    note = "HR 88, paracetamol 1 g rectally at 1400"
    assert _status(note, "Paracetamol 1 g PR 1430.") is LineStatus.NUMBER_MISMATCH
    # A pulse is still a pulse, and four digits that make no time are still one.
    assert _status("HR 88", "PR 88.") is LineStatus.SOURCE_FOUND
    assert _status("HR 88", "PR 90.") is LineStatus.NUMBER_MISMATCH
    assert _status("HR 88, rectally at 2500", "PR 2500.") is LineStatus.NUMBER_MISMATCH


def test_number_words_must_appear_whole_in_a_quote() -> None:
    for drafted, word in (("Gave two tabs.", "two"), ("Gave half a tab.", "half")):
        line = _check("gave 1 tab", drafted, ["gave 1 tab"])
        assert line.status is LineStatus.NUMBER_MISMATCH, drafted
        [mismatch] = line.number_mismatches
        assert mismatch.kind is MismatchKind.VALUE
        assert (mismatch.draft_text, mismatch.draft_span) == (
            word,
            Span(start=5, end=5 + len(word)),
        )
        assert (mismatch.note_text, mismatch.note_span) == (None, None)
    line = _check("two tabs given", "Two tabs given.", ["two tabs given"])
    assert line.status is LineStatus.SOURCE_FOUND
    assert _check("seen by staff", "Seen by someone.", ["seen by staff"]).status is (
        LineStatus.SOURCE_FOUND
    )


FREQUENCY_WORDS = (
    "daily",
    "weekly",
    "monthly",
    "hourly",
    "nightly",
    "od",
    "qd",
    "bid",
    "tid",
    "qid",
    "qod",
    "hs",
    "prn",
    "stat",
)


def test_a_frequency_the_note_does_not_give_is_flagged() -> None:
    for note, text, word in [
        ("MTX 15 mg weekly", "MTX 15 mg daily.", "daily"),
        ("enoxaparin 40mg SC OD", "Enoxaparin 40 mg SC BID.", "BID"),
        ("metoprolol 25mg BID", "Metoprolol 25 mg TID.", "TID"),
    ]:
        line = _check(note, text, [note])
        assert line.status is LineStatus.NUMBER_MISMATCH, (note, text)
        [mismatch] = line.number_mismatches
        assert mismatch.kind is MismatchKind.VALUE
        start = text.index(word)
        assert (mismatch.draft_text, mismatch.draft_span) == (
            word,
            Span(start=start, end=start + len(word)),
        )
        assert (mismatch.note_text, mismatch.note_span) == (None, None)


def test_each_frequency_word_must_appear_whole_in_a_quote_in_any_case() -> None:
    for word in FREQUENCY_WORDS:
        text = f"Paracetamol 500 mg {word.upper()}."
        line = _check("paracetamol 500mg", text, ["paracetamol 500mg"])
        assert [m.draft_text for m in line.number_mismatches] == [word.upper()], word
        note = f"paracetamol 500mg {word}"
        assert _check(note, text, [note]).status is LineStatus.SOURCE_FOUND, word
    # Only whole words: these merely start like one.
    for text in (
        "Status unchanged.",
        "Statin noted.",
        "Oddly calm.",
        "Bidet used.",
        "Hourglass shape.",
        "Dailies done.",
    ):
        assert _check("pt resting", text, ["pt resting"]).status is LineStatus.SOURCE_FOUND, text
    # "once" stays out: a recorded line writes "vomited once" for "x1".
    assert _check("vomited x1", "Vomited once.", ["vomited x1"]).status is LineStatus.SOURCE_FOUND


def test_more_unit_spellings_are_checked_against_the_note() -> None:
    for drafted in ("T 37.4 degrees Fahrenheit", "T 37.4 deg F"):
        line = _check("BT 37.4", drafted, ["BT 37.4"])
        assert _kinds(line) == [MismatchKind.UNIT], drafted
        assert line.number_mismatches[0].draft_text == drafted[2:]
    assert _kinds(_check("wt 80", "Weight 80 pounds", ["wt 80"])) == [MismatchKind.UNIT]
    assert _kinds(_check("Wt 81 lbs", "Wt 81 kgs", ["Wt 81 lbs"])) == [MismatchKind.UNIT]
    assert _check("BT 37.4", "T 37.4 degrees Celsius", ["BT 37.4"]).status is (
        LineStatus.SOURCE_FOUND
    )


def test_a_dose_unit_must_agree_with_the_note_and_a_bare_note_number_has_none() -> None:
    line = _check("cefuroxime 1 g", "Cefuroxime 1 mg given.", ["cefuroxime 1 g"])
    assert _kinds(line) == [MismatchKind.UNIT]
    [mismatch] = line.number_mismatches
    assert (mismatch.draft_text, mismatch.draft_span) == ("1 mg", Span(start=11, end=15))
    assert (mismatch.note_text, mismatch.note_span) == ("1 g", Span(start=11, end=14))
    for note, drafted in (
        ("1 g", "1 gm"),
        ("10 units", "10 U"),
        ("10 unit", "10 u"),
        ("10 IU", "10 iu"),
        ("5 mcg", "5 \u00b5g"),
        ("5 ug", "5 mcg"),
        ("2 mEq", "2 meq"),
        ("2 mmol", "2 mmol"),
        ("1 L", "1 l"),
    ):
        assert _check(note, drafted, [note]).status is LineStatus.SOURCE_FOUND, (note, drafted)
    for note, drafted in (
        ("10 units", "10 mL"),
        ("10 IU", "10 units"),
        ("2 mmol", "2 mEq"),
        ("5 mcg", "5 mg"),
        ("IVF 1 mL", "IVF 1 L"),
        ("cefuroxime 1", "1 g"),
    ):
        line = _check(note, drafted, [note])
        assert _kinds(line) == [MismatchKind.UNIT], (note, drafted)


def test_ounces_drafted_as_millilitres_are_flagged() -> None:
    line = _check("PO intake 8 oz", "PO intake 8 mL.", ["PO intake 8 oz"])
    assert _kinds(line) == [MismatchKind.UNIT]
    [mismatch] = line.number_mismatches
    assert (mismatch.draft_text, mismatch.draft_span) == ("8 mL", Span(start=10, end=14))
    assert (mismatch.note_text, mismatch.note_span) == ("8 oz", Span(start=10, end=14))
    for drafted in (
        "PO intake 8 oz.",
        "PO intake 8 ounces.",
        "PO intake 8 fl oz.",
        "PO intake 8 OZ.",
    ):
        assert _check("PO intake 8 oz", drafted, ["PO intake 8 oz"]).status is (
            LineStatus.SOURCE_FOUND
        ), drafted
    assert _kinds(_check("PO intake 8", "8 oz", ["PO intake 8"])) == [MismatchKind.UNIT]
    assert _kinds(_check("8 oz", "240 mL", ["8 oz"])) == [MismatchKind.VALUE]


def test_more_ounce_spellings_drafted_as_millilitres_are_flagged() -> None:
    for written in ("8 fl ounces", "8 ozs", "8 fluid ounces", "8 fl\noz", "8 FLUID OZ"):
        note = f"PO intake {written}"
        [mismatch] = _check(note, "PO intake 8 mL.", [note]).number_mismatches
        assert mismatch.kind is MismatchKind.UNIT, written
        assert (mismatch.note_text, mismatch.note_span) == (
            written,
            Span(start=10, end=10 + len(written)),
        ), written
        assert _check(note, "PO intake 8 oz.", [note]).status is LineStatus.SOURCE_FOUND, written
    [mismatch] = _check("8 fl oz", "8 mL", ["8 fl oz"]).number_mismatches
    assert (mismatch.kind, mismatch.draft_text) == (MismatchKind.UNIT, "8 mL")
    assert mismatch.draft_span == Span(start=0, end=4)
    assert (mismatch.note_text, mismatch.note_span) == ("8 fl oz", Span(start=0, end=7))


def test_a_value_must_match_a_number_that_follows_the_same_label() -> None:
    line = _check("HR 112 RR 20", "HR 20, RR 112.", ["HR 112 RR 20"])
    assert _kinds(line) == [MismatchKind.VALUE, MismatchKind.VALUE]
    assert [(m.draft_text, m.note_text) for m in line.number_mismatches] == [
        ("20", "112"),
        ("112", "20"),
    ]
    assert line.number_mismatches[0].note_span == Span(start=3, end=6)
    ok = _check("HR 112 RR 20", "HR 112, RR 20.", ["HR 112 RR 20"])
    assert ok.status is LineStatus.SOURCE_FOUND
    unlabelled = _check("HR 112 RR 20", "Pulse 112, breathing 20.", ["HR 112 RR 20"])
    assert unlabelled.status is LineStatus.SOURCE_FOUND


def test_a_swapped_value_is_flagged_when_the_line_spells_the_label_another_way() -> None:
    for note, text, pairs in [
        ("T 37.8 HR 88", "Temp 88, heart rate 37.8.", [("88", "37.8"), ("37.8", "88")]),
        (
            "IN 1200 OUT 800",
            "Intake 800 mL, output 1200 mL.",
            [("800", "1200"), ("1200", "800")],
        ),
        (
            "BT 38 PR 110 RR 22",
            "Temperature 22, pulse 38, respiratory rate 110.",
            [("22", "38"), ("38", "110"), ("110", "22")],
        ),
        ("HR 120 RR 20", "Heart rate 20, respiratory rate 120.", [("20", "120"), ("120", "20")]),
        (
            "heart rate 120, resp rate 20",
            "Heart rate 20, resp rate 120.",
            [("20", "120"), ("120", "20")],
        ),
    ]:
        line = _check(note, text, [note])
        assert line.status is LineStatus.NUMBER_MISMATCH, (note, text)
        assert set(_kinds(line)) == {MismatchKind.VALUE}, (note, text)
        assert [(m.draft_text, m.note_text) for m in line.number_mismatches] == pairs, (note, text)


def test_each_spelling_of_a_label_keeps_its_value_and_a_swap_is_flagged() -> None:
    for note, faithful, swapped in [
        ("T 37.8 HR 88", "Temperature 37.8, pulse 88.", "Temperature 88, pulse 37.8."),
        ("BT 38 PR 110", "Temp 38, heart rate 110.", "Temp 110, heart rate 38."),
        ("RR 22 HR 110", "Respiratory rate 22, pulse 110.", "Resp rate 110, pulse 22."),
        ("resp 18 pulse 72", "RR 18, HR 72.", "RR 72, HR 18."),
        ("BP 120/80 HR 88", "Blood pressure 120/80, pulse 88.", "Blood pressure 88, pulse 120/80."),
        ("SpO2 95 HR 88", "SpO2 95, heart rate 88.", "SpO2 88, heart rate 95."),
        ("sats 95 HR 88", "Oxygen saturation 95, HR 88.", "Oxygen saturation 88, HR 95."),
        ("I 1200 O 800", "Intake 1200 mL, output 800 mL.", "Intake 800 mL, output 1200 mL."),
        ("UO 300 IN 500", "Urine output 300 mL, intake 500 mL.", "Urine output 500 mL, in 300."),
        ("wt 60 HR 88", "Weight 60, pulse 88.", "Weight 88, pulse 60."),
        ("CBG 180 HR 88", "Blood sugar 180, heart rate 88.", "Glucose 88, heart rate 180."),
        ("FBS 95 RR 18", "Glucose 95, respiratory rate 18.", "Glucose 18, respiratory rate 95."),
    ]:
        line = _check(note, faithful, [note])
        assert line.status is LineStatus.SOURCE_FOUND, (note, faithful)
        line = _check(note, swapped, [note])
        assert line.status is LineStatus.NUMBER_MISMATCH, (note, swapped)
        assert set(_kinds(line)) == {MismatchKind.VALUE}, (note, swapped)


def test_a_two_word_label_names_its_measure() -> None:
    for note, faithful, swapped in [
        ("T 37.8 HR 88", "Heart rate 88.", "Heart rate 37.8."),
        ("HR 110 RR 22", "Resp rate 22.", "Resp rate 110."),
        ("HR 110 RR 22", "Respiratory rate 22.", "Respiratory rate 110."),
        ("BP 120/80 HR 88", "Blood pressure 120/80.", "Blood pressure 88."),
        ("SpO2 95 HR 88", "SpO2 95.", "SpO2 88."),
        ("SpO2 95 HR 88", "Oxygen saturation 95.", "Oxygen saturation 88."),
        ("UO 300 IN 500", "Urine output 300 mL.", "Urine output 500 mL."),
        ("CBG 180 HR 88", "Blood sugar 180.", "Blood sugar 88."),
        ("heart rate: 88 T 37.8", "HR 88.", "HR 37.8."),
    ]:
        assert _check(note, faithful, [note]).status is LineStatus.SOURCE_FOUND, (note, faithful)
        line = _check(note, swapped, [note])
        assert _kinds(line) == [MismatchKind.VALUE], (note, swapped)


def test_pulse_rate_label_pairs_with_hr() -> None:
    faithful = _check("HR 88 RR 20", "Pulse rate 88.", ["HR 88 RR 20"])
    assert faithful.status is LineStatus.SOURCE_FOUND
    [mismatch] = _check("HR 88 RR 20", "Pulse rate 20.", ["HR 88 RR 20"]).number_mismatches
    assert (mismatch.kind, mismatch.note_text) == (MismatchKind.VALUE, "88")
    note = "pulse rate 88, RR 20"
    assert _check(note, "HR 88.", [note]).status is LineStatus.SOURCE_FOUND
    [mismatch] = _check(note, "HR 20.", [note]).number_mismatches
    assert (mismatch.kind, mismatch.note_text) == (MismatchKind.VALUE, "88")
    assert mismatch.note_span == Span(start=11, end=13)


def test_each_respiratory_rate_spelling_pairs_with_rr() -> None:
    spellings = ("Respirations", "Respiration", "Resps", "Respiration rate")
    note = "HR 88 RR 20"
    for spelled in spellings:
        faithful = f"{spelled} 20."
        assert _check(note, faithful, [note]).status is LineStatus.SOURCE_FOUND, faithful
        [mismatch] = _check(note, f"{spelled} 88.", [note]).number_mismatches
        assert (mismatch.kind, mismatch.note_text) == (MismatchKind.VALUE, "20"), spelled
        assert mismatch.note_span == Span(start=9, end=11), spelled
    for spelled in spellings:
        note = f"{spelled.lower()} 20, HR 88"
        assert _check(note, "RR 20.", [note]).status is LineStatus.SOURCE_FOUND, note
        [mismatch] = _check(note, "RR 88.", [note]).number_mismatches
        assert (mismatch.kind, mismatch.note_text) == (MismatchKind.VALUE, "20"), note
        start = len(spelled) + 1
        assert mismatch.note_span == Span(start=start, end=start + 2), note


def test_a_label_the_note_spells_the_same_way_still_decides_as_before() -> None:
    # A value the note gives under another spelling of the label doesn't excuse one the note
    # gives under the same spelling: "HR 92" stays a mismatch for "HR 88 ... PR 92".
    line = _check("HR 88 at 0800, PR 92 at 1000", "HR 92 at 0800.", ["HR 88 at 0800, PR 92"])
    assert line.status is LineStatus.NUMBER_MISMATCH
    [mismatch] = line.number_mismatches
    assert (mismatch.draft_text, mismatch.note_text) == ("92", "88")
    # The value the label names is paired even when the note spells the label another way.
    [mismatch] = _check("T 37.4 HR 88", "Temp 39.", ["T 37.4 HR 88"]).number_mismatches
    assert (mismatch.note_text, mismatch.note_span) == ("37.4", Span(start=2, end=6))


def test_a_value_the_note_gives_only_under_other_measures_is_a_swap() -> None:
    for note, text, drafted in (
        ("HR 88 RR 20", "Temp 88.", "88"),
        ("T 37.8->38.2", "HR 38.2.", "38.2"),
        ("RR 20", "HR 20.", "20"),
        ("Intake at 1200 mL, output 800 mL", "Intake 800 mL.", "800"),
        ("Intake at 8 oz, output 6 oz", "Intake 6 oz.", "6"),
    ):
        [mismatch] = _check(note, text, [note]).number_mismatches
        assert (mismatch.kind, mismatch.draft_text) == (MismatchKind.VALUE, drafted), note
        assert (mismatch.note_text, mismatch.note_span) == (None, None), note
    # The same measure under another spelling, a number with no label and a label outside the
    # table are no swap.
    for note, text in (
        ("HR 88 RR 20", "Pulse 88."),
        ("HR 88, 20 mins later", "RR 20."),
        ("pulse ox 95%", "Sat 95%."),
    ):
        assert _check(note, text, [note]).status is LineStatus.SOURCE_FOUND, note


def test_a_value_the_line_may_mean_unlabelled_in_the_note_offers_no_note_number() -> None:
    # A note number of the line's value with no label of the measures table may be the reading
    # the line means ("110 walking"), so the finding offers no note number: a one-click fix can't
    # write the older reading.
    for note, text, drafted in (
        ("HR 88 at rest, 110 walking", "HR 110.", "110"),
        ("T 39.1 at rest, 37.8 walking", "T 37.8.", "37.8"),
        ("Pain 8/10 at rest, 3/10 walking", "Pain 3/10.", "3/10"),
        ("SpO2 88% at rest, 95% walking", "SpO2 95%.", "95"),
        ("HR is 88 at rest, 110 on ambulation", "HR 110 on ambulation.", "110"),
        ("amox 2 times a day, 500 mg", "Amox 500 mg 2 times a week.", "500"),
        ("BP 140/90 at rest, 120/80 walking", "BP 120/80.", "120/80"),
    ):
        line = _check(note, text, [note])
        [mismatch] = [m for m in line.number_mismatches if m.draft_text == drafted]
        assert mismatch.kind is MismatchKind.VALUE, note
        assert (mismatch.note_text, mismatch.note_span) == (None, None), note
    # A value the note gives only under labels of the table still offers the right number.
    for note, text, offered, span in (
        ("HR 88 RR 20", "HR 20.", "88", Span(start=3, end=5)),
        ("T 37.4 HR 88", "Temp 88.", "37.4", Span(start=2, end=6)),
        ("RR 18 calm", "RR 20.", "18", Span(start=3, end=5)),
    ):
        [mismatch] = _check(note, text, [note]).number_mismatches
        assert mismatch.kind is MismatchKind.VALUE, note
        assert (mismatch.note_text, mismatch.note_span) == (offered, span), note


def test_more_spacings_and_an_ampersand_make_a_mixed_number_in_the_note() -> None:
    for note in (
        "GAVE 1 AND 1/2 TAB",
        "gave 1 & 1/2 tab",
        "gave 1  \u00bd tab",
        "gave 1\t\u00bd tab",
        "gave 1 and\u00a01/2 tab",
    ):
        line = _check(note, "Gave 1 tab.", [note])
        assert line.status is LineStatus.NUMBER_MISMATCH, note
        assert _kinds(line) == [MismatchKind.VALUE], note


@st.composite
def _notes_and_lines(draw: st.DrawFn) -> tuple[str, str, list[str], bool]:
    note = draw(st.text())
    start = draw(st.integers(min_value=0, max_value=len(note)))
    end = draw(st.integers(min_value=start, max_value=len(note)))
    piece = st.one_of(st.just(note[start:end]), st.text())
    return note, draw(piece), draw(st.lists(piece, max_size=3)), draw(st.booleans())


@given(_notes_and_lines())
def test_checking_a_line_never_raises_on_arbitrary_text(
    case: tuple[str, str, list[str], bool],
) -> None:
    note, text, quotes, own = case
    for units in (PH, US_LB):
        line = _check(note, text, quotes, own=own, units=units)
        assert line.text == text
        assert recheck_line(line, text, prepare(note), units).text == text


def _rate_status(note: str, text: str) -> DraftLine:
    return _check(note, text, [note])


def test_a_different_rate_unit_is_a_unit_mismatch_over_the_whole_rate() -> None:
    line = _rate_status("heparin 1000 units/hr", "Heparin 1000 mL/hr.")
    assert line.status is LineStatus.NUMBER_MISMATCH
    [mismatch] = line.number_mismatches
    assert mismatch.kind is MismatchKind.UNIT
    assert (mismatch.draft_text, mismatch.note_text) == ("1000 mL/hr", "1000 units/hr")
    assert mismatch.draft_span == Span(start=8, end=18)
    assert mismatch.note_span == Span(start=8, end=21)


def test_rate_units_that_differ_are_flagged() -> None:
    for note, text, on in [
        ("dopamine 5 mcg/kg/min", "Dopamine 5 mg/kg/min.", "5 mg/kg/min"),
        ("dopamine 5 mcg/kg/min", "Dopamine 5 mcg/min.", "5 mcg/min"),
        ("heparin 1000 units/hr", "Heparin bolus 1000 units.", "1000 units"),
        ("heparin 1000 u/h", "Heparin 1000 mL/h.", "1000 mL/h"),
        ("30gtts/min", "30 gtts/hr.", "30 gtts/hr"),
    ]:
        line = _rate_status(note, text)
        assert line.status is LineStatus.NUMBER_MISMATCH, (note, text)
        [mismatch] = line.number_mismatches
        assert mismatch.kind is MismatchKind.UNIT
        assert mismatch.draft_text == on


def test_a_volume_over_hours_is_checked_against_its_written_unit() -> None:
    line = _rate_status("D5LR 1L/8hrs", "D5LR 1 mL over 8 hrs.")
    assert line.status is LineStatus.NUMBER_MISMATCH
    [mismatch] = line.number_mismatches
    assert (mismatch.kind, mismatch.draft_text) == (MismatchKind.UNIT, "1 mL")
    assert _rate_status("D5LR 1L/8hrs", "D5LR 1 L over 8 hrs.").status is LineStatus.SOURCE_FOUND


def test_the_same_rate_in_another_spelling_agrees() -> None:
    for text in ["Heparin 1000 units/h.", "Heparin 1000 units/hr.", "Heparin 1000 U/hours."]:
        assert _rate_status("heparin 1000 units/hr", text).status is LineStatus.SOURCE_FOUND


def _flagged_unit(note: str, text: str) -> None:
    line = _rate_status(note, text)
    assert line.status is LineStatus.NUMBER_MISMATCH, (note, text)
    assert {m.kind for m in line.number_mismatches} == {MismatchKind.UNIT}, (note, text)


def test_spaced_and_worded_rates_are_compared_too() -> None:
    for note, text in [
        ("dopamine 5 mcg / kg / min", "Dopamine 5 mcg / kg / hr."),
        ("dopamine 5 mcg/ kg/ min", "Dopamine 5 mcg/ min."),
        ("heparin 1000 units / hr", "Heparin bolus 1000 units."),
        ("heparin 1000 units /hr", "Heparin bolus 1000 units."),
        ("heparin 1000 units per hr", "Heparin 1000 units per min."),
        ("heparin 1000 units per hour", "Heparin bolus 1000 units."),
    ]:
        _flagged_unit(note, text)


def test_a_worded_rate_equals_the_same_rate_with_slashes() -> None:
    for note, text in [
        ("heparin 1000 units per hour", "Heparin 1000 units/hr."),
        ("dopamine 5 mcg per kg per min", "Dopamine 5 mcg/kg/min."),
        ("dopamine 5 mcg/kg per MIN", "Dopamine 5 mcg / kg / min."),
        ("D5LR 1 L / 8 hrs", "D5LR 1 L over 8 hrs."),
        ("oxycodone 5 mg per NGT", "Oxycodone 5 mg via NGT."),
    ]:
        assert _rate_status(note, text).status is LineStatus.SOURCE_FOUND, (note, text)


def test_only_dose_and_volume_units_take_a_rate() -> None:
    for note, text in [
        ("T 37.8C/HR 110/RR 22", "Temperature 37.8 °C."),
        ("BP 120/80 mmHg/HR 80", "BP 120/80 mmHg."),
    ]:
        assert _rate_status(note, text).status is LineStatus.SOURCE_FOUND, (note, text)


def test_drops_are_compared_and_gtt_equals_gtts() -> None:
    _flagged_unit("IVF 30 mL/hr", "IVF 30 gtts/hr.")
    _flagged_unit("30gtts/min", "30 gtt/hr.")
    assert _rate_status("30gtts/min", "30 gtt/min.").status is LineStatus.SOURCE_FOUND


def test_a_rate_or_a_dose_unit_on_the_line_needs_it_in_the_note() -> None:
    line = _check("heparin 1000 at noon", "Heparin 1000 mL/hr.", ["heparin 1000"])
    assert line.status is LineStatus.NUMBER_MISMATCH
    _flagged_unit("heparin 1000", "Heparin 1000 units/hr.")
    _flagged_unit("heparin 1000", "Heparin 1000 units.")
    assert _rate_status("heparin 1000", "Heparin 1000.").status is LineStatus.SOURCE_FOUND


def test_a_heart_rate_does_not_source_a_medicines_dose_of_the_same_value() -> None:
    # The 100 of "HR 100" is no paracetamol dose: the note gives paracetamol 500, so the line's
    # value is a swap (it was a unit finding before a dose was matched with its medicine).
    note = "T 38, given paracetamol 500mg, HR 100"
    [mismatch] = _check(note, "Given 100 mg paracetamol.", [note]).number_mismatches
    assert (mismatch.kind, mismatch.draft_text) == (MismatchKind.VALUE, "100")
    assert mismatch.note_text == "500"


def test_a_note_number_without_a_dose_unit_does_not_source_one() -> None:
    for note, text, on in [
        ("insulin 5 units, HR 88", "88 units given.", "88 units"),
        ("insulin drip 5/hr", "Insulin drip at 5 units/hr.", "5 units/hr"),
        ("HR 88 bpm", "88 units.", "88 units"),
        ("wt 60 kg", "60 mg.", "60 mg"),
        ("wt 100 kg", "100 L.", "100 L"),
        ("T 37.8C", "37.8 mg.", "37.8 mg"),
        ("BP 120/80 mmHg", "120/80 mL.", "120/80 mL"),
    ]:
        line = _rate_status(note, text)
        assert line.status is LineStatus.NUMBER_MISMATCH, (note, text)
        [mismatch] = line.number_mismatches
        assert (mismatch.kind, mismatch.draft_text) == (MismatchKind.UNIT, on), (note, text)
    # The facility's default volume is the one dose or volume unit a bare note number may take.
    for note, text in [
        ("IVF 100", "IVF 100 mL"),
        ("drank 600", "Drank 600 cc."),
        ("IVF 100/hr", "IVF 100 mL/hr."),
        ("Urine 100", "Urine 100 milliliters."),
    ]:
        assert _rate_status(note, text).status is LineStatus.SOURCE_FOUND, (note, text)


def test_a_bare_rate_after_the_note_number_is_the_rate_the_line_may_write() -> None:
    assert _rate_status("IVF 100/hr", "IVF 100 mL/hr.").status is LineStatus.SOURCE_FOUND
    assert _rate_status("IVF 100 per hour", "IVF 100 mL/hr.").status is LineStatus.SOURCE_FOUND
    _flagged_unit("IVF 100/hr", "IVF 100 mL/min.")


def test_a_same_valued_note_number_without_a_unit_does_not_excuse_a_wrong_unit() -> None:
    for note, text, on in [
        ("SpO2 95% 2L NC", "On 2 mL NC.", "2 mL"),
        ("on O2 2 LPM via NC, SpO2 95%", "On O2 at 2 mL/min via NC.", "2 mL/min"),
        (
            "at 1000 started heparin 1000 units/hr",
            "Heparin bolus 1000 units given at 1000.",
            "1000 units",
        ),
    ]:
        line = _rate_status(note, text)
        assert line.status is LineStatus.NUMBER_MISMATCH, (note, text)
        [mismatch] = line.number_mismatches
        assert (mismatch.kind, mismatch.draft_text) == (MismatchKind.UNIT, on), (note, text)


def test_oxygen_in_litres_per_minute_is_checked_against_the_note() -> None:
    _flagged_unit("oxygen 2 L/m", "Oxygen at 2 mL/min.")
    for note, text in [
        ("SpO2 95% 2L NC", "On 2 L NC."),
        ("SpO2 95% 2L NC", "SpO2 95%, on 2 L NC."),
        ("on O2 2 lpm via NC, SpO2 95%", "On O2 at 2 L/min via NC."),
        ("on O2 2 LPM", "On O2 at 2 lpm."),
        ("O2 2 L/min", "On O2 at 2 lpm."),
        ("O2 2 lpm", "On O2 2 L/min."),
    ]:
        assert _rate_status(note, text).status is LineStatus.SOURCE_FOUND, (note, text)
    _flagged_unit("O2 2 lpm", "On O2 2 mL/min.")


def test_a_weight_value_shared_with_a_dose_flags_in_a_pound_facility() -> None:
    line = _check(
        "wt 80, furosemide 80 mg IV", "Weight 80 lb.", ["wt 80, furosemide 80 mg IV"], units=US_LB
    )
    assert line.status is LineStatus.NUMBER_MISMATCH


def test_per_kilogram_is_a_rate_in_either_spelling() -> None:
    _flagged_unit("dopamine 5 mcg per kilogram per minute", "Dopamine 5 mcg.")
    assert (
        _rate_status("dopamine 5 mcg/kilogram/min", "Dopamine 5 mcg/kg/min.").status
        is LineStatus.SOURCE_FOUND
    )


def test_dose_units_spelled_as_words_are_compared() -> None:
    _flagged_unit("norepinephrine 0.05 micrograms/kg/min", "Norepinephrine 0.05 mg/kg/min.")
    _flagged_unit("1 mg", "1 gram given.")
    for note, text in [
        ("100 mL", "100 milliliters given."),
        ("100 milliliters", "100 mL given."),
        ("100 millilitres", "100 cc given."),
        ("500 milligrams", "500 mg given."),
        ("500 mg", "500 milligrams given."),
        ("2 litres", "2 L given."),
        ("1 gram", "1 g given."),
        ("5 micrograms", "5 mcg given."),
    ]:
        assert _rate_status(note, text).status is LineStatus.SOURCE_FOUND, (note, text)


def test_a_word_after_a_slash_that_is_not_a_denominator_is_not_a_rate() -> None:
    for note, text in [
        ("paracetamol 500mg/tab", "Paracetamol 500 mg given."),
        ("2 mg/dose", "2 mg."),
        ("30 mg / IV", "30 mg IV."),
    ]:
        assert _rate_status(note, text).status is LineStatus.SOURCE_FOUND, (note, text)


def test_a_slash_before_a_heart_rate_makes_the_rate_unsure_so_both_readings_flag() -> None:
    for note in [
        "insulin 5 units / HR 88",
        "insulin 5 units/HR 88",
        "insulin 5 units/hr 88",
        "insulin 5 units / HR 88, RR 18",
        "insulin 5 units / HR 88.",
        "insulin 5 units / HR 88 bpm",
        "insulin 5 units / HR 88 given",
        "insulin 5 units / HR 102",
        "insulin 5 units / HR: 88",
        "insulin 5 units / HR:88",
        "insulin 5 units / HR=88",
        "insulin 5 units / HR - 88",
        "insulin 5 units / HR of 88",
        "insulin 5 units / HR 88bpm",
        "insulin 5 units / HR 88 BPM",
        "insulin 5 units / HR 88BPM",
        "insulin 5 units / HR OF 88",
        "insulin 5 units / HR Of 88",
        "insulin 5 units / HR 88Bpm",
        "INSULIN 5 UNITS / HR OF 88",
        "insulin 5 units / HR \u2013 88",
        "insulin 5 units / HR \u2014 88",
        "insulin 5 units / HR\u201488",
        "insulin 5 units / HR 88/min",
        "insulin 5 units / HR 88/MIN",
        "insulin 5 units/hr 88/min",
        "insulin 5 units / HR 88/minute",
        "insulin 5 units / HR 88/MINUTE",
        "insulin 5 units / HR 88/mins",
        "insulin 5 units / HR 88/Mins",
        "insulin 5 units / HR 88/minutes",
        "insulin 5 units / HR 88/ min",
        # A single letter or "drop" after the number is a word, not a unit.
        "insulin 5 units / HR 88 L radial",
        "insulin 5 units / HR 88 L arm",
        "insulin 5 units / HR 88 l radial",
        "insulin 5 units / HR: 88 L radial",
        "insulin 5 units / HR 88 L.",
        "insulin 5 units / HR 88 L) radial",
        "insulin 5 units / HR 88 drops to 60",
        "insulin 5 units / HR 120 drop to 90",
        "insulin 5 units / HR 88 u/a",
        "insulin 5 units / HR 88 U/A sent",
        "insulin 5 units / HR 88 U waves",
        "insulin 5 units / HR 88 g",
        "insulin 5 units / HR 88 G",
        "insulin 5 units / HR 88 g.",
        # "CC:" is a chief complaint, not cubic centimetres.
        "insulin 5 units / HR 88 CC: chest pain",
        "insulin 5 units / HR 88 CC : chest pain",
        # Words that start like a unit or a vital sign.
        "insulin 5 units / HR 88 CCU",
        "insulin 5 units / HR 88 mgmt per MD",
        "insulin 5 units / HR 88 good volume",
        "insulin 5 units / HR 88 un-labored",
        "insulin 5 units / HR 88 unlabored",
        "insulin 5 units / HR 88 irregular",
        "insulin 5 units / HR 88 lying",
        "insulin 5 units / HR 88 Lt radial",
        "insulin 5 units / HR 88 R radial",
        "insulin 5 units / HR 120 dropped to 90",
        "insulin 5 units / HR 88 BP 120/80",
        "insulin 5 units / HR 88 RR 18",
        "insulin 5 units / HR 88 T 37",
        "insulin 5 units / HR 88 GCS 15",
        "insulin 5 units / HR 88 mmHg",
        "insulin 5 units / HR 88 sinus",
        "insulin 5 units / HR 88 NSR",
        "insulin 5 units / HR 88 SR",
        "insulin 5 units / HR 88 AF",
        "insulin 5 units / HR 88 A-fib",
    ]:
        _flagged_unit(note, "Insulin 5 units/hr.")
        _flagged_unit(note, "Insulin 5 units.")
    line = _rate_status("insulin 5 units / HR 88", "Insulin 5 units.")
    assert [m.note_text for m in line.number_mismatches] == ["5 units / HR"]
    _flagged_unit("heparin 1000 units, HR 88", "Heparin 1000 units/hr 88.")
    _flagged_unit("IVF 100/hr 88", "IVF 100 mL.")
    assert _rate_status("insulin 5 units, HR 88", "Insulin 5 units.").status is (
        LineStatus.SOURCE_FOUND
    )


def test_a_rate_followed_by_a_time_volume_weight_or_other_number_is_still_a_rate() -> None:
    for note, text in [
        ("heparin 1000 units/hr 10am", "Heparin 1000 units."),
        ("heparin 1000 units/hr 10 am", "Heparin 1000 units."),
        ("heparin 1000 units/hr \t10am", "Heparin 1000 units."),
        ("heparin 1000 units/hr 1000", "Heparin 1000 units."),
        ("insulin 5 units/hr 0800", "Insulin 5 units."),
        ("insulin 5 units / hr 0800", "Insulin 5 units."),
        ("insulin 5 units/HR 0800", "Insulin 5 units."),
        ("IVF 100 mL/hr 2L total", "IVF 100 mL."),
        ("IVF 100 mL/hr 2 L total", "IVF 100 mL."),
        ("IVF 100 cc/hr 1L", "IVF 100 mL."),
        ("NS 100 mL/hr 8 hrs", "NS 100 mL."),
        ("IVF 100/hr 0800", "IVF 100 mL."),
        ("dopamine 5 mcg/kg/hr 70kg", "Dopamine 5 mcg/kg."),
        ("heparin 18 units/kg/hr 1300", "Heparin 18 units/kg."),
        ("drip 5 mg/hr 0800", "Drip 5 mg."),
        ("drip 5 mg/kg/hr 0800", "Drip 5 mg/kg."),
        ("insulin 5 units/hour 2", "Insulin 5 units."),
        ("insulin 5 units/hrs 2", "Insulin 5 units."),
        ("insulin 5 units/h 88", "Insulin 5 units."),
        ("insulin 5 units / hour 88", "Insulin 5 units."),
        ("insulin 5 units/hr 1:30", "Insulin 5 units."),
        ("insulin 5 units/hr 10:30", "Insulin 5 units."),
        ("insulin 5 units/hr of 5", "Insulin 5 units."),
        ("heparin 1000 units/hr 25000 units in 250 mL", "Heparin 1000 units."),
        ("insulin 5 units/hr 88mL", "Insulin 5 units."),
        ("insulin 5 units/hr 88.5", "Insulin 5 units."),
        ("insulin 5 units/hr\n88", "Insulin 5 units."),
        ("heparin 1000 units 10am", "Heparin 1000 units/hr 10am."),
    ]:
        _flagged_unit(note, text)
    for note in ["insulin 5 units/hr 0800", "insulin 5 units/hr 10:30"]:
        assert _rate_status(note, "Insulin 5 units/hr.").status is LineStatus.SOURCE_FOUND, note


def test_a_dose_volume_or_weight_after_the_number_means_it_is_not_a_heart_rate() -> None:
    for note, faithful, dropped in [
        ("heparin 1000 units/hr = 10 mL/hr", "Heparin 1000 units/hr.", "Heparin 1000 units."),
        ("heparin 1000 units/hr: 25 mL/hr", "Heparin 1000 units/hr.", "Heparin 1000 units."),
        ("insulin 5 units/hr - 10 units given", "Insulin 5 units/hr.", "Insulin 5 units."),
        ("IVF 100 mL/hr of 50 mL", "IVF 100 mL/hr.", "IVF 100 mL."),
        ("IVF 100 mL/hr - 500 mL bag", "IVF 100 mL/hr.", "IVF 100 mL."),
        ("IVF 100 mL/hr=50 cc", "IVF 100 mL/hr.", "IVF 100 mL."),
        ("dopamine 5 mcg/kg/hr - 70 kg", "Dopamine 5 mcg/kg/hr.", "Dopamine 5 mcg/kg."),
        (
            "heparin 1000 units/hr 25000 units in 250 mL",
            "Heparin 1000 units/hr.",
            "Heparin 1000 units.",
        ),
    ]:
        assert _rate_status(note, faithful).status is LineStatus.SOURCE_FOUND, (note, faithful)
        _flagged_unit(note, dropped)


def test_units_per_litre_per_with_a_line_break_and_naming_without_a_rate() -> None:
    _flagged_unit("ALT 40 U/L", "ALT 40 units.")
    _flagged_unit("heparin 5 mg\nper hr", "Heparin 5 mg.")
    line = _rate_status("IVF 100/hr, NS 100 mL bolus", "Infusing at 100 kg.")
    assert line.status is LineStatus.NUMBER_MISMATCH
    assert [m.note_text for m in line.number_mismatches] == ["100 mL"]


def test_a_spaced_rate_with_no_number_after_the_denominator_is_still_a_rate() -> None:
    for note, text in [
        ("heparin 5 units / hr", "Heparin 5 units."),
        ("heparin 5 units / hr x 2", "Heparin 5 units."),
        ("heparin 5 units / hr then stop", "Heparin 5 units."),
    ]:
        _flagged_unit(note, text)
    assert _rate_status("heparin 5 units / hr", "Heparin 5 units/hr.").status is (
        LineStatus.SOURCE_FOUND
    )


def test_a_line_break_inside_a_rate_is_read_like_a_space() -> None:
    for note, text in [
        ("heparin 5 mg/\nhr", "Heparin 5 mg."),
        ("heparin 5 mg\n/hr", "Heparin 5 mg."),
        ("heparin 5 mg per\nhr", "Heparin 5 mg."),
        ("heparin 5 mg/\r\nhr", "Heparin 5 mg/min."),
        ("heparin 5 mg/hr", "Heparin 5 mg/\nmin."),
        ("heparin 5 mg/hr", "Heparin 5 mg."),
        ("IVF 100/\nhr", "IVF 100 mL."),
    ]:
        _flagged_unit(note, text)
    for note, text in [
        ("heparin 5 mg/\nhr", "Heparin 5 mg/hr."),
        ("heparin 5 mg/hr", "Heparin 5 mg per\nhour."),
    ]:
        assert _rate_status(note, text).status is LineStatus.SOURCE_FOUND, (note, text)


def test_a_concentration_unit_must_match_whole() -> None:
    for note, text in [
        ("Hgb 12 g/dL", "Hgb 12 g/L."),
        ("Hgb 12 g/L", "Hgb 12 g/dL."),
        ("Hgb 12 g/dL", "Hgb 12 mg/dL."),
        ("Glucose 12 mg/dL", "Glucose 12 g/dL."),
        ("Glucose 12 mg/dL", "Glucose 12 mg."),
        ("Glucose 12 mg/dL", "Glucose 12 mg/hr."),
        ("Glucose 12 mg", "Glucose 12 mg/dL."),
        ("Glucose 12 mg/hr", "Glucose 12 mg/dL."),
        ("Hgb 12 g", "Hgb 12 g/L."),
        ("Hgb 12 g/L", "Hgb 12 g."),
        ("K 4 mmol/L", "K 4 mEq/L."),
        ("K 4 mEq/L", "K 4 mmol/L."),
        ("K 4 mmol/L", "K 4 mmol."),
        ("Hgb 12 g/dL", "Hgb 12 g."),
    ]:
        _flagged_unit(note, text)
    for note, text in [
        ("Hgb 12 g/dL", "Hgb 12 g/dL."),
        ("Hgb 12 g/dL", "Hgb 12 g / dL."),
        ("Hgb 12 g/L", "Hgb 12 g/L."),
        ("Hgb 12 g/L", "Hgb 12 g / L."),
        ("Hgb 12 gm/L", "Hgb 12 g/L."),
        ("Glucose 12 mg/dl", "Glucose 12 mg/dL."),
        ("K 4 mEq/L", "K 4 meq/l."),
        ("K 4 mmol/L", "K 4 mmol/L."),
    ]:
        assert _rate_status(note, text).status is LineStatus.SOURCE_FOUND, (note, text)


def test_one_letter_shorthand_with_a_slash_is_still_not_a_unit() -> None:
    for note, text in [
        ("pt c/o pain 5", "Pain 5."),
        ("f/u 3 days", "Follow up 3 days."),
        ("u/a 2 done", "Urinalysis 2 done."),
    ]:
        assert _rate_status(note, text).status is LineStatus.SOURCE_FOUND, (note, text)


def test_the_mismatch_names_the_note_number_that_carries_the_rate() -> None:
    line = _rate_status("IVF 100/hr, NS 100 mL bolus", "Infusing at 100 mL/min.")
    [mismatch] = line.number_mismatches
    assert mismatch.note_text == "100/hr"
    line = _rate_status("IVF 100 mL/hr, NS 100 mL bolus", "Infusing at 100 mL/min.")
    [mismatch] = line.number_mismatches
    assert mismatch.note_text == "100 mL/hr"


def test_litres_are_a_volume_unit_for_the_facility_default() -> None:
    for text in ["IVF 100 L.", "IVF 100 l.", "IVF 100 litres.", "IVF 100 liters.", "IVF 100L."]:
        _flagged_unit("IVF 100", text)
    for note, text in [
        ("IVF 100", "IVF 100 mL."),
        ("IVF 1 L", "IVF 1 liter."),
        ("IVF 1L", "IVF 1 L."),
    ]:
        assert _rate_status(note, text).status is LineStatus.SOURCE_FOUND, (note, text)
    _flagged_unit("IVF 1 L", "IVF 1 mL.")
    _flagged_unit("IVF 100 mL", "IVF 100 L.")


def test_a_bare_rate_in_the_note_is_required_in_the_line_and_sources_no_dose_unit() -> None:
    for note, text in [
        ("heparin 1000/hr", "Heparin bolus 1000 units."),
        ("heparin 1000 / hr", "Heparin bolus 1000 units."),
        ("heparin 1000 per hour", "Heparin bolus 1000 units."),
        ("IVF 100/hr", "IVF 100 mL."),
        ("heparin 1000/hr", "Heparin 1000 units/min."),
        ("heparin 1000/hr", "Heparin 1000 units/hr."),
    ]:
        _flagged_unit(note, text)
    for note, text in [
        ("heparin 1000/hr", "Heparin 1000/hr."),
        ("IVF 100/hr", "IVF 100 mL/hr."),
        ("HR 88/min", "HR 88 bpm."),
        ("RR 18/min", "RR 18."),
    ]:
        assert _rate_status(note, text).status is LineStatus.SOURCE_FOUND, (note, text)


def test_per_week_per_month_and_per_shift_are_rates_compared_by_meaning() -> None:
    for note, text in [
        ("MTX 15 mg/week", "MTX 15 mg/month."),
        ("MTX 15 mg/week", "MTX 15 mg/day."),
        ("MTX 15 mg/wk", "MTX 15 mg/mo."),
        ("MTX 15 mg per month", "MTX 15 mg per week."),
        ("MTX 15 mg/week", "MTX 15 mg."),
        ("MTX 15 mg", "MTX 15 mg/week."),
        ("15 mg/shift", "15 mg/day."),
        ("15 mg/day", "15 mg per shift."),
        ("15 mg/shift", "15 mg/hr."),
    ]:
        _flagged_unit(note, text)
    for note, text in [
        ("MTX 15 mg/week", "MTX 15 mg per week."),
        ("MTX 15 mg/wk", "MTX 15 mg/weeks."),
        ("MTX 15 mg/month", "MTX 15 mg/mo."),
        ("15 mg/shift", "15 mg per shifts."),
    ]:
        assert _rate_status(note, text).status is LineStatus.SOURCE_FOUND, (note, text)


def test_a_spelled_out_rate_is_read_whole() -> None:
    for note, text in [
        ("5 mcg per kilograms per minute", "5 mcg/kg."),
        ("5 mcg per kilograms per minute", "5 mcg/kg/hr."),
        ("5 micrograms per kilograms per minutes", "5 mcg/kg."),
        ("dopamine 5 mcg/kg/min", "Dopamine 5 micrograms per kilograms per hour."),
        ("5 mcg per kilograms per minute", "5 mcg."),
    ]:
        _flagged_unit(note, text)
    for note, text in [
        ("5 mcg per kilograms per minute", "5 mcg/kg/min."),
        ("5 mcg/kg/min", "5 micrograms per kilograms per minute."),
    ]:
        assert _rate_status(note, text).status is LineStatus.SOURCE_FOUND, (note, text)


def test_a_different_rate_written_straight_after_the_lines_number_is_flagged() -> None:
    for note, text in [
        ("heparin 1000/hr", "Heparin 1000/min."),
        ("heparin 1000/hr", "Heparin 1000 per minute."),
        ("IVF 100/hr", "IVF 100/min."),
        ("heparin 1000 units/hr", "Heparin 1000/min."),
    ]:
        _flagged_unit(note, text)


def test_a_rate_after_the_lines_number_is_clean_where_the_note_has_none_or_agrees() -> None:
    for note, text in [
        ("HR 88 bpm", "HR 88/min."),
        ("HR 88/min", "HR 88 bpm."),
        ("RR 18/min", "RR 18."),
        ("heparin 1000/hr", "Heparin 1000/hr."),
        ("heparin 1000/hr", "Heparin 1000 per hour."),
        ("heparin 1000", "Heparin 1000/hr."),
    ]:
        assert _rate_status(note, text).status is LineStatus.SOURCE_FOUND, (note, text)
    # A line number with no unit is mL, so it can't drop the note's "units".
    line = _rate_status("heparin 1000 units/hr", "Heparin 1000/hr.")
    assert line.status is LineStatus.NUMBER_MISMATCH


def test_a_rate_the_note_writes_elsewhere_for_the_same_value_does_not_excuse_a_dropped_rate() -> (
    None
):
    for note, text in [
        ("IVF 100/hr. Urine 100", "Infusing at 100/min."),
        ("IVF 100/hr. Urine 100", "Running 100/min."),
        ("IVF 100/hr. Urine 100", "100/min."),
        ("heparin 1000/hr, bolus 1000", "Drip 1000/min."),
        ("heparin 1000 units/hr, 1000 units bolus given", "Drip at 1000/min."),
        ("IVF 100 mL/hr, NS 100 mL bolus", "Infusing at 100/min."),
        ("IVF 100/hr, NS 100 mL bolus", "Infusing at 100/min."),
        ("IVF 100/hr. Urine 100", "Infusing at 100 mL."),
        ("heparin 1000/hr, bolus 1000", "Drip at 1000 units."),
    ]:
        _flagged_unit(note, text)
    line = _rate_status("IVF 100/hr, NS 100 mL bolus", "Infusing at 100/min.")
    assert [m.note_text for m in line.number_mismatches] == ["100/hr"]
    line = _rate_status("heparin 1000/hr, bolus 1000", "Drip at 1000 units.")
    assert [m.note_text for m in line.number_mismatches] == ["1000/hr"]


def test_the_rate_check_stays_clean_for_vitals_and_agreeing_rates() -> None:
    for note, text in [
        ("HR 88 bpm", "HR 88/min."),
        ("HR 88/min", "HR 88 bpm."),
        ("RR 18/min", "RR 18."),
        ("heparin 1000", "Heparin 1000/hr."),
        ("IVF 100/hr then 100/min", "Running 100/min."),
    ]:
        assert _rate_status(note, text).status is LineStatus.SOURCE_FOUND, (note, text)
    # A bare "5/kg/min" is mL per kg per minute, not the note's mcg.
    line = _rate_status("dopamine 5 mcg/kg/min", "Dopamine 5/kg/min.")
    assert line.status is LineStatus.NUMBER_MISMATCH
    # A bare "2/min" is mL per minute, not the note's litres per minute.
    assert _rate_status("O2 2 lpm", "O2 2/min.").status is LineStatus.NUMBER_MISMATCH
    only_urine = _check("IVF 100/hr. Urine 100", "Urine 100.", ["Urine 100"])
    assert only_urine.status is LineStatus.SOURCE_FOUND
    only_urine = _check("IVF 100/hr. Urine 100", "Urine 100 mL.", ["Urine 100"])
    assert only_urine.status is LineStatus.SOURCE_FOUND


def test_a_time_after_a_number_needs_the_same_time_after_that_number_in_the_note() -> None:
    line = _check("morphine 2mg IV", "Morphine 2 mg IV for 2 hours.", ["morphine 2mg IV"])
    assert line.status is LineStatus.NUMBER_MISMATCH
    [mismatch] = line.number_mismatches
    assert (mismatch.kind, mismatch.draft_text, mismatch.note_text) == (
        MismatchKind.UNIT,
        "2 hours",
        "2mg",
    )
    for note, text, on, named in [
        ("NPO x 8", "NPO for 8 hours.", "8 hours", "8"),
        ("BT 38, TSB done", "TSB for 38 minutes.", "38 minutes", "38"),
        ("on antibiotics x 3 days", "On antibiotics for 3 weeks.", "3 weeks", "3 days"),
        ("pain 2/10 after 30 mins", "Pain 2/10 after 30 hours.", "30 hours", "30 mins"),
        ("IVF 100 cc/hr x 8 hrs", "IVF 100 mL/hr for 8 min.", "8 min", "8 hrs"),
        ("NPO x 8 hrs", "NPO for 8days.", "8days", "8 hrs"),
        ("for 2 wks", "For 2 days.", "2 days", "2 wks"),
        ("TSB x 20 minutes", "TSB for 20 h.", "20 h", "20 minutes"),
    ]:
        line = _check(note, text, [note])
        assert line.status is LineStatus.NUMBER_MISMATCH, (note, text)
        [mismatch] = line.number_mismatches
        assert (mismatch.kind, mismatch.draft_text, mismatch.note_text) == (
            MismatchKind.UNIT,
            on,
            named,
        ), (note, text)


def test_a_time_after_a_number_passes_when_the_note_gives_it_in_any_spelling() -> None:
    for note, text in [
        ("D5LR 1L x 8 hrs", "D5LR 1 L over 8 hours."),
        ("D5LR 1L/8hrs", "D5LR 1 L over 8 h."),
        ("NPO x 8 hr", "NPO for 8hrs."),
        ("TSB for 20 mins", "Tepid sponge bath for 20 minutes."),
        ("TSB x 20 min", "TSB for 20 mins."),
        ("on antibiotics x 3 days", "On antibiotics for 3 days."),
        ("antibiotics day 1 of 7 days", "Day 1 of 7 days of antibiotics."),
        ("for 2 wks", "For 2 weeks."),
        ("for 2 week", "For 2 wk."),
        ("turned q2 hrs", "Turned every 2 hours."),
        # A time the note writes and the line leaves out is not checked.
        ("NPO x 8 hrs", "NPO, 8 in all."),
        # Only a time right after the number: these words are something else.
        ("BP 90/60, recheck at 2 AM", "BP 90/60, rechecked at 2 AM."),
        ("pain 5/10", "Pain 5/10 for hours."),
        ("2 tabs given", "2 tabs given, minutes apart."),
        ("ambulated 10 m", "Ambulated 10 m."),
    ]:
        assert _check(note, text, [note]).status is LineStatus.SOURCE_FOUND, (note, text)


def _frequency_findings(note: str, text: str) -> list[tuple[str, Span]]:
    line = _check(note, text, [note])
    for mismatch in line.number_mismatches:
        assert mismatch.kind is MismatchKind.VALUE
        assert (mismatch.note_text, mismatch.note_span) == (None, None)
    return [(m.draft_text, m.draft_span) for m in line.number_mismatches]


def test_weekly_note_drafted_as_daily_is_flagged() -> None:
    for phrase in ("daily", "every day", "once a day"):
        text = f"MTX 15 mg {phrase}."
        line = _check("MTX 15 mg weekly", text, ["MTX 15 mg weekly"])
        assert line.status is LineStatus.NUMBER_MISMATCH, phrase
        [mismatch] = line.number_mismatches
        assert mismatch.kind is MismatchKind.VALUE
        start = text.index(phrase)
        assert (mismatch.draft_text, mismatch.draft_span) == (
            phrase,
            Span(start=start, end=start + len(phrase)),
        )
        assert (mismatch.note_text, mismatch.note_span) == (None, None)


def test_daily_synonyms_pass() -> None:
    spellings = ("daily", "every day", "once a day", "once daily", "each day", "once per day")
    for a in spellings:
        for b in spellings:
            note = f"metformin 500 mg {a}"
            line = _check(note, f"Metformin 500 mg {b}.", [note])
            assert line.status is LineStatus.SOURCE_FOUND, (a, b)


def test_weekly_synonyms_pass_and_weekly_against_daily_flags() -> None:
    spellings = ("weekly", "every week", "each week", "once a week", "once per week", "once weekly")
    for a in spellings:
        for b in spellings:
            assert _frequency_findings(f"MTX 15 mg {a}", f"MTX 15 mg {b}.") == [], (a, b)
    assert _frequency_findings("MTX 15 mg daily", "MTX 15 mg weekly.") == [
        ("weekly", Span(start=10, end=16))
    ]


def test_counted_frequencies_pass_each_other_when_the_count_is_spelled_alike() -> None:
    # A count in words ("twice", "three") and a count in digits are checked as numbers, as before:
    # "2 times a day" for a note's "twice daily" flags the "2".
    for group in (
        ("twice daily", "twice a day", "twice per day"),
        ("2 times a day", "2x daily", "2 x a day", "2.0 times per day", "2 times daily"),
        ("three times a day", "three times daily"),
    ):
        for a in group:
            for b in group:
                found = _frequency_findings(f"paracetamol 500 mg {a}", f"Paracetamol 500 mg {b}.")
                assert found == [], (a, b)


def test_a_different_count_or_period_is_flagged_on_the_frequency() -> None:
    assert _frequency_findings("amox 3 times a day", "Amox 3 times a week.") == [
        ("3 times a week", Span(start=5, end=19))
    ]
    assert _frequency_findings("amox twice daily", "Amox once a day.") == [
        ("once a day", Span(start=5, end=15))
    ]
    assert _frequency_findings("amox once a day", "Amox twice daily.") == [
        ("twice daily", Span(start=5, end=16))
    ]


def test_every_other_day_is_not_every_day() -> None:
    assert _frequency_findings("enox 40 mg every day", "Enox 40 mg every other day.") == [
        ("every other day", Span(start=11, end=26))
    ]
    assert _frequency_findings("enox 40 mg every other day", "Enox 40 mg every day.") == [
        ("every day", Span(start=11, end=20))
    ]
    assert _frequency_findings("enox 40 mg every other day", "Enox 40 mg every other day.") == []


def test_od_is_not_daily_and_an_abbreviation_is_not_a_phrase() -> None:
    assert _frequency_findings("enox 40 mg daily", "Enox 40 mg OD.") == [
        ("OD", Span(start=11, end=13))
    ]
    assert _frequency_findings("enox 40 mg OD", "Enox 40 mg daily.") == [
        ("daily", Span(start=11, end=16))
    ]
    assert _frequency_findings("enox 40 mg BID", "Enox 40 mg twice a day.") == [
        ("twice a day", Span(start=11, end=22))
    ]
    assert _frequency_findings("enox 40 mg QOD", "Enox 40 mg every other day.") == [
        ("every other day", Span(start=11, end=26))
    ]


def test_a_frequency_the_quotes_lack_replaces_the_findings_it_overlaps() -> None:
    assert _frequency_findings("amox daily", "Amox twice daily.") == [
        ("twice daily", Span(start=5, end=16))
    ]
    assert _frequency_findings("amox 500 mg", "Amox 500 mg 3 times a day.") == [
        ("3 times a day", Span(start=12, end=25))
    ]
    # A one-click "use the numbers from your note" must not keep a wrong period.
    assert _frequency_findings("amox 2 times a week", "Amox 3 times a day.") == [
        ("3 times a day", Span(start=5, end=18))
    ]


def test_a_frequency_the_quotes_give_leaves_the_number_findings_standing() -> None:
    assert [d for d, _ in _frequency_findings("amox 2x daily", "Amox twice daily.")] == ["twice"]
    assert [d for d, _ in _frequency_findings("amox twice daily", "Amox 2x daily.")] == ["2"]


def test_a_dose_unit_finding_beside_a_wrong_frequency_stays() -> None:
    # The frequency replaces only the findings it overlaps: the dose's unit is still flagged.
    note = "MTX 15 mg weekly"
    line = _check(note, "MTX 15 g daily.", [note])
    assert [(m.kind, m.draft_text, m.note_text) for m in line.number_mismatches] == [
        (MismatchKind.UNIT, "15 g", "15 mg"),
        (MismatchKind.VALUE, "daily", None),
    ]
    assert [m.draft_span for m in line.number_mismatches] == [
        Span(start=4, end=8),
        Span(start=9, end=14),
    ]


def test_a_count_before_every_or_each_is_a_count() -> None:
    note = "metformin 500 mg daily, 2 tabs"
    assert _frequency_findings(note, "Metformin 500 mg 2 times every day.") == [
        ("2 times every day", Span(start=17, end=34))
    ]
    assert _frequency_findings(note, "Metformin 500 mg 2x every day.") == [
        ("2x every day", Span(start=17, end=29))
    ]
    note = "metformin 500 mg daily, vomited twice"
    assert _frequency_findings(note, "Metformin 500 mg twice every day.") == [
        ("twice every day", Span(start=17, end=32))
    ]
    assert _frequency_findings("MTX 15 mg weekly, 3 tabs", "MTX 15 mg 3 times each week.") == [
        ("3 times each week", Span(start=10, end=27))
    ]
    assert _frequency_findings("amox twice a day", "Amox twice every day.") == []


def test_a_frequency_is_read_in_any_case_and_with_hyphens() -> None:
    assert _frequency_findings("amox ONCE-A-DAY", "Amox once a day.") == []
    assert _frequency_findings("amox once daily", "Amox ONCE-A-DAY.") == []
    assert _frequency_findings("amox daily", "Amox EVERY\nDAY.") == []


def test_only_whole_words_are_frequencies() -> None:
    assert _frequency_findings("amox daily", "Amox Everyday.") == []
    for text in ("Dailies done.", "Weekday shift.", "Everything done."):
        assert _frequency_findings("pt resting", text) == [], text


def test_a_count_before_every_night_shift_or_other_is_a_count() -> None:
    for note, text, phrase in [
        (
            "melatonin 3 mg nightly, 2 tabs",
            "Melatonin 3 mg 2 times every night.",
            "2 times every night",
        ),
        (
            "melatonin 3 mg nightly, vomited twice",
            "Melatonin 3 mg twice each night.",
            "twice each night",
        ),
        ("turn pt every shift, 2 staff", "Turn pt 2 times every shift.", "2 times every shift"),
        ("turn pt every shift, vomited twice", "Turn pt twice each shift.", "twice each shift"),
        (
            "enox 40 mg every other day, 2 tabs",
            "Enox 40 mg 2 times every other day.",
            "2 times every other day",
        ),
        (
            "enox 40 mg every other day, vomited twice",
            "Enox 40 mg twice every other day.",
            "twice every other day",
        ),
    ]:
        start = text.index(phrase)
        assert _frequency_findings(note, text) == [
            (phrase, Span(start=start, end=start + len(phrase)))
        ], text
    assert (
        _frequency_findings(
            "enox 40 mg 2 times every other day", "Enox 40 mg 2 times every other day."
        )
        == []
    )


def test_a_count_before_everyday_and_every_other_night_is_a_count() -> None:
    for note, text, phrase in [
        (
            "metformin 500 mg daily, 2 tabs",
            "Metformin 500 mg 2 times everyday.",
            "2 times everyday",
        ),
        ("metformin 500 mg daily, 2 tabs", "Metformin 500 mg 2x everyday.", "2x everyday"),
        (
            "metformin 500 mg every day, vomited twice",
            "Metformin 500 mg twice everyday.",
            "twice everyday",
        ),
        (
            "melatonin 3 mg nightly, 2 tabs",
            "Melatonin 3 mg 2 times per night.",
            "2 times per night",
        ),
        (
            "melatonin 3 mg nightly, 2 tabs",
            "Melatonin 3 mg 2 times every other night.",
            "2 times every other night",
        ),
        ("melatonin 3 mg nightly", "Melatonin 3 mg every other night.", "every other night"),
    ]:
        start = text.index(phrase)
        assert _frequency_findings(note, text) == [
            (phrase, Span(start=start, end=start + len(phrase)))
        ], text
    assert _frequency_findings("turn pt every other shift", "Turn pt every other shift.") == []
    assert (
        _frequency_findings("melatonin 3 mg twice a night", "Melatonin 3 mg twice a night.") == []
    )


def test_a_dose_then_a_or_an_and_a_period_is_checked_as_a_frequency() -> None:
    for note in ("MTX 15 mg weekly", "MTX 15 mg once a week"):
        assert _frequency_findings(note, "MTX 15 mg a day.") == [
            ("a day", Span(start=10, end=15))
        ], note
    for note, text in (
        ("metformin 500 mg daily", "Metformin 500 mg a day."),
        ("MTX 15 mg weekly", "MTX 15 mg a week."),
        ("metformin 500 mg once a day", "Metformin 500 mg a day."),
    ):
        assert _frequency_findings(note, text) == [], (note, text)
    # Only the line reads "a day" after a dose: a note's "15 mg a day" gives no frequency, so it
    # can't stand for the line's "weekly" or "once a day" (the safe direction, as before "a day"
    # was read at all).
    assert _frequency_findings("MTX 15 mg a week", "MTX 15 mg weekly.") == [
        ("weekly", Span(start=10, end=16))
    ]
    assert _frequency_findings("metformin 500 mg a day", "Metformin 500 mg once a day.") == [
        ("once a day", Span(start=17, end=27))
    ]
    # "a day" after no dose is no frequency, so it can't stand for "daily".
    note = "fever for a day, MTX 15 mg weekly"
    assert _frequency_findings(note, "MTX 15 mg daily.") == [("daily", Span(start=10, end=15))]


def test_a_quote_never_gives_a_frequency_by_a_or_an_and_a_period_after_a_dose() -> None:
    # A quote may stop before the "ago" ("last dose 15 mg a day"), and a time phrase may have more
    # words ("a day or two ago"): so a quoted "15 mg a day" can't stand for "daily".
    note = "MTX 15 mg weekly, last dose 15 mg a day ago"
    for quotes in (["last dose 15 mg a day"], ["MTX 15 mg weekly", "last dose 15 mg a day"]):
        [mismatch] = _check(note, "Last dose 15 mg daily.", quotes).number_mismatches
        assert (mismatch.kind, mismatch.draft_text) == (MismatchKind.VALUE, "daily"), quotes
        assert (mismatch.note_text, mismatch.note_span) == (None, None), quotes
    note = "started metformin 500 mg a week ago, now 500 mg daily"
    line = _check(note, "Metformin 500 mg weekly.", ["started metformin 500 mg a week"])
    [mismatch] = line.number_mismatches
    assert (mismatch.kind, mismatch.draft_text) == (MismatchKind.VALUE, "weekly")
    assert (mismatch.note_text, mismatch.note_span) == (None, None)
    for note, text in (
        ("MTX 15 mg weekly, last dose 15 mg a day or two ago", "MTX 15 mg daily."),
        ("metformin 500 mg daily, started 500 mg a week or so ago", "Metformin 500 mg weekly."),
        ("metformin 500 mg daily, started 500 mg a week back", "Metformin 500 mg weekly."),
        ("MTX 15 mg weekly, given 15 mg a day after the infusion", "MTX 15 mg daily."),
        ("metformin 500 mg daily, 500 mg a week and a half ago", "Metformin 500 mg weekly."),
        ("MTX 15 mg weekly, 15 mg a day since", "MTX 15 mg daily."),
        ("MTX 15 mg weekly, 15 mg a day previously", "MTX 15 mg daily."),
        ("MTX 15 mg weekly, 15 mg a day (ago)", "MTX 15 mg daily."),
        ("MTX 15 mg weekly, 15 mg a day - ago", "MTX 15 mg daily."),
        ("MTX 15 mg weekly, 15 mg a day... ago", "MTX 15 mg daily."),
    ):
        phrase = text.split()[-1].rstrip(".")
        start = text.index(phrase)
        assert _frequency_findings(note, text) == [
            (phrase, Span(start=start, end=start + len(phrase)))
        ], note


def test_a_dose_then_a_or_an_and_a_period_before_a_time_word_is_no_frequency() -> None:
    # "a day ago" says when, not how often, so it can't stand for "daily".
    for note, text, phrase in (
        ("MTX 15 mg weekly, last dose 15 mg a day ago", "MTX 15 mg daily.", "daily"),
        (
            "started metformin 500 mg a week ago, now 500 mg daily",
            "Metformin 500 mg weekly.",
            "weekly",
        ),
        ("MTX 15 mg weekly, given 15 mg a day early", "MTX 15 mg daily.", "daily"),
        ("IVF 1 L every shift, 1 L a night before", "IVF 1 L nightly.", "nightly"),
    ):
        start = text.index(phrase)
        assert _frequency_findings(note, text) == [
            (phrase, Span(start=start, end=start + len(phrase)))
        ], note


def test_a_count_then_a_slash_and_a_period_is_checked_as_a_frequency() -> None:
    # A gas name beside the dose can't make "2x/day" pass for a once-daily dose.
    note = "SpO2 95%, metformin 500 mg daily"
    assert _frequency_findings(note, "Metformin 500 mg 2x/day.") == [
        ("2x/day", Span(start=17, end=23))
    ]
    note = "metformin 500 mg daily, 2 tabs"
    assert _frequency_findings(note, "Metformin 500 mg 2 times/day.") == [
        ("2 times/day", Span(start=17, end=28))
    ]
    for note, text in (
        ("metformin 500 mg 2x daily", "Metformin 500 mg 2x/day."),
        ("metformin 500 mg 2 times a day", "Metformin 500 mg 2 times / day."),
        ("metformin 500 mg twice a day", "Metformin 500 mg twice/day."),
        ("metformin 500 mg 2x/day", "Metformin 500 mg 2 times daily."),
    ):
        assert _frequency_findings(note, text) == [], (note, text)


def test_label_with_is_at_tilde_or_paren_reads_the_number() -> None:
    for form in ("HR is 88", "HR was 88", "HR at 88", "HR of 88", "HR ~88", "HR (88)"):
        note = f"{form}, RR 20"
        [mismatch] = _check(note, "HR 20.", [note]).number_mismatches
        assert mismatch.kind is MismatchKind.VALUE, form
        assert mismatch.note_text == "88", form
        assert _check(note, "HR 88.", [note]).status is LineStatus.SOURCE_FOUND, form
    [mismatch] = _check("HR 88 RR 20", "Heart rate is 20.", ["HR 88 RR 20"]).number_mismatches
    assert (mismatch.kind, mismatch.note_text) == (MismatchKind.VALUE, "88")
    note = "pulse rate is 88, RR 20"
    [mismatch] = _check(note, "HR 20.", [note]).number_mismatches
    assert (mismatch.kind, mismatch.note_text) == (MismatchKind.VALUE, "88")


def test_a_label_reads_past_every_joiner_in_order() -> None:
    for form, offered in (
        ("HR ~ 88", "88"),
        ("HR: ~88", "88"),
        ("HR is >100", ">100"),
        ("HR (>100)", ">100"),
        ("HR >= 100", ">= 100"),
        ("heart rate (88)", "88"),
    ):
        note = f"{form}, RR 20"
        [mismatch] = _check(note, "HR 20.", [note]).number_mismatches
        assert (mismatch.kind, mismatch.note_text) == (MismatchKind.VALUE, offered), form
        start = note.index(offered)
        assert mismatch.note_span == Span(start=start, end=start + len(offered)), form


def test_a_joining_word_with_no_label_before_it_stays_the_label() -> None:
    note = "at 0800 HR 88"
    line = _check(note, "HR 88 at 0800.", [note])
    assert line.status is LineStatus.SOURCE_FOUND
    # "at" is the label of both times, so a wrong time is paired with the note's time.
    note = "at 0800, HR 88"
    [mismatch] = _check(note, "At 0900.", [note]).number_mismatches
    assert (mismatch.kind, mismatch.draft_text) == (MismatchKind.VALUE, "0900")
    assert (mismatch.note_text, mismatch.note_span) == ("0800", Span(start=3, end=7))


def test_lost_comparator_is_flagged() -> None:
    note = "HR >100 sustained"
    [mismatch] = _check(note, "HR 100.", [note]).number_mismatches
    assert mismatch.kind is MismatchKind.VALUE
    assert (mismatch.draft_text, mismatch.draft_span) == ("100", Span(start=3, end=6))
    assert (mismatch.note_text, mismatch.note_span) == (">100", Span(start=3, end=7))
    for faithful in ("HR >100.", "HR > 100."):
        assert _check(note, faithful, [note]).status is LineStatus.SOURCE_FOUND, faithful
    [mismatch] = _check(note, "HR <100.", [note]).number_mismatches
    assert (mismatch.kind, mismatch.draft_text) == (MismatchKind.VALUE, "<100")
    assert (mismatch.draft_span, mismatch.note_text) == (Span(start=3, end=7), ">100")
    equal = "HR >=100"
    assert _check(equal, "HR ≥100.", [equal]).status is LineStatus.SOURCE_FOUND
    assert _check("HR ≤100", "HR <=100.", ["HR ≤100"]).status is LineStatus.SOURCE_FOUND
    [mismatch] = _check("HR 100", "HR >100.", ["HR 100"]).number_mismatches
    assert (mismatch.draft_text, mismatch.draft_span) == (">100", Span(start=3, end=7))
    assert (mismatch.note_text, mismatch.note_span) == ("100", Span(start=3, end=6))
    arrow = "HR 88->110"
    assert _check(arrow, "HR 110.", [arrow]).status is LineStatus.SOURCE_FOUND
    assert _check("HR 88-->110", "HR 110.", ["HR 88-->110"]).status is LineStatus.SOURCE_FOUND
    assert _kinds(_check(arrow, "HR 20.", [arrow])) == [MismatchKind.VALUE]
    assert _check("HR 88=>110", "HR 110.", ["HR 88=>110"]).status is LineStatus.SOURCE_FOUND
    assert _check("HR ~88", "HR 88.", ["HR ~88"]).status is LineStatus.SOURCE_FOUND
    assert _check("HR 88", "HR ~88.", ["HR 88"]).status is LineStatus.SOURCE_FOUND


def test_a_lost_comparator_ends_that_numbers_checks() -> None:
    note = "NS >100 mL/hr"
    [mismatch] = _check(note, "NS 100 L/hr.", [note]).number_mismatches
    assert mismatch.kind is MismatchKind.VALUE
    assert (mismatch.draft_text, mismatch.note_text) == ("100", ">100")


def test_a_two_word_label_from_the_table_is_the_label_as_a_whole() -> None:
    cases = [
        ("resp rate 20, pulse rate 88", "Pulse rate 22.", "88", Span(start=25, end=27)),
        ("pulse rate 88, resp rate 20", "Resp rate 22.", "20", Span(start=25, end=27)),
        ("resp rate 20, heart rate 88", "Pulse rate 22.", "88", Span(start=25, end=27)),
    ]
    for note, text, expected, span in cases:
        [mismatch] = _check(note, text, [note]).number_mismatches
        assert (mismatch.kind, mismatch.note_text) == (MismatchKind.VALUE, expected), text
        assert mismatch.note_span == span, text
    note = "heart rate 88, RR 20"
    assert _check(note, "Resp rate 20.", [note]).status is LineStatus.SOURCE_FOUND
    note = "pulse rate 88, IV rate 100 mL/hr"
    [mismatch] = _check(note, "IV rate 88 mL/hr.", [note]).number_mismatches
    assert (mismatch.kind, mismatch.note_text) == (MismatchKind.VALUE, "100")
    assert mismatch.note_span == Span(start=23, end=26)


def test_a_joining_word_before_a_time_or_a_setting_stays_the_label() -> None:
    rows = [
        ("BP at 0600 90/60", "BP 90/60 at 0600."),
        ("T at 2200 38.9", "T 38.9 at 2200."),
        ("HR at 0800 was 110", "HR 110 at 0800."),
        ("HR at 0800 110, at 1000 96", "HR 96 at 1000."),
        ("Sat at 2L 95%", "Sat 95%."),
        ("BP at 10:30 90/60", "BP 90/60 at 10:30."),
        ("Temp at 2pm 38.9", "Temp 38.9 at 2pm."),
        ("Temp at 10 am 38.9", "Temp 38.9 at 10 am."),
    ]
    for note, text in rows:
        assert _check(note, text, [note]).status is LineStatus.SOURCE_FOUND, (note, text)


def test_a_joining_word_before_a_vital_is_still_read_past() -> None:
    for note, text, expected in (
        ("HR at 88, RR 20", "HR 20.", "88"),
        ("HR at 110, RR 20", "HR 20.", "110"),
        ("HR is 88 bpm, RR 20", "HR 20 bpm.", "88"),
        ("SpO2 at 95%, HR 80", "SpO2 80%.", "95"),
    ):
        [mismatch] = _check(note, text, [note]).number_mismatches
        assert (mismatch.kind, mismatch.note_text) == (MismatchKind.VALUE, expected), note


def test_a_number_after_an_arrow_takes_the_label_only_when_written_alike() -> None:
    for note, text in (
        ("HR 88->110", "HR 110."),
        ("SpO2 88%->95%", "SpO2 95%."),
        ("T 38.5 C -> 37.8 C", "T 37.8 C."),
        ("HR 88->100->110", "HR 110."),
        ("BP 90/60 => 100/70", "BP 100/70."),
    ):
        assert _check(note, text, [note]).status is LineStatus.SOURCE_FOUND, note
    for note, text in (
        ("Pain 8/10 -> 2 mg morphine given", "Pain 2."),
        ("BP 90/60 -> 500 mL NS bolus", "BP 500."),
        ("HR 88 -> RR 20", "HR 20."),
        ("HR 88 bpm -> 110", "HR 110."),
    ):
        assert _kinds(_check(note, text, [note])) == [MismatchKind.VALUE], note
    note = "Temp 39.2, paracetamol 650 mg given"
    line = _check(note, "Temp 39.2 -> 650 mg paracetamol given.", [note])
    assert line.status is LineStatus.SOURCE_FOUND


def test_a_very_long_note_of_arrows_is_checked_without_error() -> None:
    note = "HR 1" + "->1" * 1500
    assert _check(note, "HR 1.", [note]).status is LineStatus.SOURCE_FOUND
    line = _check("HR 88", "HR 88" + "->88" * 1500 + ".", ["HR 88"])
    assert line.status is LineStatus.SOURCE_FOUND


def test_units_are_read_once_per_number_not_once_per_quote() -> None:
    note = " ".join(f"HR {80 + i}" for i in range(40))
    quotes = [f"HR {80 + i}" for i in range(40)]
    text = "HR 80."
    calls = 0

    def counting(raw: str, span: Span) -> object:
        nonlocal calls
        calls += 1
        return written_unit(raw, span)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("nursing_core.pipeline.verify.written_unit", counting)
        line = _check(note, text, quotes)
    assert line.status is LineStatus.SOURCE_FOUND
    assert calls <= 40 + 1


def test_a_number_after_an_arrow_needs_the_same_words_after_it() -> None:
    for note, text in (
        ("Pain 8 -> 2 tabs paracetamol given", "Pain 2."),
        ("HR 120 -> 1 tab metoprolol", "HR 1."),
        ("HR 88 bpm -> 20 cpm", "HR 20."),
        ("IV 100/hr -> 80", "IV 80."),
    ):
        assert _kinds(_check(note, text, [note])) == [MismatchKind.VALUE], note
    for note, text in (
        ("HR 88 bpm -> 110 bpm", "HR 110 bpm."),
        ("SpO2 88%->95%", "SpO2 95%."),
        ("T 38.5 C -> 37.8 C", "T 37.8 C."),
        ("HR 88->110", "HR 110."),
        ("HR 88 -> >110", "HR >110."),
    ):
        assert _check(note, text, [note]).status is LineStatus.SOURCE_FOUND, note


def test_only_at_keeps_a_time_or_a_setting_as_the_label() -> None:
    for note, text in (
        ("Intake was 1200 mL, output 800 mL", "Intake 800 mL."),
        ("UO was 30 mL/hr, IVF 80 mL/hr", "UO 80 mL/hr."),
        ("Intake of 1200, output 800", "Intake 800."),
    ):
        assert _kinds(_check(note, text, [note])) == [MismatchKind.VALUE], note
    for note, text in (("HR at 2400 110", "HR 110."),):
        assert _check(note, text, [note]).status is LineStatus.SOURCE_FOUND, note


def test_a_decimal_after_at_is_a_value_not_a_time() -> None:
    for note, text in (
        ("K at 3.50, Na 135", "K 135."),
        ("FiO2 at 0.40, PEEP 5", "FiO2 5."),
        ("BP at 10.30 90/60", "BP 90/60."),
    ):
        assert _kinds(_check(note, text, [note])) == [MismatchKind.VALUE], note


def test_a_symbol_unit_after_an_arrow_counts_as_what_is_written_after_it() -> None:
    for note, text in (
        ("HR 88 -> 38.5°C", "HR 38.5."),
        ("HR 88 -> 101°F", "HR 101."),
        ("Pain 8 -> 37.9°C", "Pain 37.9."),
    ):
        assert _kinds(_check(note, text, [note])) == [MismatchKind.VALUE], note
    note = "T 38.5 °C -> 37.8 °C"
    assert _check(note, "T 37.8 °C.", [note]).status is LineStatus.SOURCE_FOUND


def test_the_next_reading_after_an_arrow_does_not_stop_the_label() -> None:
    for note, text in (
        ("HR 88->110 RR 20", "HR 110."),
        ("BP 90/60->100/70 HR 88", "BP 100/70."),
        ("HR 88->110 resp rate 20", "HR 110."),
    ):
        assert _check(note, text, [note]).status is LineStatus.SOURCE_FOUND, note
    for note, text in (
        ("Pain 8 -> 2 tabs paracetamol given", "Pain 2."),
        ("HR 88->110 sustained", "HR 110."),
    ):
        assert _kinds(_check(note, text, [note])) == [MismatchKind.VALUE], note


def test_each_line_reads_only_the_note_numbers_its_quotes_overlap() -> None:
    note = " ".join(f"HR {80 + i}" for i in range(300))
    calls = 0

    def counting(raw: str, span: Span) -> object:
        nonlocal calls
        calls += 1
        return written_unit(raw, span)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("nursing_core.pipeline.verify.written_unit", counting)
        for i in (3, 150, 290):
            calls = 0
            quotes = [f"HR {80 + i}", f"HR {81 + i}"]
            line = _check(note, f"HR {80 + i}.", quotes)
            assert line.status is LineStatus.SOURCE_FOUND
            assert calls <= 2 + 1


def test_a_sign_written_after_a_number_after_an_arrow_is_what_is_written_after_it() -> None:
    for note in (
        "HR 88 -> 38.5°",
        "HR 88 -> 38.5 °",
        "HR 88 -> 38.5°c",
        "HR 88 -> 38.5°f",
        "HR 88 -> 38.5*C",
    ):
        [mismatch] = _check(note, "HR 38.5.", [note]).number_mismatches
        # The note's 38.5 takes no label, so the line may mean it: no note number is offered,
        # as a one-click fix could write the other reading over it.
        assert (mismatch.kind, mismatch.note_text) == (MismatchKind.VALUE, None), note
        assert mismatch.note_span is None, note
    for note, text in (
        ("IV 100 per hr -> 80 per min", "IV 80."),
        ("IV 100 / hr -> 80 / min", "IV 80."),
    ):
        assert _kinds(_check(note, text, [note])) == [MismatchKind.VALUE], note
    for note, text in (
        ("T 38.5 °C -> 37.8 °C", "T 37.8 °C."),
        ("IV 100 / hr -> 80 / hr", "IV 80 / hr."),
        ("SpO2 88%->95%", "SpO2 95%."),
    ):
        assert _check(note, text, [note]).status is LineStatus.SOURCE_FOUND, note


def test_a_measures_word_after_an_arrow_starts_the_next_reading_only_before_a_number() -> None:
    for note, text in (
        ("HR 88 -> 37.8 o C", "HR 37.8."),
        ("HR 88 -> 37 o", "HR 37."),
        ("HR 120 -> 94 sats", "HR 94."),
        ("HR 120 -> 37.9 temp", "HR 37.9."),
        ("CBG 250 -> 4 i.u.", "CBG 4."),
        ("HR 88 -> 2 in", "HR 2."),
        ("Intake 500 -> 300 output", "Intake 300."),
        ("HR 120 -> 94 sat at 0800", "HR 94."),
        ("HR 120 -> 94 sat at 2L", "HR 94."),
        ("Pain 8 -> 2\u00a0tabs paracetamol given", "Pain 2."),
        # A label too far before its number is no label, and a run too long to read is alike
        # to nothing.
        ("HR 88->110" + " " * 70 + "RR 20", "HR 110."),
        ("Pain 8 -> 2" + "x" * 70, "Pain 2."),
    ):
        assert _kinds(_check(note, text, [note])) == [MismatchKind.VALUE], note
    # What follows a number is read past the quote's end, whatever the quote.
    note = "HR 120 -> 94 sat at 2L"
    assert _kinds(_check(note, "HR 94.", ["HR 120 -> 94 sat"])) == [MismatchKind.VALUE]
    for note, text in (
        ("HR 88->110, RR 20", "HR 110."),
        ("HR 88->110\nRR 20", "HR 110."),
        ("HR 88->110 RR: 20", "HR 110."),
        ("HR 88->110 RR is 20", "HR 110."),
        ("HR 88->110 RR at 20", "HR 110."),
        ("HR 88->110 pulse rate (90)", "HR 110."),
        ("HR 88 -> 110.", "HR 110."),
    ):
        assert _check(note, text, [note]).status is LineStatus.SOURCE_FOUND, note


def test_a_measures_word_glued_to_the_next_number_does_not_start_the_next_reading() -> None:
    for note, text in (
        ("HR 120 -> 94 O2", "HR 94."),
        ("HR 120 -> 94 O2 via NC", "HR 94."),
        ("HR 120 -> 94 o2 on RA", "HR 94."),
        ("HR 120 -> 94 O2 sat", "HR 94."),
        ("Temp 39.1 -> 94 o2 RA", "Temp 94."),
        ("Pain 8 -> 2 O2 started", "Pain 2."),
        ("RR 30 -> 2 o2 lpm", "RR 2."),
        ("HR 88 -> 37 t2", "HR 37."),
        ("Pain 8 -> 2 i2", "Pain 2."),
        ("HR 88->110 RR20", "HR 110."),
    ):
        assert _kinds(_check(note, text, [note])) == [MismatchKind.VALUE], note
    note = "HR 120 -> 94 O2"
    assert _kinds(_check(note, "HR 94.", ["HR 120 -> 94"])) == [MismatchKind.VALUE]
    note = "CBG 94 -> >0800 o2"
    [mismatch] = _check(note, "CBG 0800.", [note]).number_mismatches
    # The note's 0800 takes no label, so the line may mean it: no note number is offered, as a
    # one-click fix could write the 94 over it.
    assert (mismatch.kind, mismatch.note_text, mismatch.note_span) == (
        MismatchKind.VALUE,
        None,
        None,
    )


def test_a_measures_word_before_a_setting_does_not_start_the_next_reading() -> None:
    for form in ("sat 2L", "sat (2L)", "sat: 2L", "sat is 2L", "sat of 2L", "sat 2 lpm"):
        note = f"HR 120 -> 94 {form}"
        assert _kinds(_check(note, "HR 94.", [note])) == [MismatchKind.VALUE], note
    for note, text in (
        ("HR 88->110 RR 20", "HR 110."),
        ("HR 88->110 RR 20 cpm", "HR 110."),
        ("HR 88->110 T 37.8 C", "HR 110."),
    ):
        assert _check(note, text, [note]).status is LineStatus.SOURCE_FOUND, note


def test_a_run_of_punctuation_after_a_number_after_an_arrow_is_skipped_for_what_follows() -> None:
    # Nothing after the punctuation, or a label the next number follows: the label is carried.
    for after in (
        "!",
        "?",
        " (",
        " -",
        "...",
        "\u2026",
        " - RR 20",
        " -- RR 20",
        " : RR: 20",
        "! RR 20",
    ):
        note = f"HR 88->110{after}"
        assert _check(note, "HR 110.", [note]).status is LineStatus.SOURCE_FOUND, note
    # Anything else after it is what is written after the number, so the label is not carried.
    for after in (
        " - MD notified",
        ": improving",
        " ... improving",
        " \u2013 MD aware",
        " \u2014 MD aware",
        "\u2026 improving",
        " -- stable",
        " - 2 tabs given",
        " -- 2 mg given",
    ):
        note = f"HR 88->110{after}"
        assert _kinds(_check(note, "HR 110.", [note])) == [MismatchKind.VALUE], note
    for note, text in (
        ("Pain 8 -> 2 - tabs", "Pain 2."),
        ("HR 88 -> 37.8 - °C", "HR 37.8."),
        ("HR 88 -> 38.5: temp", "HR 38.5."),
        ("HR 120 -> 94 : O2 sat", "HR 94."),
        ("HR 120 -> 94 ( sats )", "HR 94."),
        ("HR 120 -> 94 - sats", "HR 94."),
        ("HR 88 -> 38.5°", "HR 38.5."),
        ("HR 88 -> 38.5*C", "HR 38.5."),
        ("Pain 8 -> 2 tabs paracetamol given", "Pain 2."),
        ("HR 88->110 (after bolus)", "HR 110."),
        ("HR 88->110.Given", "HR 110."),
        ("HR 88->110 -x", "HR 110."),
    ):
        assert _kinds(_check(note, text, [note])) == [MismatchKind.VALUE], note


def _flagged_on(note: str, text: str, quotes: list[str], word: str) -> None:
    """Assert the line is flagged by one value finding, on `word`, that offers no note text."""
    line = _check(note, text, quotes)
    assert line.status is LineStatus.NUMBER_MISMATCH, (note, text)
    [mismatch] = line.number_mismatches
    assert mismatch.kind is MismatchKind.VALUE
    assert mismatch.draft_text == word
    assert (mismatch.note_text, mismatch.note_span) == (None, None)


def test_frequency_belongs_to_its_own_drug() -> None:
    note = "MTX 15 mg weekly, folic acid 1 mg daily"
    for quotes in ([note], ["MTX 15 mg weekly", "folic acid 1 mg daily"]):
        _flagged_on(note, "MTX 15 mg daily.", quotes, "daily")
        _flagged_on(note, "Folic acid 1 mg weekly.", quotes, "weekly")
        for text in ("Folic acid 1 mg daily.", "MTX 15 mg weekly.", f"{note}."):
            assert _check(note, text, quotes).status is LineStatus.SOURCE_FOUND, text
    note = "MTX 15 mg weekly and folic acid 1 mg daily"
    _flagged_on(note, "MTX 15 mg daily.", [note], "daily")
    assert _check(note, "Folic acid 1 mg daily.", [note]).status is LineStatus.SOURCE_FOUND
    note = "daily folic acid 1 mg; weekly MTX 15 mg"
    _flagged_on(note, "Folic acid 1 mg weekly.", [note], "weekly")
    assert _check(note, "Folic acid 1 mg daily.", [note]).status is LineStatus.SOURCE_FOUND
    assert _check(note, "MTX 15 mg weekly.", [note]).status is LineStatus.SOURCE_FOUND
    note = "metformin 500 mg twice a day, MTX 15 mg weekly"
    assert _check(note, "Metformin 500 mg twice a day.", [note]).status is LineStatus.SOURCE_FOUND
    _flagged_on(note, "MTX 15 mg twice a day.", [note], "twice a day")
    note = "paracetamol 500 mg 2 times a day"
    line = _check(note, "Paracetamol 500 mg 2 times a day.", [note])
    assert line.status is LineStatus.SOURCE_FOUND
    line = _check("MTX 15 mg weekly", "Given weekly.", ["MTX 15 mg weekly"], own=True)
    assert line.status is LineStatus.SUMMARY
    assert line.number_mismatches == []
    note = "MTX 15 mg weekly, folic acid 1 mg daily"
    _flagged_on(note, "MTX 15 mg daily.", ["MTX 15 mg", "folic acid 1 mg daily"], "daily")


def test_a_thousands_comma_or_decimal_point_is_no_clause_end() -> None:
    note = "Heparin 5,000 units SC q8h, enoxaparin 40 mg daily"
    _flagged_on(note, "Heparin 5,000 units daily.", [note], "daily")
    note = "NS 1,000 mL over 8 hrs BID, D5W 500 mL daily"
    _flagged_on(note, "NS 1,000 mL daily.", [note], "daily")
    note = "Heparin 5,000 units TID"
    assert _check(note, "Heparin 5000 units TID.", [note]).status is LineStatus.SOURCE_FOUND
    note = "MTX 2.5 mg weekly, folic acid 1 mg daily"
    _flagged_on(note, "MTX 2.5 mg daily.", [note], "daily")


def test_a_line_frequency_cut_off_from_its_dose_still_has_an_owner() -> None:
    note = "MTX 15 mg weekly, folic acid 1 mg daily"
    for text in ("MTX 15 mg PO, daily.", "MTX 15 mg; daily.", "MTX 15 mg PO. Given daily."):
        _flagged_on(note, text, [note], "daily")
    note = "Furosemide 40 mg IV BID, KCl 20 mEq daily"
    _flagged_on(note, "Furosemide 40 mg IV, daily.", [note], "daily")
    note = "MTX 15 mg PO daily"
    assert _check(note, "MTX 15 mg PO, daily.", [note]).status is LineStatus.SOURCE_FOUND
    line = _check("MTX 15 mg weekly", "Given weekly.", ["MTX 15 mg weekly"], own=True)
    assert line.status is LineStatus.SUMMARY


def test_a_line_copied_from_the_note_keeps_a_frequency_cut_off_from_its_dose() -> None:
    for note in (
        "BP 90/60, HR 110, VS monitored hourly",
        "HR 88. Repositioned every shift",
        "Insulin 4 units SC given, STAT",
        "T 38.5 C, paracetamol given PRN",
        "Given paracetamol 500mg/tab, 1 tab PO, PRN for fever",
        "MTX 15 mg PO, daily",
        "Furosemide 40 mg IV; BID",
    ):
        assert _check(note, note, [note]).status is LineStatus.SOURCE_FOUND, note
        assert _check(note, f"{note}.", [note]).status is LineStatus.SOURCE_FOUND, note
    note = "MTX 15 mg PO daily"
    assert _check(note, "MTX 15 mg PO, daily.", [note]).status is LineStatus.SOURCE_FOUND
    # A reordered line is not a copy: its number now sits on the other side of the frequency.
    note = "BP 90/60, HR 110, VS monitored hourly"
    line = _check(note, "VS monitored hourly, HR 110.", [note], own=True)
    assert line.status is LineStatus.NUMBER_MISMATCH


def test_a_dose_less_drug_never_lends_its_frequency_to_another_dose() -> None:
    note = "MTX 15 mg weekly, folic acid daily"
    for text in ("MTX 15 mg daily.", "MTX 15 mg, daily."):
        _flagged_on(note, text, [note], "daily")
    note = "MTX 15 mg weekly, folic acid 1 mg PO, daily"
    _flagged_on(note, "MTX 15 mg, daily.", [note], "daily")
    note = "MTX 15 mg weekly, folic acid 1 mg daily"
    _flagged_on(note, "MTX 15 mg PO, daily.", [note], "daily")


def test_a_drug_without_a_dose_before_a_bare_frequency_is_not_a_copy() -> None:
    for note, text, quotes, frequency in (
        ("MTX 15 mg weekly, folic acid PO, daily", "MTX 15 mg, daily.", None, "daily"),
        ("MTX 15 mg weekly, folic acid PO, daily", "MTX 15 mg PO, daily.", None, "daily"),
        (
            "MTX 15 mg weekly, folic acid PO, daily",
            "MTX 15 mg, daily.",
            ["MTX 15 mg weekly", "folic acid PO, daily"],
            "daily",
        ),
        ("MTX 15 mg weekly. Folic acid PO, daily", "MTX 15 mg PO, daily.", None, "daily"),
        ("MTX 15 mg weekly, folic acid, daily", "MTX 15 mg, daily.", None, "daily"),
        ("Furosemide 40 mg IV given. KCl PO, BID", "Furosemide 40 mg IV, BID.", None, "BID"),
        (
            "Heparin 5,000 units SC q8h. Folic acid PO, daily",
            "Heparin 5,000 units SC, daily.",
            None,
            "daily",
        ),
        ("Folic acid PO, daily, MTX 15 mg weekly", "MTX 15 mg, daily.", None, "daily"),
        ("MTX 15 mg PO. Folic acid PO. Given daily", "MTX 15 mg PO. Given daily.", None, "daily"),
    ):
        _flagged_on(note, text, quotes or [note], frequency)


def _unit_findings(line: DraftLine) -> list[tuple[str, str | None]]:
    return [
        (m.draft_text, m.note_text) for m in line.number_mismatches if m.kind is MismatchKind.UNIT
    ]


def test_unitless_number_against_a_dose_or_volume_is_flagged() -> None:
    for note, text, expected in (
        ("IVF 1 L", "IVF 1.", ("1", "1 L")),
        ("MTX 15 mg weekly", "MTX 15 a day.", ("15", "15 mg")),
        ("PO intake 8 oz", "PO intake 8.", ("8", "8 oz")),
        ("heparin 1000 units/hr", "Heparin 1000/hr.", ("1000/hr", "1000 units/hr")),
        ("IVF 100 mL/hr", "IVF 100.", ("100", "100 mL/hr")),
        ("D5W 1 L @ 100 mL/hr", "IVF 1.", ("1", "1 L")),
    ):
        line = _check(note, text, [note])
        assert line.status is LineStatus.NUMBER_MISMATCH, (note, text)
        assert _unit_findings(line) == [expected], (note, text)
    for note_text, text in (("IVF 1 L", "IVF 1."), ("heparin 1000 units/hr", "Heparin 1000/hr.")):
        line = _check(note_text, text, [note_text])
        [finding] = line.number_mismatches
        assert finding.note_text is not None
        fixed_text = (
            text[: finding.draft_span.start] + finding.note_text + text[finding.draft_span.end :]
        )
        fixed = recheck_line(line, fixed_text, prepare(note_text), PH)
        assert fixed.status is LineStatus.SOURCE_FOUND, fixed_text
    for note_text, text in (
        ("UO 200 mL", "UO 200."),
        ("IVF 100 mL/hr", "IVF 100/hr."),
        ("UO 200", "UO 200."),
        ("T 37.8 C", "T 37.8."),
        ("HR 88 bpm", "HR 88."),
        ("Wt 60 kg", "Wt 60."),
        ("BP 120/80 mmHg", "BP 120/80."),
        ("pain 6/10", "Pain 6/10."),
    ):
        assert _check(note_text, text, [note_text]).status is LineStatus.SOURCE_FOUND, text


def test_tab_count_against_a_dose_is_flagged() -> None:
    line = _check("paracetamol 2 mg", "Paracetamol 2 tabs.", ["paracetamol 2 mg"])
    assert line.status is LineStatus.NUMBER_MISMATCH
    assert _unit_findings(line) == [("2 tabs", "2 mg")]
    note = "paracetamol 2 tabs given"
    for text, status in (
        ("Paracetamol 2 tabs.", LineStatus.SOURCE_FOUND),
        ("Paracetamol 2 tablets.", LineStatus.SOURCE_FOUND),
        ("Paracetamol 2 caps.", LineStatus.NUMBER_MISMATCH),
        ("Paracetamol 2.", LineStatus.NUMBER_MISMATCH),
    ):
        assert _check(note, text, [note]).status is status, text
    assert _unit_findings(_check(note, "Paracetamol 2 caps.", [note])) == [("2 caps", "2 tabs")]
    assert _unit_findings(_check(note, "Paracetamol 2.", [note])) == [("2", "2 tabs")]
    line = _check("MTX 6 tabs weekly", "MTX 6 tabs a day.", ["MTX 6 tabs weekly"])
    assert line.status is LineStatus.NUMBER_MISMATCH
    assert [(m.kind, m.draft_text) for m in line.number_mismatches] == [
        (MismatchKind.VALUE, "a day")
    ]
    note = "salbutamol 2 puffs"
    assert _check(note, "Salbutamol 2 puffs.", [note]).status is LineStatus.SOURCE_FOUND
    assert _check(note, "Salbutamol 2 mg.", [note]).status is LineStatus.NUMBER_MISMATCH
    note = "paracetamol 2 given"
    assert _check(note, "Paracetamol 2 tabs given.", [note]).status is LineStatus.NUMBER_MISMATCH


def test_labs_and_concentrations_exempt() -> None:
    for note, text in (
        ("K 3.5 mmol/L", "K 3.5."),
        ("Hgb 12 g/dL", "Hgb 12."),
        ("CBG 120 mg/dL", "CBG 120."),
        ("Na 135 mEq/L", "Na 135."),
        ("K 3.5", "K 3.5."),
    ):
        assert _check(note, text, [note]).status is LineStatus.SOURCE_FOUND, text
    line = _check("Hgb 12 g/dL", "Hgb 12 g.", ["Hgb 12 g/dL"])
    assert line.status is LineStatus.NUMBER_MISMATCH


def test_a_count_unit_is_a_dose_never_a_setting() -> None:
    for note, text in (
        ("paracetamol 1 tab, ibuprofen 2 tabs", "Paracetamol at 2 tabs."),
        ("salbutamol 2 puffs q4h, budesonide 4 puffs BID", "Salbutamol at 4 puffs q4h."),
        ("paracetamol at 1 tab, ibuprofen at 2 tabs", "Paracetamol 2 tabs."),
        ("paracetamol 1 tab, ibuprofen 2 tabs", "Paracetamol x2tabs."),
        ("HR 88, paracetamol 2 tabs", "HR at 2 tabs."),
    ):
        line = _check(note, text, [note])
        assert line.status is LineStatus.NUMBER_MISMATCH, (note, text)
    for note, text in (
        ("paracetamol at 2 tabs", "Paracetamol at 2 tabs."),
        ("paracetamol x2tabs", "Paracetamol x2tabs."),
    ):
        assert _check(note, text, [note]).status is LineStatus.SOURCE_FOUND, (note, text)


def test_gas_name_digit_is_not_a_number() -> None:
    line = _check("paracetamol SpO2 95%", "Paracetamol 2 tabs given.", ["paracetamol SpO2 95%"])
    assert line.status is LineStatus.NUMBER_MISMATCH
    assert _kinds(line) == [MismatchKind.VALUE]
    assert line.number_mismatches[0].draft_text == "2"
    for note, text in (("O2 2L", "UO 2."), ("SpO2 94% on O2 2L", "UO 2.")):
        assert _check(note, text, [note]).status is LineStatus.NUMBER_MISMATCH, (note, text)
    for note, text in (
        ("SpO2 95%", "SpO2 95%."),
        ("SpO2 95% on O2 2L", "SpO2 95% on O2 2 L."),
        ("FiO2 40%", "FiO2 40%."),
    ):
        assert _check(note, text, [note]).status is LineStatus.SOURCE_FOUND, (note, text)
    line = _check("O2 sat 95%", "SpO2 95%.", ["O2 sat 95%"])
    assert line.status is LineStatus.NUMBER_MISMATCH
    assert _kinds(line) == [MismatchKind.VALUE]
    assert line.number_mismatches[0].draft_text == "SpO2"


def test_a_decimal_point_right_after_a_gas_name_digit_is_a_decimal() -> None:
    for note, text in (
        ("O2.5L", "O2 5 L."),
        ("on O2.5 lpm", "On O2 5 lpm."),
        ("O2.5L NC", "On 5 L O2."),
        ("FiO2.4", "FiO2 4."),
        ("FiO2.40", "FiO2 40%."),
    ):
        assert _check(note, text, [note]).status is LineStatus.NUMBER_MISMATCH, (note, text)
    assert _check("O2.5L", "O2 0.5 L.", ["O2.5L"]).status is LineStatus.SOURCE_FOUND


def test_a_gas_name_that_measures_something_is_a_measure_of_its_own() -> None:
    for note, text in (
        ("O2 5L", "UO 5 L."),
        ("FiO2 40%, O2 2L", "UO 40."),
        ("O2 2L, FiO2 40%", "Output 40 mL."),
        ("PaO2/FiO2 300; O2 2L SpO2 95", "UO 300."),
        ("pO2 95", "UO 2."),
        ("HR 120 -> 94 O2 2L", "HR 94."),
    ):
        assert _check(note, text, [note]).status is LineStatus.NUMBER_MISMATCH, (note, text)
    for note, text in (
        ("O2 2L", "O2 2 L."),
        ("SpO2 95% on O2 2L", "SpO2 95% on O2 2 L."),
        ("FiO2 40%", "FiO2 40%."),
        ("HR 120 -> 94 SpO2 98%", "HR 94."),
        ("HR 88->110 O2 sat 95", "HR 110."),
        ("spo2 95", "SpO2 95%."),
    ):
        assert _check(note, text, [note]).status is LineStatus.SOURCE_FOUND, (note, text)
    note = "sats 95 on O2, HR 88"
    assert _check(note, "O2 sat 95.", [note]).status is LineStatus.SOURCE_FOUND
    assert _check(note, "O2 sat 88.", [note]).status is LineStatus.NUMBER_MISMATCH


def test_a_gas_word_outside_the_found_quotes_is_flagged() -> None:
    # The quote holds both numbers but not the word "SpO2", so only the word is flagged.
    _flagged_on("SpO2 95%, HR 88", "SpO2 95%, HR 88.", ["95%, HR 88"], "SpO2")


def test_comparator_words_are_read() -> None:
    for word in (
        "above",
        "over",
        "below",
        "under",
        "greater than",
        "less than",
        "more than",
        "at least",
    ):
        note = f"HR {word} 100"
        line = _check(note, "HR 100.", [note])
        assert line.status is LineStatus.NUMBER_MISMATCH, word
        [mismatch] = line.number_mismatches
        assert mismatch.kind is MismatchKind.VALUE, word
        assert mismatch.draft_text == "100", word
        assert mismatch.note_text == f"{word} 100", word
    faithful = [
        ("HR above 100", "HR >100."),
        ("HR >100", "HR above 100."),
        ("HR above 100", "HR above 100."),
        ("HR over 100", "HR above 100."),
        ("HR at least 100", "HR ≥100."),
        ("HR no more than 100", "HR ≤100."),
        ("HR no more than 100", "HR at most 100."),
        ("BP 120 over 80", "BP 120 over 80."),
        ("BP 120 over 80", "Diastolic 80."),
    ]
    for note, text in faithful:
        assert _check(note, text, [note]).status is LineStatus.SOURCE_FOUND, (note, text)
    flagged = [
        ("HR above 100", "HR below 100."),
        ("HR at least 100", "HR >100."),
        ("HR no more than 100", "HR >100."),
        ("HR above 100", "Temp 100."),
    ]
    for note, text in flagged:
        assert _check(note, text, [note]).status is LineStatus.NUMBER_MISMATCH, (note, text)


def test_lost_comparator_offers_no_one_click_value() -> None:
    for note in ("HR >100 at rest, 100 walking", "HR above 100 at rest, 100 walking"):
        line = _check(note, "HR 100.", [note])
        assert line.number_mismatches, note
        assert all(m.note_text is None for m in line.number_mismatches), note


def test_value_note_side_keeps_its_comparator() -> None:
    for note, typed in (("HR >100, RR 20", ">100"), ("HR above 100, RR 20", "above 100")):
        line = _check(note, "HR 20.", [note])
        [mismatch] = line.number_mismatches
        assert mismatch.kind is MismatchKind.VALUE, note
        assert mismatch.draft_text == "20", note
        assert mismatch.note_text == typed, note
        start = note.index(typed)
        assert mismatch.note_span == Span(start=start, end=start + len(typed)), note
        assert mismatch.draft_span is not None
        text = line.text
        fixed = text[: mismatch.draft_span.start] + typed + text[mismatch.draft_span.end :]
        assert recheck_line(line, fixed, prepare(note), PH).status is LineStatus.SOURCE_FOUND, note


def test_comparator_words_are_read_in_any_case() -> None:
    flagged = [
        ("HR No more than 100", "HR >100."),
        ("HR Not above 100", "HR >100."),
        ("Temp Not above 38", "Temp >38."),
        ("Fluid restriction No more than 1500 mL", "Fluid restriction >1500 mL."),
        ("HR >100", "HR Not above 100."),
        ("HR Above 100", "HR 100."),
        ("HR ABOVE 100", "HR 100."),
        ("HR Over 100", "HR 100."),
        ("HR AT LEAST 100", "HR 100."),
        ("HR AT LEAST 100", "HR >100."),
        ("HR Above 100", "HR below 100."),
    ]
    for note, text in flagged:
        line = _check(note, text, [note])
        assert line.status is LineStatus.NUMBER_MISMATCH, (note, text)
    faithful = [
        ("HR No more than 100", "HR ≤100."),
        ("HR Not above 100", "HR at most 100."),
        ("HR ABOVE 100", "HR >100."),
        ("HR >100", "HR Above 100."),
        ("HR AT LEAST 100", "HR ≥100."),
        ("HR 88 -> Above 100", "HR >100."),
    ]
    for note, text in faithful:
        assert _check(note, text, [note]).status is LineStatus.SOURCE_FOUND, (note, text)


def test_every_comparator_word_form_matches_its_symbol_only() -> None:
    forms = [
        ("at most", "≤"),
        ("greater than or equal to", "≥"),
        ("less than or equal to", "≤"),
        ("not below", "≥"),
        ("no less than", "≥"),
        ("not at least", "<"),
        ("not at most", ">"),
    ]
    for word, symbol in forms:
        note = f"HR {word} 100"
        assert _check(note, f"HR {symbol}100.", [note]).status is LineStatus.SOURCE_FOUND, word
        assert _check(note, "HR 100.", [note]).status is LineStatus.NUMBER_MISMATCH, word


def test_a_value_findings_one_click_does_not_double_a_comparator() -> None:
    cases = [
        ("HR >100, RR 20", "HR <20.", "<20", ">100", "HR >100."),
        ("HR >100, RR >20", "HR >20.", ">20", ">100", "HR >100."),
        ("HR above 100, RR 20", "HR below 20.", "below 20", "above 100", "HR above 100."),
        ("HR >100, RR 20", "HR above 20.", "above 20", ">100", "HR >100."),
    ]
    for note, text, drafted, offered, fixed in cases:
        line = _check(note, text, [note])
        [mismatch] = line.number_mismatches
        assert (mismatch.draft_text, mismatch.note_text) == (drafted, offered), (note, text)
        start = text.index(drafted)
        assert mismatch.draft_span == Span(start=start, end=start + len(drafted)), (note, text)
        after = text[: mismatch.draft_span.start] + offered + text[mismatch.draft_span.end :]
        assert after == fixed, (note, text)
        assert recheck_line(line, after, prepare(note), PH).status is LineStatus.SOURCE_FOUND


def test_only_over_right_after_a_number_or_its_unit_is_no_comparator() -> None:
    flagged = [
        ("T 37.8 HR above 100 RR 22", "HR 100."),
        ("RR 20 HR above 100", "HR 100."),
        ("BP 90/60 HR above 120", "HR 120."),
        ("HR 88 SBP below 90", "SBP 90."),
        ("Temp 38 HR no more than 100", "HR >100."),
    ]
    for note, text in flagged:
        assert _check(note, text, [note]).status is LineStatus.NUMBER_MISMATCH, (note, text)
    faithful = [
        ("T 37.8 HR above 100 RR 22", "HR above 100."),
        ("BP 120 over 80", "BP 120 over 80."),
        ("BP 120 over 80", "Diastolic 80."),
        ("D5LR 1 L over 8 hrs", "D5LR 1 L over 8 hrs."),
        ("NS 500 mL over 30 min", "NS 500 mL over 30 min."),
    ]
    for note, text in faithful:
        assert _check(note, text, [note]).status is LineStatus.SOURCE_FOUND, (note, text)


def test_a_comparator_word_after_an_arrow_is_not_the_numbers_label() -> None:
    note = "HR 88 -> above 100"
    assert _check(note, "HR above 100.", [note]).status is LineStatus.SOURCE_FOUND
    assert _check(note, "HR >100.", [note]).status is LineStatus.SOURCE_FOUND
    assert _check(note, "HR 100.", [note]).status is LineStatus.NUMBER_MISMATCH
    note = "HR 88 -> at least 100"
    assert _check(note, "HR ≥100.", [note]).status is LineStatus.SOURCE_FOUND


def test_ounce_spellings_keep_their_unit() -> None:
    for written in ("8 ozs", "8 fl ounces", "8 fl ounce", "8 fluid ounces", "8 fl. oz", "8 fl\noz"):
        note = f"PO intake {written}"
        drafted = _check(note, "PO intake 8 mL.", [note])
        assert drafted.status is LineStatus.NUMBER_MISMATCH, written
        [mismatch] = drafted.number_mismatches
        assert (mismatch.kind, mismatch.note_text) == (MismatchKind.UNIT, written), written
        assert _check(note, "PO intake 8 oz.", [note]).status is LineStatus.SOURCE_FOUND, written
        assert _check(note, "PO intake 8.", [note]).status is LineStatus.NUMBER_MISMATCH, written


def test_respiration_label_forms_pair_with_rr() -> None:
    note = "HR 88 RR 20"
    for spelled in ("Respiration rate", "Resps", "Respiration", "Respirations"):
        drafted = _check(note, f"{spelled} 88.", [note])
        assert drafted.status is LineStatus.NUMBER_MISMATCH, spelled
        [mismatch] = drafted.number_mismatches
        assert (mismatch.kind, mismatch.note_text) == (MismatchKind.VALUE, "20"), spelled
    for spelled in ("Respiration rate", "Resps"):
        assert _check(note, f"{spelled} 20.", [note]).status is LineStatus.SOURCE_FOUND, spelled


def test_equals_less_than_comparator_is_read() -> None:
    note = "HR =<100"
    drafted = _check(note, "HR 100.", [note])
    assert drafted.status is LineStatus.NUMBER_MISMATCH
    [mismatch] = drafted.number_mismatches
    assert mismatch.note_text == "=<100"
    for faithful in ("HR <=100.", "HR ≤100.", "HR =<100."):
        assert _check(note, faithful, [note]).status is LineStatus.SOURCE_FOUND, faithful
    assert _check(note, "HR <100.", [note]).status is LineStatus.NUMBER_MISMATCH
    # The comparator agrees, so only the swap of measures flags these.
    for swapped in ("Temp ≤100.", "Temp =<100."):
        assert _check(note, swapped, [note]).status is LineStatus.NUMBER_MISMATCH, swapped


def test_more_frequency_forms() -> None:
    for text in (
        "MTX 15 mg q day.",
        "MTX 15 mg x2 daily.",
        "MTX 15 mg once/day.",
        "MTX 15 mg 2x/d.",
        "MTX 15 mg every second day.",
        "MTX 15 mg every morning.",
    ):
        note = "MTX 15 mg weekly"
        assert _check(note, text, [note]).status is LineStatus.NUMBER_MISMATCH, text
    for note, text in (
        ("MTX 15 mg every other day", "MTX 15 mg every second day."),
        ("metformin 500 mg 2x daily", "Metformin 500 mg x2 daily."),
        ("MTX 15 mg 1x/wk", "MTX 15 mg weekly."),
    ):
        assert _check(note, text, [note]).status is LineStatus.SOURCE_FOUND, (note, text)
    for note, text in (
        ("metformin 500 mg x2 daily", "Metformin 500 mg daily."),
        ("metformin 500 mg daily", "Metformin 500 mg every morning."),
    ):
        assert _check(note, text, [note]).status is LineStatus.NUMBER_MISMATCH, (note, text)


def test_a_day_before_breakfast_is_a_frequency() -> None:
    note = "metformin 500 mg weekly"
    line = _check(note, "Metformin 500 mg a day before breakfast.", [note])
    assert line.status is LineStatus.NUMBER_MISMATCH


def test_now_then_later_carry_a_label() -> None:
    for note, text in (
        ("HR 88, now 110", "RR 110."),
        ("HR 88 then 110", "RR 110."),
        ("HR 88 NOW 110", "RR 110."),
        ("HR 88, later 110", "RR 110."),
        ("T 37.8, now 38.5", "HR 38.5."),
        # Not written alike (a unit after one, nothing after the other): no label is taken.
        ("HR 88, now 2 tabs", "HR 2."),
    ):
        status = _check(note, text, [note]).status
        assert status is LineStatus.NUMBER_MISMATCH, (note, text)
    for note, text in (
        ("HR 88, now 110", "HR 110."),
        ("HR 88 now 110", "HR 110."),
        ("HR 88, then 110", "HR 88."),
    ):
        assert _check(note, text, [note]).status is LineStatus.SOURCE_FOUND, (note, text)


def test_a_volume_unit_does_not_stop_the_next_reading_after_an_intake_output_or_glucose_label() -> (
    None
):
    for note, text in (
        ("BP 140/90 -> 120/80 UO 200 mL", "BP 120/80."),
        ("HR 88->110 CBG 120 mg/dL", "HR 110."),
        ("T 38.5 -> 37.8 UO 200 mL", "T 37.8."),
        ("HR 88 -> 110 intake 500 mL", "HR 110."),
    ):
        assert _check(note, text, [note]).status is LineStatus.SOURCE_FOUND, (note, text)
    for note, text in (("HR 120 -> 94 sat 2L", "HR 94."), ("HR 120 -> 94 O 2L", "HR 94.")):
        assert _check(note, text, [note]).status is LineStatus.NUMBER_MISMATCH, (note, text)


def test_a_trend_word_between_a_label_and_its_number_is_read_past() -> None:
    for note, text in (
        ("HR 88, now 110", "RR now 88."),
        ("T 37.8, now 38.5 RR 22", "BP now 22."),
        ("Pt now 2 days post op. HR 88, RR 110", "HR now 110."),
        ("T 38.5, paracetamol given, now 37.8, HR 110", "T now 110."),
        ("HR then 88, RR 110", "HR then 110."),
        ("HR 88, now 110", "RR now 110."),
        ("pt now 2 days post op, HR 88, RR 110", "HR now 110."),
    ):
        status = _check(note, text, [note]).status
        assert status is LineStatus.NUMBER_MISMATCH, (note, text)
    assert _check("HR 88, now 110", "HR now 110.", ["HR 88, now 110"]).status is (
        LineStatus.SOURCE_FOUND
    )
    note = "HR 88, now 110, RR 22"
    line = _check(note, "RR now 110.", [note])
    [mismatch] = line.number_mismatches
    assert (mismatch.note_text, mismatch.draft_span) == ("22", Span(start=7, end=10))
    fixed = line.text[: mismatch.draft_span.start] + "22" + line.text[mismatch.draft_span.end :]
    assert recheck_line(line, fixed, prepare(note), PH).status is LineStatus.SOURCE_FOUND


def test_a_line_arrow_takes_the_label_of_a_note_number_with_none() -> None:
    note = "HR 88 at rest, 110 walking"
    line = _check(note, "HR 88 -> 110.", [note])
    [mismatch] = [m for m in line.number_mismatches if m.draft_text == "110"]
    assert (mismatch.kind, mismatch.note_text) == (MismatchKind.VALUE, None)
    assert _check("HR 88, later 110", "HR 88 -> 110.", ["HR 88, later 110"]).status is (
        LineStatus.SOURCE_FOUND
    )


def test_a_unit_before_a_trend_word_is_no_label_for_the_next_number() -> None:
    for note, text in (
        ("HR 88 bpm then 110 bpm", "RR 110 bpm."),
        ("UO 200 mL then 50 mL, RR 22", "HR 50 mL."),
        ("Wt 60 kg later 58 kg, RR 22", "T 58 kg."),
        ("T 38.5 C then 37.8 C, HR 110", "RR 37.8 C."),
    ):
        status = _check(note, text, [note]).status
        assert status is LineStatus.NUMBER_MISMATCH, (note, text)
    for note, text in (
        ("HR 88 bpm then 110 bpm", "HR 110 bpm."),
        ("UO 200 mL then 50 mL, RR 22", "UO 50 mL."),
        ("Wt 60 kg later 58 kg, RR 22", "Wt 58 kg."),
        ("T 38.5 C then 37.8 C, HR 110", "T 37.8 C."),
    ):
        assert _check(note, text, [note]).status is LineStatus.SOURCE_FOUND, (note, text)


def test_note_frequency_read_under_a_quote() -> None:
    # A quote that stops inside a note's frequency still gives it whole.
    line = _check("MTX 15 mg once weekly", "MTX 15 mg once weekly.", ["MTX 15 mg once"])
    assert line.status is LineStatus.SOURCE_FOUND
    line = _check("MTX 15 mg twice a week", "MTX 15 mg twice a day.", ["MTX 15 mg twice"])
    assert line.status is LineStatus.NUMBER_MISMATCH
    assert [m.draft_text for m in line.number_mismatches] == ["twice a day"]
    # No quote overlaps the note's frequency: it is not quoted.
    line = _check("MTX 15 mg weekly", "MTX 15 mg weekly.", ["MTX 15 mg"])
    assert line.status is LineStatus.NUMBER_MISMATCH
    assert [m.draft_text for m in line.number_mismatches] == ["weekly"]
    # Quotes that stop short of a note's "twice daily" do not give a line's bare "daily".
    line = _check("MTX 15 mg twice daily", "MTX 15 mg daily.", ["MTX 15 mg", "daily"])
    assert line.status is LineStatus.NUMBER_MISMATCH
    # A note's count-less "a day" is still never read as a frequency.
    note = "MTX 15 mg weekly, last dose 15 mg a day ago"
    assert _check(note, "MTX 15 mg daily.", [note]).status is LineStatus.NUMBER_MISMATCH


def test_a_note_frequency_never_runs_across_a_line_break() -> None:
    # A quote that stops at "given once" does not take "Daily" from the next note line.
    rows = [
        (
            "Furosemide 40 mg IV given once\nDaily weights ordered",
            "Furosemide 40 mg IV daily.",
            ["Furosemide 40 mg IV given once"],
        ),
        (
            "Heparin 5000 units SC given twice\nDaily weight 60 kg",
            "Heparin 5000 units SC twice daily.",
            ["Heparin 5000 units SC given twice"],
        ),
        (
            "Ondansetron 4 mg IV given once\nWeekly labs drawn",
            "Ondansetron 4 mg IV once weekly.",
            ["Ondansetron 4 mg IV given once"],
        ),
        (
            "Paracetamol 1 g PO given twice\nA day later afebrile",
            "Paracetamol 1 g PO twice a day.",
            ["Paracetamol 1 g PO given twice"],
        ),
        (
            "Paracetamol 1 g PO given twice\r\nA day later afebrile",
            "Paracetamol 1 g PO twice a day.",
            ["Paracetamol 1 g PO given twice"],
        ),
    ]
    for note, text, quotes in rows:
        assert _check(note, text, quotes).status is LineStatus.NUMBER_MISMATCH, note
    # The next note line's own frequency is still read as that line's, when quoted.
    note = "Heparin 5000 units SC given twice\nDaily weight 60 kg"
    line = _check(note, "Daily weight 60 kg.", ["Daily weight 60 kg"])
    assert line.status is LineStatus.SOURCE_FOUND


def test_a_quote_holding_both_halves_of_a_wrapped_frequency_gives_none() -> None:
    # A quote with both halves of "twice\ndaily" gives no frequency, so a numberless line fails.
    for note in ("MTX 15 mg twice\ndaily", "MTX 15 mg twice\r\ndaily", "MTX 15 mg x2\ndaily"):
        line = _check(note, "Given daily.", [note])
        assert line.status is LineStatus.NUMBER_MISMATCH, note
    note = "MTX 15 mg three times\ndaily"
    assert _check(note, "Given daily.", [note]).status is LineStatus.NUMBER_MISMATCH


def test_a_trend_word_carries_only_a_label_of_the_measures_table() -> None:
    # A drug's name is no label a trend word carries: the 400 is the next drug's dose.
    for trend in (" then", ", then", " now", ", now", " later", ", later"):
        note = f"paracetamol 500 mg{trend} 400 mg ibuprofen"
        line = _check(note, "Paracetamol 400 mg.", [note])
        assert line.status is LineStatus.NUMBER_MISMATCH, note
        [mismatch] = line.number_mismatches
        assert (mismatch.kind, mismatch.draft_text) == (MismatchKind.VALUE, "400"), note
    for note, text in (
        ("HR 88, now 110", "HR 110."),
        ("UO 200 mL then 50 mL", "UO 50."),
        ("UO 200 mL then 50 mL", "UO 50 mL."),
        ("Pain 8/10 -> 2/10", "Pain 2/10."),
    ):
        assert _check(note, text, [note]).status is LineStatus.SOURCE_FOUND, (note, text)
    line = _check("HR 88, now 110", "RR 110.", ["HR 88, now 110"])
    assert line.status is LineStatus.NUMBER_MISMATCH
    # An arrow carries any label, but a trend word not one outside the table: "Pain 2/10." is
    # flagged for a trend the note writes with "now".
    note = "Pain 8/10, now 2/10"
    [mismatch] = _check(note, "Pain 2/10.", [note]).number_mismatches
    assert (mismatch.kind, mismatch.draft_text) == (MismatchKind.VALUE, "2/10")


def test_two_joining_words_between_a_label_and_its_number_are_read_past() -> None:
    note = "HR 88, RR 22"
    for text in ("HR is now 22.", "HR now is 22."):
        [mismatch] = _check(note, text, [note]).number_mismatches
        assert (mismatch.kind, mismatch.draft_text, mismatch.note_text) == (
            MismatchKind.VALUE,
            "22",
            "88",
        ), text
    assert _check(note, "RR is now 22.", [note]).status is LineStatus.SOURCE_FOUND
    note = "HR is now 110"
    assert _check(note, "HR 110.", [note]).status is LineStatus.SOURCE_FOUND
    assert _check(note, "RR 110.", [note]).status is LineStatus.NUMBER_MISMATCH


def test_a_one_click_fix_replaces_an_over_that_is_no_comparator() -> None:
    for note, text, drafted, offered, fixed in (
        (
            "NS 1 L in more than 8 hrs",
            "NS 1 L over 8 hrs.",
            "over 8",
            "more than 8",
            "NS 1 L more than 8 hrs.",
        ),
        ("BP 120 above 80", "BP 120 over 80.", "over 80", "above 80", "BP 120 above 80."),
    ):
        line = _check(note, text, [note])
        [mismatch] = line.number_mismatches
        assert (mismatch.kind, mismatch.draft_text, mismatch.note_text) == (
            MismatchKind.VALUE,
            drafted,
            offered,
        ), note
        assert mismatch.draft_span is not None
        after = text[: mismatch.draft_span.start] + offered + text[mismatch.draft_span.end :]
        assert after == fixed, note
        rechecked = recheck_line(line, after, prepare(note), PH)
        assert rechecked.status is LineStatus.SOURCE_FOUND, note
        assert rechecked.number_mismatches == [], note


def test_an_equals_less_than_glued_to_a_dash_equals_or_comparator_is_no_comparator() -> None:
    for note in ("HR -=<100", "HR ==<100", "HR >=<100"):
        line = _check(note, "Temp ≤100.", [note])
        assert line.status is LineStatus.NUMBER_MISMATCH, note
        [mismatch] = line.number_mismatches
        assert (mismatch.kind, mismatch.draft_text) == (MismatchKind.VALUE, "≤100"), note


def test_a_count_inside_a_line_frequency_is_no_dose_to_check_for_a_unit() -> None:
    note = "folic acid 2 mg PO twice daily"
    for text in (
        "Folic acid 2 mg 2 times a day.",
        "Folic acid 2 mg 2x/d.",
        "Folic acid 2 mg x2/day.",
    ):
        line = _check(note, text, [note])
        assert line.status is LineStatus.SOURCE_FOUND, text
        assert line.number_mismatches == [], text
    line = _check("MTX 1 tab weekly", "Given 1x/wk.", ["MTX 1 tab weekly"])
    assert line.status is LineStatus.SOURCE_FOUND
    # The frequency is still checked by meaning, and a dose with no unit still by its unit.
    note = "folic acid 2 mg PO weekly"
    _flagged_on(note, "Folic acid 2 mg 2 times a day.", [note], "2 times a day")
    note = "MTX 15 mg weekly"
    [mismatch] = _check(note, "MTX 15 a day.", [note]).number_mismatches
    assert (mismatch.kind, mismatch.draft_text, mismatch.note_text) == (
        MismatchKind.UNIT,
        "15",
        "15 mg",
    )


def test_a_frequency_quoted_apart_from_its_dose_still_belongs_to_it() -> None:
    note = "MTX 15 mg weekly"
    line = _check(note, "MTX 15 mg weekly.", ["MTX 15 mg", "weekly"])
    assert line.status is LineStatus.SOURCE_FOUND


def test_any_line_break_ends_a_clause() -> None:
    for note in ("MTX 15 mg\ndaily folic acid 1 mg", "MTX 15 mg\rdaily folic acid 1 mg"):
        _flagged_on(note, "MTX 15 mg daily.", [note], "daily")
        line = _check(note, "Folic acid 1 mg daily.", [note])
        assert line.status is LineStatus.SOURCE_FOUND, repr(note)


def test_a_line_that_leaves_out_the_words_before_a_frequency_its_dose_follows_is_no_copy() -> None:
    for note, text, frequency in (
        ("KCl PO, BID; Furosemide 40 mg IV", "BID; Furosemide 40 mg IV.", "BID"),
        ("Folic acid PO, daily, MTX 15 mg weekly", "Daily, MTX 15 mg.", "Daily"),
        ("Ibuprofen PO, PRN, paracetamol 500 mg q6h", "PRN, paracetamol 500 mg q6h.", "PRN"),
        # A partial copy is no copy either, though its drug is the frequency's own.
        ("Pt alert. PRN, Furosemide 2.5 mg IV", "PRN, Furosemide 2.5 mg IV.", "PRN"),
    ):
        _flagged_on(note, text, [note], frequency)
    for note in ("Ibuprofen PO, PRN, paracetamol 500 mg q6h", "KCl PO, BID; Furosemide 40 mg IV"):
        assert _check(note, f"{note}.", [note]).status is LineStatus.SOURCE_FOUND, note


def test_q_and_x_frequencies_take_a_hyphen_like_other_frequency_words() -> None:
    _flagged_on("MTX 15 mg weekly", "MTX 15 mg q-day.", ["MTX 15 mg weekly"], "q-day")
    for note, text in (
        ("MTX 15 mg q-day", "MTX 15 mg daily."),
        ("metformin 500 mg x-2 daily", "Metformin 500 mg 2x daily."),
        ("metformin 500 mg x2 daily", "Metformin 500 mg 2x daily."),
    ):
        assert _check(note, text, [note]).status is LineStatus.SOURCE_FOUND, (note, text)


def test_every_and_two_periods_is_a_frequency_of_its_own() -> None:
    note = "metformin 500 mg every morning"
    text = "Metformin 500 mg every morning and evening."
    _flagged_on(note, text, [note], "every morning and evening")
    note = "metformin 500 mg every morning and evening"
    assert _check(note, text, [note]).status is LineStatus.SOURCE_FOUND


def test_a_medicine_the_note_never_names_is_not_in_your_note() -> None:
    note = "paracetamol 500 mg PO given"
    line = _check(note, "Ibuprofen 500 mg PO given.", ["paracetamol 500 mg PO given"])
    assert (line.status, line.number_mismatches) == (LineStatus.NO_SOURCE, [])
    line = _check(note, "Given ibuprofen.", ["paracetamol 500 mg PO given"])
    assert line.status is LineStatus.NO_SOURCE
    line = _check(note, "Paracetamol 500 mg PO given.", ["paracetamol 500 mg PO given"])
    assert line.status is LineStatus.SOURCE_FOUND
    line = _check(note, "Metoclopramide given.", ["paracetamol 500 mg PO given"])
    assert line.status is LineStatus.NO_SOURCE
    line = _check(note, "Ibuprofen held for HR 52", ["paracetamol 500 mg PO given"])
    assert line.status is LineStatus.NO_SOURCE


def test_a_medicine_in_the_nurses_edit_or_a_summary_is_compared_too() -> None:
    note = "paracetamol 500 mg PO given"
    line = _check(note, "Paracetamol 500 mg PO given.", ["paracetamol 500 mg PO given"])
    edited = recheck_line(line, "Ibuprofen 500 mg PO given.", prepare(note), PH)
    assert edited.status is LineStatus.NO_SOURCE
    summary = _check(note, "Ibuprofen 500 mg given.", ["paracetamol 500 mg"], own=True)
    assert summary.status is LineStatus.NO_SOURCE
    own = _check(note, "Paracetamol 500 mg given.", ["paracetamol 500 mg"], own=True)
    assert own.status is LineStatus.SUMMARY


@pytest.mark.parametrize(
    ("quote", "text"),
    [
        ("SSI 4 units SC given", "Insulin 4 units SC given."),
        ("MS 2 mg IV given", "Morphine 2 mg IV given."),
        ("morphine 2 mg IV given", "MS 2 mg IV given."),
        ("sliding scale insulin 4 units SC", "SSI 4 units SC."),
        ("PCM 500 mg PO given", "Paracetamol 500 mg PO given."),
        ("paracetamol 500 mg PO given", "PCM 500 mg PO given."),
        ("Biogesic 500 mg PO given", "Paracetamol 500 mg PO given."),
        ("KCl 20 mEq PO given", "Potassium chloride 20 mEq PO given."),
        ("MTX 15 mg PO given", "Methotrexate 15 mg PO given."),
        ("norepi 4 mcg/min IV", "Norepinephrine 4 mcg/min IV."),
    ],
)
def test_an_expanded_abbreviation_is_found(quote: str, text: str) -> None:
    line = _check(quote, text, [quote])
    assert line.status is LineStatus.SOURCE_FOUND


@pytest.mark.parametrize(
    ("quote", "text"),
    [
        ("PCM 500 mg PO given", "Ibuprofen 500 mg PO given."),
        ("sodium chloride 20 mEq PO given", "KCl 20 mEq PO given."),
        ("KCl 20 mEq PO given", "Calcium chloride 20 mEq PO given."),
        ("norepi 4 mcg/min IV", "Epinephrine 4 mcg/min IV."),
        ("MTX 15 mg PO given", "Metoprolol 15 mg PO given."),
    ],
)
def test_a_medicines_short_form_never_vouches_for_another_medicine(quote: str, text: str) -> None:
    assert _check(quote, text, [quote]).status is LineStatus.NO_SOURCE


@pytest.mark.parametrize(
    ("quote", "text", "status"),
    [
        (
            "metoclopromide 10mg IV given",
            "Metoclopramide 10 mg IV given.",
            LineStatus.SOURCE_FOUND,
        ),
        ("bumetanide 1mg IV given", "Furosemide 40 mg IV given.", LineStatus.NO_SOURCE),
        ("naproxen 400mg PO given", "Ibuprofen 400 mg PO given.", LineStatus.NO_SOURCE),
    ],
)
def test_a_misspelled_medicine_is_found(quote: str, text: str, status: LineStatus) -> None:
    assert _check(quote, text, [quote]).status is status


def test_a_dose_moved_to_the_other_medicine_is_a_mismatch() -> None:
    note = "paracetamol 500 mg, ibuprofen 400 mg"
    line = _check(note, "Paracetamol 400 mg.", [note])
    assert line.status is LineStatus.NUMBER_MISMATCH
    assert line.number_mismatches


@pytest.mark.parametrize(
    ("note", "text", "quote", "status"),
    [
        (
            "pinainom ng water 200ml",
            "Given 200 mL of water to drink.",
            "pinainom ng water 200ml",
            LineStatus.SOURCE_FOUND,
        ),
        ("breakfast refused", "Refused breakfast.", "breakfast refused", LineStatus.SOURCE_FOUND),
        (
            "IVF D5LR 1 L at 30 gtts/min",
            "IV fluid D5LR 1 L at 30 gtts/min.",
            "D5LR 1 L at 30 gtts/min",
            LineStatus.SOURCE_FOUND,
        ),
        (
            "PO intake 200 mL juice",
            "PO intake 200 mL juice.",
            "PO intake 200 mL juice",
            LineStatus.SOURCE_FOUND,
        ),
    ],
)
def test_food_and_fluids_are_not_medicines(
    note: str, text: str, quote: str, status: LineStatus
) -> None:
    assert _check(note, text, [quote]).status is status


@pytest.mark.parametrize(
    ("quote", "text"),
    [
        ("metoprolol held, BP 90/60", "Metoprolol held per protocol."),
        ("paracetamol 125mg supp", "Paracetamol 125 mg given per rectum."),
        ("insulin 4 units SC", "Insulin 4 units SC given per sliding scale."),
        ("ceftriaxone 1g IVTT over 30 minutes", "Ceftriaxone 1 g IV given over 30 minutes."),
        ("paracetamol 500 mg PO given", "Paracetamol 500 mg PO given into NGT."),
        ("metoprolol held, HR 52", "Metoprolol held temporarily, HR 52."),
        ("ceftriaxone 1 g IV given", "Total of 1 g ceftriaxone given."),
        ("insulin 2 units SC", "Additional 2 units insulin given."),
        ("ceftriaxone 1 g IV held", "Ceftriaxone therapy held."),
        ("metformin 500 mg PO", "Metformin dose held."),
        ("salbutamol neb given", "Salbutamol nebulization given."),
        ("PRN analgesic given", "Pain medication given."),
        ("dose given", "First dose given."),
        ("dose given at 6am", "Last dose given at 6am."),
        ("neb treatment given", "Breathing treatment given."),
        ("PT session given", "Physical therapy given."),
        ("pt refused med", "Sleeping medication refused."),
        ("dose given", "Single dose given."),
    ],
)
def test_words_after_given_that_are_no_medicine_are_not_read_as_one(quote: str, text: str) -> None:
    assert _check(quote, text, [quote]).status is LineStatus.SOURCE_FOUND


@pytest.mark.parametrize(
    ("quote", "text"),
    [
        ("mefenamic acid 500 mg PO given", "Tranexamic acid 500 mg PO given."),
        ("folic acid 1 mg PO", "Valproic acid 1 mg PO."),
        ("insulin held", "Metformin dose held."),
        ("cefuroxime 2nd dose given", "Given second dose of ceftriaxone."),
        ("insulin held", "Metformin last dose held."),
        ("cefuroxime first dose given", "Ceftriaxone first dose given."),
        ("ibuprofen 500 mg 6pm", "Paracetamol next dose 500 mg at 6pm."),
        ("ceftriaxone 1 g IV given", "Ceftriaxone 1 g IV given; metformin dose given."),
        ("salbutamol neb given", "Ipratropium neb given."),
        ("prednisolone 20 mg PO", "Prednisone 20 mg PO."),
        ("quinidine 200 mg PO", "Quinine 200 mg PO."),
        ("esomeprazole 40 mg PO", "Omeprazole 40 mg PO."),
    ],
)
def test_a_medicine_hidden_by_a_generic_word_or_a_look_alike_is_not_in_your_note(
    quote: str, text: str
) -> None:
    assert _check(quote, text, [quote]).status is LineStatus.NO_SOURCE


def _flagged(note: str, text: str) -> DraftLine:
    line = _check(note, text, [note])
    assert line.status is LineStatus.NUMBER_MISMATCH, (note, text)
    assert line.number_mismatches
    return line


def _passes(note: str, text: str) -> None:
    line = _check(note, text, [note])
    assert line.status is LineStatus.SOURCE_FOUND, (note, text, line.number_mismatches)


@pytest.mark.parametrize(
    ("note", "litres"),
    [
        ("O2 @ 5L", "5"),
        ("O2 at 5L", "5"),
        ("O2 via NC 5L", "5"),
        ("O2 x 5L", "5"),
        ("O2 per NRB 15L", "15"),
        ("O2 via NC at 5L", "5"),
        ("O2 @ 5 L, HR 88", "5"),
    ],
)
def test_oxygen_litres_written_past_a_device_are_not_urine_output(note: str, litres: str) -> None:
    _flagged(note, f"UO {litres} L.")
    _passes(note, f"O2 {litres} L.")


def test_oxygen_litres_next_to_a_urine_output_stay_apart() -> None:
    note = "O2 via NC 5L, UO 400 mL"
    _flagged(note, "UO 5 mL.")
    _flagged(note, "O2 400 mL.")
    _passes(note, "UO 400 mL.")
    _passes(note, "O2 5 L.")


@pytest.mark.parametrize(
    ("note", "text"),
    [
        ("paracetamol given 500 mg, ibuprofen 400 mg", "Paracetamol 400 mg."),
        ("paracetamol 1 mg, ibuprofen 2 mg", "Paracetamol at 2 mg."),
        ("paracetamol 1 tab, ibuprofen 2 tabs", "Paracetamol given at 2 tabs."),
        ("paracetamol x 1 tab, ibuprofen 2 tabs", "Paracetamol 2 tabs."),
        ("paracetamol 500 mg, ibuprofen given 400 mg", "Ibuprofen 500 mg."),
        ("morphine sulfate 2 mg IV, folic acid 5 mg PO", "Morphine sulfate 5 mg IV."),
    ],
)
def test_a_dose_is_matched_with_its_own_medicine(note: str, text: str) -> None:
    _flagged(note, text)


@pytest.mark.parametrize(
    ("note", "text"),
    [
        ("paracetamol given 500 mg, ibuprofen 400 mg", "Paracetamol 500 mg."),
        ("paracetamol given 500 mg, ibuprofen 400 mg", "Ibuprofen 400 mg."),
        ("paracetamol at 2 mg, ibuprofen 4 mg", "Paracetamol 2 mg."),
        ("paracetamol x 1 tab, ibuprofen 2 tabs", "Ibuprofen 2 tabs."),
        ("morphine sulfate 2 mg IV, folic acid 5 mg PO", "Folic acid 5 mg PO."),
        ("morphine sulfate 2 mg IV, folic acid 5 mg PO", "Morphine sulfate 2 mg IV."),
        ("2 tabs of paracetamol, 400 mg ibuprofen", "Ibuprofen 400 mg."),
        ("2 tabs of paracetamol, 400 mg ibuprofen", "Paracetamol 2 tabs."),
    ],
)
def test_a_dose_restating_its_own_medicine_still_passes(note: str, text: str) -> None:
    _passes(note, text)


@pytest.mark.parametrize(
    ("note", "text"),
    [
        ("MTX 2 tabs -> 1 tabs folic acid", "MTX 1 tabs."),
        ("MTX 2 mg -> 1 mg folic acid", "MTX 1 mg."),
        ("paracetamol 500 mg then 400 mg ibuprofen", "Paracetamol 400 mg."),
    ],
)
def test_a_medicine_written_after_a_dose_owns_it_before_an_arrow_carries_a_label(
    note: str, text: str
) -> None:
    _flagged(note, text)


@pytest.mark.parametrize(
    ("note", "text"),
    [
        ("MTX 2 tabs -> 1 tabs folic acid", "Folic acid 1 tabs."),
        ("MTX 2 tabs -> 1 tabs folic acid", "MTX 2 tabs."),
        ("MTX 2 mg -> 1 mg folic acid", "Folic acid 1 mg."),
        ("MTX 2 mg -> 1 mg", "MTX 1 mg."),
        ("MTX 2 mg -> 1 mg", "MTX 2 mg."),
        ("paracetamol 500 mg then 400 mg ibuprofen", "Ibuprofen 400 mg."),
    ],
)
def test_a_dose_change_of_one_medicine_still_passes(note: str, text: str) -> None:
    _passes(note, text)


def test_a_frequency_written_before_a_medicine_belongs_to_the_dose_after_it() -> None:
    note = "NS 1,000 mL then daily KCl 20 mEq"
    _flagged(note, "NS 1,000 mL daily.")
    _passes(note, "KCl 20 mEq daily.")
    _passes(note, "NS 1,000 mL.")


def test_a_frequency_right_after_a_dose_stays_with_that_dose() -> None:
    note = "paracetamol 500 mg daily then ibuprofen 400 mg BID"
    _passes(note, "Paracetamol 500 mg daily.")
    _passes(note, "Ibuprofen 400 mg BID.")
    _flagged(note, "Paracetamol 500 mg BID.")
    _flagged(note, "Ibuprofen 400 mg daily.")


def test_and_ends_a_clause_between_two_medicines() -> None:
    note = "paracetamol 15, 1x/d and heparin 2 units later 4 units paracetamol"
    _flagged(note, "Heparin 2 units a day.")
    _flagged(note, "Heparin 2 units daily.")


def test_and_between_two_medicines_keeps_each_frequency_with_its_own() -> None:
    note = "paracetamol 500 mg daily and ibuprofen 400 mg BID"
    _passes(note, "Paracetamol 500 mg daily.")
    _passes(note, "Ibuprofen 400 mg BID.")
    _flagged(note, "Paracetamol 500 mg BID.")
    _flagged(note, "Ibuprofen 400 mg daily.")


def test_two_every_week_frequencies_for_two_medicines_are_two_frequencies() -> None:
    note = "MTX 15 mg every week and every week folic acid 1 mg"
    _passes(note, "MTX 15 mg every week.")
    _passes(note, "Folic acid 1 mg every week.")


def test_a_line_number_needs_one_note_number_with_its_comparator_and_unit_together() -> None:
    note = "paracetamol 500 tabs, paracetamol >500 mg"
    _flagged(note, "Paracetamol 500 mg.")
    _passes(note, "Paracetamol 500 tabs.")
    _passes(note, "Paracetamol >500 mg.")


@pytest.mark.parametrize(
    ("note", "text"),
    [
        ("paracetamol 500 mg q6h x 3 days", "Paracetamol x 3 days."),
        ("ceftriaxone 1 g IV daily x 7 days", "Ceftriaxone x 7 days."),
        ("metoprolol 25 mg PO x 2 doses", "Metoprolol x 2 doses."),
        ("morphine 2 mg IV given @ 0800", "Morphine given @ 0800."),
        ("paracetamol 500 mg PO given at 0800", "Paracetamol given at 0800."),
        ("IVF D5LR 1 L @ 125 mL/hr", "D5LR @ 125 mL/hr."),
        ("D5LR 1 L @ 30 gtts/min", "D5LR @ 30 gtts/min."),
        ("O2 2L via NC at 0800", "O2 via NC at 0800."),
        ("O2 2L via NC x 2 hours", "O2 x 2 hours."),
        ("c/o pain 7/10 x 2 days", "Pain x 2 days."),
        ("fever 38.5 x 3 days", "Fever x 3 days."),
        ("vomiting 3 episodes x 2 days", "Vomiting x 2 days."),
        ("foley 16 Fr x 3 days", "Foley x 3 days."),
        ("paracetamol 500 mg given x 2 doses", "Paracetamol given x 2 doses."),
        ("heparin 5000 units SC q12h x 5 days", "Heparin x 5 days."),
        ("insulin 4 units SC given at 0800", "Insulin given at 0800."),
        ("paracetamol 500 mg IV via NGT at 1400", "Paracetamol via NGT at 1400."),
    ],
)
def test_a_count_or_time_after_x_or_at_signs_borrows_no_medicine(note: str, text: str) -> None:
    _passes(note, text)


@pytest.mark.parametrize(
    "trailing",
    ["protocol", "titrated", "coverage", "replacement", "relief noted", "per protocol", "today"],
)
def test_a_dose_change_followed_by_a_plain_word_still_passes(trailing: str) -> None:
    for first, second, text in (
        ("heparin 1000 units/hr", "1200 units/hr", "Heparin 1200 units/hr."),
        ("insulin 4 units", "6 units", "Insulin 6 units."),
        ("KCl 20 mEq", "40 mEq", "KCl 40 mEq."),
        ("morphine 2 mg", "4 mg", "Morphine 4 mg."),
    ):
        _passes(f"{first} -> {second} {trailing}", text)


@pytest.mark.parametrize(
    ("note", "text", "passes"),
    [
        ("metformin 500 mg with meals BID insulin 4 units", "Insulin 4 units BID.", False),
        ("metformin 500 mg after meals TID insulin 4 units SC", "Insulin 4 units TID.", False),
        ("metformin 500 mg after meals TID insulin 4 units SC", "Metformin 500 mg TID.", True),
        ("paracetamol 500 mg for pain PRN ibuprofen 400 mg", "Ibuprofen 400 mg PRN.", False),
        ("paracetamol 500 mg for pain PRN ibuprofen 400 mg", "Paracetamol 500 mg PRN.", True),
        ("paracetamol 500 mg as needed q6h ibuprofen 400 mg", "Ibuprofen 400 mg q6h.", False),
        ("paracetamol 500 mg as needed q6h ibuprofen 400 mg", "Paracetamol 500 mg q6h.", True),
        (
            "omeprazole 40 mg before breakfast daily metoprolol 25 mg",
            "Metoprolol 25 mg daily.",
            False,
        ),
        (
            "omeprazole 40 mg before breakfast daily metoprolol 25 mg",
            "Omeprazole 40 mg daily.",
            True,
        ),
        ("paracetamol 500 mg PO q6h ibuprofen 400 mg", "Ibuprofen 400 mg q6h.", False),
        ("paracetamol 500 mg then q6h ibuprofen 400 mg", "Ibuprofen 400 mg q6h.", True),
        ("paracetamol 500 mg and q6h ibuprofen 400 mg", "Ibuprofen 400 mg q6h.", True),
        ("paracetamol 500 mg + q6h ibuprofen 400 mg", "Ibuprofen 400 mg q6h.", True),
        ("paracetamol 500 mg now q6h ibuprofen 400 mg", "Ibuprofen 400 mg q6h.", True),
        ("paracetamol 500 mg later q6h ibuprofen 400 mg", "Ibuprofen 400 mg q6h.", True),
        ("paracetamol 500 mg & q6h ibuprofen 400 mg", "Ibuprofen 400 mg q6h.", True),
    ],
)
def test_only_then_and_an_arrow_or_a_clause_end_part_a_frequency_from_the_dose_before_it(
    note: str, text: str, passes: bool
) -> None:
    line = _check(note, text, [note])
    assert (line.status is LineStatus.SOURCE_FOUND) is passes, (note, text)


@pytest.mark.parametrize(
    ("note", "text", "passes"),
    [
        ("MS 2 mg IV, paracetamol 500 mg PO", "Morphine 500 mg IV.", False),
        ("SSI 4 units SC, heparin 5000 units SC", "Insulin 5000 units SC.", False),
        ("Morphine 2 mg IV, paracetamol 500 mg PO", "MS 500 mg IV.", False),
        ("MS 2 mg IV, paracetamol 500 mg PO", "Morphine 2 mg IV.", True),
        ("SSI 4 units SC, heparin 5000 units SC", "Insulin 4 units SC.", True),
        ("Morphine 2 mg IV, paracetamol 500 mg PO", "MS 2 mg IV.", True),
    ],
)
def test_a_dose_is_matched_with_its_medicine_by_any_name_for_it(
    note: str, text: str, passes: bool
) -> None:
    line = _check(note, text, [note])
    assert (line.status is LineStatus.SOURCE_FOUND) is passes, (note, text)


@pytest.mark.parametrize(
    "note",
    [
        "paracetamol 15, 1x/d and 2 units heparin",
        "paracetamol 15, 1x/d and SC heparin 2 units",
        "paracetamol 15, 1x/d and also heparin 2 units",
        "paracetamol 15, 1x/d and the heparin 2 units",
    ],
)
def test_and_ends_a_clause_before_a_medicine_whatever_stands_between(note: str) -> None:
    _flagged(note, "Heparin 2 units a day.")


def test_a_frequency_before_a_route_and_a_medicine_belongs_to_that_medicines_dose() -> None:
    note = "NS 1,000 mL then daily PO KCl 20 mEq"
    _flagged(note, "NS 1,000 mL daily.")
    _passes(note, "KCl 20 mEq daily.")


def test_a_dose_change_to_a_different_unit_keeps_its_medicine() -> None:
    note = "paracetamol 500 mg -> 2 tabs, ibuprofen 2 tabs"
    _passes(note, "Paracetamol 2 tabs.")
    _passes(note, "Ibuprofen 2 tabs.")
    _flagged("paracetamol 500 mg -> 2 tabs, ibuprofen 3 tabs", "Paracetamol 3 tabs.")


def test_a_quote_that_starts_after_the_medicine_word_gives_its_dose_no_label() -> None:
    # Labels are read only inside the quote: the quote "500 mg" carries no medicine of its own.
    note = "paracetamol 500 mg, ibuprofen 400 mg"
    quotes = ["paracetamol", "500 mg"]
    assert _check(note, "Paracetamol 500 mg.", quotes).status is LineStatus.SOURCE_FOUND
    assert _check(note, "Paracetamol 400 mg.", quotes).status is LineStatus.NUMBER_MISMATCH


@pytest.mark.parametrize(
    ("note", "text"),
    [
        ("heparin 1200 units/hr", "Enoxaparin continued 1200 units/hr."),
        ("insulin 10 units SC", "Heparin maintained 10 units SC."),
        ("potassium 20 mEq PO", "Magnesium replacement 20 mEq PO."),
        ("heparin 1000 units/hr", "Enoxaparin titration 1000 units/hr."),
        ("2 mg IV given", "Morphine titrated 2 mg IV."),
        ("1000 units/hr", "Heparin protocol 1000 units/hr."),
        ("20 mEq PO given", "KCl replacement 20 mEq PO given."),
        ("4 units SC given", "Insulin sliding scale 4 units given."),
        ("4 units SC given", "Insulin coverage 4 units SC given."),
        ("drip at 1200 units/hr", "Heparin increased 1200 units/hr."),
    ],
)
def test_a_word_before_a_dose_does_not_hide_a_medicine_the_note_never_names(
    note: str, text: str
) -> None:
    assert _check(note, text, [note]).status is LineStatus.NO_SOURCE


@pytest.mark.parametrize(
    ("note", "text"),
    [
        ("heparin 1200 units/hr", "Heparin increased 1200 units/hr."),
        ("insulin 4 units SC given", "Insulin coverage 4 units SC given."),
        ("heparin 1000 units/hr", "Heparin titration 1000 units/hr."),
    ],
)
def test_a_word_before_a_dose_is_read_past_to_the_medicine(note: str, text: str) -> None:
    _passes(note, text)


def test_a_line_naming_the_medicine_with_a_dose_the_abbreviation_does_not_own_is_flagged() -> None:
    # "SSI" is insulin, so "Insulin 10 units." is read as the sliding-scale insulin and its 10
    # is not SSI's 4: the line is flagged (an ambiguous line is read the cautious way).
    _flagged("SSI 4 units, glargine 10 units", "Insulin 10 units.")


@pytest.mark.parametrize(
    ("note", "text"),
    [
        ("furosemide 40 mg IV, daily and p.o. KCl 20 mEq", "KCl 20 mEq daily."),
        ("furosemide 40 mg IV, daily and PO KCl 20 mEq", "KCl 20 mEq daily."),
        ("furosemide 40 mg IV, BID and p.o. KCl 20 mEq", "KCl 20 mEq BID."),
        ("metformin 500 mg, 1x/d and s.c. insulin 4 units", "Insulin 4 units once a day."),
        ("NS 1,000 mL then daily p.o. KCl 20 mEq", "NS 1,000 mL daily."),
        ("NS 1,000 mL then daily PO KCl 20 mEq", "NS 1,000 mL daily."),
        (
            "paracetamol 15, 1x/d and p.o. heparin 2 units later 4 units paracetamol",
            "Heparin 2 units a day.",
        ),
        (
            "paracetamol 15, 1x/d and PO heparin 2 units later 4 units paracetamol",
            "Heparin 2 units a day.",
        ),
    ],
)
def test_a_dotted_route_before_a_medicine_does_not_hand_it_the_frequency_before(
    note: str, text: str
) -> None:
    assert _status(note, text) is LineStatus.NUMBER_MISMATCH, (note, text)


@pytest.mark.parametrize(
    ("note", "text"),
    [
        ("NS 1,000 mL then daily p.o. KCl 20 mEq", "KCl 20 mEq daily."),
        ("NS 1,000 mL then daily PO KCl 20 mEq", "KCl 20 mEq daily."),
        ("furosemide 40 mg IV, daily and p.o. KCl 20 mEq", "KCl 20 mEq p.o."),
    ],
)
def test_a_dotted_route_before_a_medicine_still_passes_its_own_frequency(
    note: str, text: str
) -> None:
    _passes(note, text)


@pytest.mark.parametrize(
    ("note", "text"),
    [
        ("heparin 5,000 units SC given", "Given 5,000 units enoxaparin SC."),
        ("heparin 5,000 units SC", "5,000 units enoxaparin SC."),
        ("heparin 5000 units SC given", "Given 5000 units enoxaparin SC."),
        ("Pen G 1,000,000 units IV", "Given 1,000,000 units ampicillin IV."),
    ],
)
def test_a_comma_inside_a_number_does_not_hide_the_medicine_after_the_dose(
    note: str, text: str
) -> None:
    assert _status(note, text) is LineStatus.NO_SOURCE, (note, text)
    _passes(note, text.replace("enoxaparin", "heparin").replace("ampicillin", "Pen G"))


def test_the_note_is_read_for_its_frequencies_once_per_line_checked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    real = verify_module._note_frequencies  # pyright: ignore[reportPrivateUsage]

    def counting(raw: str) -> list[WrittenFrequency]:
        calls.append(raw)
        return real(raw)

    monkeypatch.setattr(verify_module, "_note_frequencies", counting)
    _passes("paracetamol 500 mg daily, ibuprofen 400 mg BID", "Ibuprofen 400 mg BID.")
    assert len(calls) == 1


def test_a_long_source_is_read_for_its_clause_ends_as_often_as_a_short_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Counting:
        def __init__(self) -> None:
            self.calls = 0

        def finditer(self, text: str) -> Iterator[re.Match[str]]:
            self.calls += 1
            return CLAUSE_END.finditer(text)

    def reads(doses: int) -> int:
        note = ", ".join(f"paracetamol {100 + i} mg PO given q6h" for i in range(doses))
        counter = Counting()
        monkeypatch.setattr(drug_words_module, "CLAUSE_END", counter)
        _passes(note, "Paracetamol 100 mg PO given q6h.")
        return counter.calls

    assert reads(30) == reads(3)


@pytest.mark.parametrize(
    ("note", "text", "quotes", "status"),
    [
        ("paracetamol given stat", "Ibuprofen given stat.", None, LineStatus.NO_SOURCE),
        ("paracetamol given PRN", "Ibuprofen given PRN.", None, LineStatus.NO_SOURCE),
        ("paracetamol given today", "Ibuprofen given today.", None, LineStatus.NO_SOURCE),
        ("metformin held this morning", "Insulin held this morning.", None, LineStatus.NO_SOURCE),
        ("metformin held this AM", "Insulin held this AM.", None, LineStatus.NO_SOURCE),
        (
            "ceftriaxone given this shift",
            "Cefuroxime given this shift.",
            None,
            LineStatus.NO_SOURCE,
        ),
        ("paracetamol given once", "Ibuprofen given once.", None, LineStatus.NO_SOURCE),
        ("paracetamol given q6h", "Ibuprofen given q6h.", None, LineStatus.NO_SOURCE),
        ("metoprolol held, HR 52", "Amlodipine held, HR 52.", None, LineStatus.NO_SOURCE),
        ("metoprolol held tonight", "Amlodipine held tonight.", None, LineStatus.NO_SOURCE),
        ("paracetamol given IV", "Ibuprofen given IV.", None, LineStatus.NO_SOURCE),
        ("paracetamol given as ordered", "Ibuprofen given as ordered.", None, LineStatus.NO_SOURCE),
        ("paracetamol given twice", "Ibuprofen given twice.", None, LineStatus.NO_SOURCE),
        ("paracetamol given again", "Ibuprofen given again.", None, LineStatus.NO_SOURCE),
        ("paracetamol refused by pt", "Ibuprofen refused by pt.", None, LineStatus.NO_SOURCE),
        ("paracetamol given by mouth", "Ibuprofen given by mouth.", None, LineStatus.NO_SOURCE),
        ("paracetamol given at bedtime", "Ibuprofen given at bedtime.", None, LineStatus.NO_SOURCE),
        (
            "paracetamol given as scheduled",
            "Ibuprofen given as scheduled.",
            None,
            LineStatus.NO_SOURCE,
        ),
        ("paracetamol given promptly", "Ibuprofen given promptly.", None, LineStatus.NO_SOURCE),
        ("insulin held, NPO", "Metformin held, NPO.", None, LineStatus.NO_SOURCE),
        ("insulin held NPO", "Metformin held NPO.", None, LineStatus.NO_SOURCE),
        ("paracetamol given w/ water", "Ibuprofen given w/ water.", None, LineStatus.NO_SOURCE),
        ("paracetamol given PO", "Ibuprofen given PO.", None, LineStatus.NO_SOURCE),
        ("paracetamol given via NGT", "Ibuprofen given via NGT.", None, LineStatus.NO_SOURCE),
        ("paracetamol given per orem", "Ibuprofen given per orem.", None, LineStatus.NO_SOURCE),
        ("paracetamol given stat", "Paracetamol given stat.", None, LineStatus.SOURCE_FOUND),
        ("paracetamol given today", "Paracetamol given today.", None, LineStatus.SOURCE_FOUND),
        (
            "metformin held this morning",
            "Metformin held this morning.",
            None,
            LineStatus.SOURCE_FOUND,
        ),
        ("insulin held NPO", "Insulin held NPO.", None, LineStatus.SOURCE_FOUND),
    ],
)
def test_the_medicine_before_given_or_held_is_read_when_a_time_or_how_often_follows(
    note: str, text: str, quotes: list[str] | None, status: LineStatus
) -> None:
    assert _check(note, text, quotes or [note]).status is status, (note, text)


@pytest.mark.parametrize(
    ("note", "text", "quotes", "status"),
    [
        (
            "paracetamol 500 mg PO every 6 hours given",
            "Paracetamol 500 mg PO given q6h.",
            None,
            LineStatus.SOURCE_FOUND,
        ),
        (
            "morphine 2 mg IV every 4 hours PRN given",
            "Morphine 2 mg IV given q4h PRN.",
            None,
            LineStatus.SOURCE_FOUND,
        ),
        (
            "paracetamol 500 mg PO q6h given",
            "Paracetamol 500 mg PO given q6h.",
            None,
            LineStatus.SOURCE_FOUND,
        ),
        (
            "ondansetron 4 mg IV x1 given",
            "Ondansetron 4 mg IV given x1.",
            None,
            LineStatus.SOURCE_FOUND,
        ),
        ("Paracetamol 500 mg q6h", "Paracetamol given q6h.", None, LineStatus.SOURCE_FOUND),
        (
            "paracetamol 500 mg every 6 hours",
            "Paracetamol given q6h.",
            None,
            LineStatus.SOURCE_FOUND,
        ),
        (
            "paracetamol 500 mg q6h PRN",
            "Paracetamol 500 mg q6h PRN given.",
            None,
            LineStatus.SOURCE_FOUND,
        ),
    ],
)
def test_how_often_after_given_is_no_medicine_and_is_read_past(
    note: str, text: str, quotes: list[str] | None, status: LineStatus
) -> None:
    assert _check(note, text, quotes or [note]).status is status, (note, text)


@pytest.mark.parametrize(
    ("note", "text", "quotes", "status"),
    [
        ("paracetamol given PR", "Ibuprofen given PR.", None, LineStatus.NO_SOURCE),
        ("paracetamol P.R. given", "Ibuprofen P.R. given.", None, LineStatus.NO_SOURCE),
        ("paracetamol supp given P.R.", "Ibuprofen supp given P.R.", None, LineStatus.NO_SOURCE),
        ("given PR paracetamol", "Given PR ibuprofen.", None, LineStatus.NO_SOURCE),
        ("paracetamol 125 mg PR given", "Ibuprofen 125 mg PR given.", None, LineStatus.NO_SOURCE),
        ("bisacodyl supp given PR", "Senna given PR.", None, LineStatus.NO_SOURCE),
        ("paracetamol given PR", "Paracetamol given PR.", None, LineStatus.SOURCE_FOUND),
        ("metoprolol held, PR 52", "Metoprolol held for PR 52.", None, LineStatus.SOURCE_FOUND),
    ],
)
def test_pr_as_a_route_does_not_hide_the_medicine(
    note: str, text: str, quotes: list[str] | None, status: LineStatus
) -> None:
    assert _check(note, text, quotes or [note]).status is status, (note, text)


@pytest.mark.parametrize(
    ("note", "text", "quotes", "status"),
    [
        ("pt's paracetamol given", "Given pt's ibuprofen.", None, LineStatus.NO_SOURCE),
        (
            "metformin held tonight's dose",
            "Insulin held tonight's dose.",
            None,
            LineStatus.NO_SOURCE,
        ),
        (
            "patient's own paracetamol given",
            "Patient's own ibuprofen given.",
            None,
            LineStatus.NO_SOURCE,
        ),
        ("given patient's paracetamol", "Given patient's ibuprofen.", None, LineStatus.NO_SOURCE),
        ("GIVEN PT'S PARACETAMOL", "GIVEN PT'S IBUPROFEN.", None, LineStatus.NO_SOURCE),
        ("paracetamol given", "Given pt's paracetamol.", None, LineStatus.SOURCE_FOUND),
        ("given pt's paracetamol", "GIVEN PT'S PARACETAMOL.", None, LineStatus.SOURCE_FOUND),
        (
            "metformin held, tonight's dose",
            "Metformin held tonight's dose.",
            None,
            LineStatus.SOURCE_FOUND,
        ),
    ],
)
def test_a_possessive_keeps_its_word_so_the_medicine_after_it_is_read(
    note: str, text: str, quotes: list[str] | None, status: LineStatus
) -> None:
    assert _check(note, text, quotes or [note]).status is status, (note, text)


@pytest.mark.parametrize(
    ("note", "text", "quotes", "status"),
    [
        (
            "MTX 2 tabs -> 1 tabs folic acid",
            "MTX 2 tabs -> 1 tabs aspirin.",
            None,
            LineStatus.NO_SOURCE,
        ),
        (
            "paracetamol 500 mg -> 400 mg naproxen",
            "Paracetamol 500 mg -> 400 mg ibuprofen.",
            None,
            LineStatus.NO_SOURCE,
        ),
        (
            "heparin 1000 units/hr -> 1200 units/hr",
            "Heparin 1000 units/hr -> 1200 units/hr enoxaparin.",
            None,
            LineStatus.NUMBER_MISMATCH,
        ),
        (
            "MTX 2 tabs -> 1 tabs folic acid",
            "MTX 2 tabs, then 1 tabs aspirin.",
            None,
            LineStatus.NO_SOURCE,
        ),
        (
            "metformin 500 mg -> 1000 mg",
            "Metformin 500 mg -> 1000 mg glipizide.",
            None,
            LineStatus.NO_SOURCE,
        ),
        (
            "Paracetamol 500 mg PO given",
            "Paracetamol 500 mg PO given, 400 mg ibuprofen.",
            None,
            LineStatus.NO_SOURCE,
        ),
        (
            "Paracetamol 500 mg 400 mg PO given",
            "Paracetamol 500 mg 400 mg ibuprofen PO given.",
            None,
            LineStatus.NO_SOURCE,
        ),
        (
            "MTX 2 tabs -> 1 tabs folic acid",
            "MTX 2 tabs -> 1 tabs folinic acid.",
            None,
            LineStatus.NO_SOURCE,
        ),
        (
            "paracetamol 500 mg p.o. 400 mg naproxen",
            "Paracetamol 500 mg p.o. 400 mg ibuprofen.",
            None,
            LineStatus.NO_SOURCE,
        ),
        (
            "paracetamol 500 mg p.o. 2 tabs naproxen",
            "Paracetamol 500 mg p.o. 2 tabs ibuprofen.",
            None,
            LineStatus.NO_SOURCE,
        ),
        (
            "metformin 500 mg p.o. 1 tab folic acid",
            "Metformin 500 mg p.o. 1 tab aspirin.",
            None,
            LineStatus.NO_SOURCE,
        ),
        (
            "MTX 2 tabs -> 1 tabs folic acid",
            "MTX 2 tabs -> 1 tabs folic acid.",
            None,
            LineStatus.SOURCE_FOUND,
        ),
    ],
)
def test_the_medicine_written_after_a_dose_that_follows_another_number_is_compared(
    note: str, text: str, quotes: list[str] | None, status: LineStatus
) -> None:
    assert _check(note, text, quotes or [note]).status is status, (note, text)


@pytest.mark.parametrize(
    ("note", "text", "quotes", "status"),
    [
        (
            "paracetamol given, ibuprofen 400 mg PO given",
            "Paracetamol 400 mg PO given.",
            None,
            LineStatus.NUMBER_MISMATCH,
        ),
        (
            "Paracetamol given for fever. Ibuprofen 400 mg PO given.",
            "Paracetamol 400 mg PO given.",
            None,
            LineStatus.NUMBER_MISMATCH,
        ),
        (
            "Gave paracetamol and ibuprofen 400 mg",
            "Gave paracetamol 400 mg.",
            None,
            LineStatus.NUMBER_MISMATCH,
        ),
        (
            "ceftriaxone for UTI, cefuroxime 750 mg IV given",
            "Ceftriaxone 750 mg IV given.",
            None,
            LineStatus.NUMBER_MISMATCH,
        ),
        (
            "metoprolol held for HR 52, amlodipine 5 mg PO given",
            "Metoprolol 5 mg PO held.",
            None,
            LineStatus.NUMBER_MISMATCH,
        ),
        (
            "Paracetamol for fever. 500mg PO given",
            "Paracetamol 500 mg PO given.",
            ["500mg PO given", "Paracetamol"],
            LineStatus.SOURCE_FOUND,
        ),
        (
            "pt febrile, given paracetamol: 500mg PO",
            "Paracetamol 500 mg PO given.",
            None,
            LineStatus.SOURCE_FOUND,
        ),
    ],
)
def test_another_medicines_number_does_not_source_a_dose_the_quotes_hold_none_for(
    note: str, text: str, quotes: list[str] | None, status: LineStatus
) -> None:
    assert _check(note, text, quotes or [note]).status is status, (note, text)


@pytest.mark.parametrize(
    ("note", "text", "quotes", "status"),
    [
        ("ibuprofen 500 mg PO given", "P.C.M. 500 mg PO given.", None, LineStatus.NO_SOURCE),
        ("hydromorphone 2 mg IV given", "M.S. 2 mg IV given.", None, LineStatus.NO_SOURCE),
        ("clopidogrel 75 mg PO given", "A.S.A. 80 mg PO given.", None, LineStatus.NO_SOURCE),
        ("MS 2 mg IV, paracetamol 500 mg PO", "M.S. 500 mg IV.", None, LineStatus.NUMBER_MISMATCH),
        ("M.S. 2 mg IV given", "Morphine 2 mg IV given.", None, LineStatus.SOURCE_FOUND),
        ("morphine 2 mg IV given", "M.S. 2 mg IV given.", None, LineStatus.SOURCE_FOUND),
    ],
)
def test_a_dotted_abbreviation_before_a_dose_is_read_as_its_medicine(
    note: str, text: str, quotes: list[str] | None, status: LineStatus
) -> None:
    assert _check(note, text, quotes or [note]).status is status, (note, text)


@pytest.mark.parametrize(
    ("note", "text", "status"),
    [
        (
            "given at 8 a.m. 500 mg paracetamol",
            "Given at 8 a.m. 500 mg ibuprofen.",
            LineStatus.NO_SOURCE,
        ),
        (
            "at 10 p.m. 5 mg morphine given",
            "At 10 p.m. 5 mg hydromorphone given.",
            LineStatus.NO_SOURCE,
        ),
        (
            "PRN meds e.g. 500 mg paracetamol",
            "PRN meds e.g. 500 mg ibuprofen.",
            LineStatus.NO_SOURCE,
        ),
        ("insulin a.c. 4 units lispro", "Insulin a.c. 4 units glargine.", LineStatus.NO_SOURCE),
        (
            "heparin d.c. 5000 units enoxaparin started",
            "Heparin d.c. 5000 units dalteparin started.",
            LineStatus.NO_SOURCE,
        ),
        (
            "given at 8 a.m. 500 mg paracetamol",
            "Given at 8 a.m. 500 mg paracetamol.",
            LineStatus.SOURCE_FOUND,
        ),
        (
            "at 10 p.m. 5 mg morphine given",
            "At 10 p.m. 5 mg morphine given.",
            LineStatus.SOURCE_FOUND,
        ),
        (
            "PRN meds e.g. 500 mg paracetamol",
            "PRN meds e.g. 500 mg paracetamol.",
            LineStatus.SOURCE_FOUND,
        ),
        ("insulin a.c. 4 units lispro", "Insulin a.c. 4 units lispro.", LineStatus.SOURCE_FOUND),
        (
            "heparin d.c. 5000 units enoxaparin started",
            "Heparin d.c. 5000 units enoxaparin started.",
            LineStatus.SOURCE_FOUND,
        ),
        ("given p.c. 500 mg paracetamol", "Given p.c. 500 mg ibuprofen.", LineStatus.NO_SOURCE),
        ("given s.o.s. 500 mg paracetamol", "Given s.o.s. 500 mg ibuprofen.", LineStatus.NO_SOURCE),
        (
            "given a.s.a.p. 500 mg paracetamol",
            "Given a.s.a.p. 500 mg ibuprofen.",
            LineStatus.NO_SOURCE,
        ),
        (
            "PRN meds i.e. 500 mg paracetamol",
            "PRN meds i.e. 500 mg ibuprofen.",
            LineStatus.NO_SOURCE,
        ),
    ],
)
def test_a_dotted_word_that_is_no_medicine_leaves_the_dose_to_the_medicine_after_it(
    note: str, text: str, status: LineStatus
) -> None:
    # Each dotted word here is read back across its own stop, as "M.S." is, but is no medicine,
    # so the one written right after the dose is read.
    assert _check(note, text, [note]).status is status, (note, text)


@pytest.mark.parametrize(
    ("note", "text", "status"),
    [
        ("sorbitol 50 g PO given", "AC 50 g PO given.", LineStatus.NO_SOURCE),
        ("sorbitol 50 g via NGT", "Given AC 50 g via NGT.", LineStatus.NO_SOURCE),
        ("AC 50 g PO given", "AC 50 g PO given.", LineStatus.SOURCE_FOUND),
        ("paracetamol 500 mg given", "Given SOS 500 mg ibuprofen.", LineStatus.NO_SOURCE),
        ("paracetamol 500 mg given", "Ibuprofen SOS given.", LineStatus.NO_SOURCE),
        ("paracetamol 500 mg given", "Given asap 500 mg ibuprofen.", LineStatus.NO_SOURCE),
    ],
)
def test_an_abbreviation_that_names_a_medicine_undotted_is_still_compared(
    note: str, text: str, status: LineStatus
) -> None:
    # Only dotted "a.c." is before meals: "AC" is activated charcoal. "SOS" and "asap" are
    # frequencies in any spelling, read past like "stat", never where the read stops.
    assert _check(note, text, [note]).status is status, (note, text)


@pytest.mark.parametrize(
    ("note", "text", "status"),
    [
        ("A.S.A. 325 mg PO caplet given", "P.C.M. 325 mg PO caplet given.", LineStatus.NO_SOURCE),
        ("H.M. 2 mg slow IV push", "M.S. 2 mg slow IV push.", LineStatus.NO_SOURCE),
        (
            "H.M. 2 mg IV ondansetron 4 mg IV",
            "M.S. 2 mg IV ondansetron 4 mg IV.",
            LineStatus.NO_SOURCE,
        ),
        ("morphine 2 mg slow IV push", "M.S. 2 mg slow IV push.", LineStatus.SOURCE_FOUND),
        ("MS 2 mg IV, effective", "M.S. 2 mg IV effective.", LineStatus.SOURCE_FOUND),
        ("PCM 500 mg 1 caplet PO", "P.C.M. 500 mg caplet PO.", LineStatus.SOURCE_FOUND),
        ("PCM 500 mg PO for fever", "P.C.M. 500 mg PO fever.", LineStatus.SOURCE_FOUND),
    ],
)
def test_a_dotted_medicine_keeps_its_dose_whatever_word_follows_it(
    note: str, text: str, status: LineStatus
) -> None:
    # Only a dotted word that is plainly no medicine gives its dose away: "slow", "caplet" or
    # another medicine after the dose never takes it from "M.S." or "P.C.M.".
    assert _check(note, text, [note]).status is status, (note, text)


@pytest.mark.parametrize(
    ("note", "text", "status"),
    [
        ("paracetamol dose given this morning", "Ibuprofen am dose given.", LineStatus.NO_SOURCE),
        (
            "insulin glargine evening dose held",
            "Insulin lispro pm dose held.",
            LineStatus.NO_SOURCE,
        ),
        (
            "given at 8 AM 500 mg paracetamol",
            "Given at 8 AM 500 mg ibuprofen.",
            LineStatus.NO_SOURCE,
        ),
        (
            "given at 10 pm 5 mg morphine",
            "Given at 10 pm 5 mg hydromorphone.",
            LineStatus.NO_SOURCE,
        ),
        (
            "heparin 1000 units/hr from 10 pm",
            "Heparin from 10 pm @ 1000 units/hr.",
            LineStatus.SOURCE_FOUND,
        ),
        (
            "paracetamol 500 mg given 8 am",
            "Given 8 am x 500 mg paracetamol.",
            LineStatus.SOURCE_FOUND,
        ),
    ],
)
def test_am_and_pm_are_times_that_hide_no_medicine(
    note: str, text: str, status: LineStatus
) -> None:
    # Read past before a dose or a verb, and never a medicine or a measure's label.
    assert _check(note, text, [note]).status is status, (note, text)


def test_a_dotted_abbreviation_before_a_dose_still_matches_the_same_abbreviation_undotted() -> None:
    assert _check("PCM 500 mg PO", "P.C.M. 500 mg given.", ["PCM 500 mg PO"]).status is (
        LineStatus.SOURCE_FOUND
    )


def test_a_capital_frequency_after_a_dotted_route_is_flagged() -> None:
    # A cost accepted: "P.O. Daily" reads as the start of a new sentence, so the note's "Daily"
    # is a clause of its own and gives the 500 no frequency.
    _flagged("Metformin 500 mg P.O. Daily", "Metformin 500 mg daily.")


@pytest.mark.parametrize(
    "text", ["Sodium chloride 20 mEq PO given.", "Given 20 mEq sodium chloride PO."]
)
def test_sodium_chloride_is_never_sourced_to_potassium_chloride(text: str) -> None:
    note = "KCl 20 mEq PO given"
    assert _check(note, text, [note]).status is LineStatus.NO_SOURCE
    note = "sodium chloride 20 mEq PO given"
    assert _check(note, text, [note]).status is LineStatus.SOURCE_FOUND


def _said(note: str, text: str, quote: str | None = None) -> LineStatus:
    return _check(note, text, [note if quote is None else quote]).status


@pytest.mark.parametrize(
    ("note", "text"),
    [
        ("paracetamol 500 mg held for vomiting", "Paracetamol 500 mg given."),
        ("paracetamol 500 mg refused", "Paracetamol 500 mg PO given."),
        ("paracetamol not given", "Paracetamol given."),
        ("paracetamol 500 mg was not yet given", "Paracetamol 500 mg given."),
        ("No paracetamol given this shift", "Paracetamol given."),
        ("di pa given ang paracetamol", "Paracetamol given."),
        ("metoprolol withheld for HR 52", "Metoprolol given."),
        ("Metformin held, insulin given", "Insulin held."),
        ("Metformin held, insulin given", "Metformin given."),
        ("paracetamol given", "Paracetamol held."),
        ("paracetamol given", "Paracetamol refused."),
        ("paracetamol given", "Paracetamol not given."),
        ("paracetamol refused", "Paracetamol held."),
        ("paracetamol held", "Paracetamol refused."),
        ("MS 2 mg IV held", "Morphine 2 mg IV given."),
    ],
)
def test_a_medicine_said_to_have_another_status_than_the_note_says_is_flagged(
    note: str, text: str
) -> None:
    assert _said(note, text) is LineStatus.NO_SOURCE


@pytest.mark.parametrize(
    ("note", "text"),
    [
        ("paracetamol 500 mg given", "Paracetamol 500 mg given."),
        ("gave paracetamol 500 mg", "Paracetamol 500 mg administered."),
        ("paracetamol 500 mg held for vomiting", "Paracetamol 500 mg held."),
        ("paracetamol 500 mg held for vomiting", "Paracetamol 500 mg not given."),
        ("paracetamol refused", "Paracetamol not given."),
        ("paracetamol not given", "Paracetamol held."),
        ("paracetamol not given", "Paracetamol was not given."),
        ("metoprolol withheld for HR 52", "Metoprolol held."),
        ("Metformin held, insulin given", "Metformin held and insulin given."),
        ("paracetamol held at 0800, paracetamol given at 1200", "Paracetamol given."),
        ("pain not relieved, paracetamol given", "Paracetamol given."),
        ("Not NPO, paracetamol given", "Paracetamol given."),
        ("refused breakfast, paracetamol given", "Paracetamol given."),
        # No giving verb, or a verb the code can't read: as before.
        ("paracetamol 500 mg PO", "Paracetamol 500 mg given."),
        ("pinainom ng paracetamol 500 mg", "Paracetamol 500 mg given."),
        ("ayaw uminom ng paracetamol", "Paracetamol refused."),
        ("ceftriaxone 1 g to be given at 2200", "Ceftriaxone 1 g given."),
        ("ceftriaxone 1 g to be given at 2200", "Ceftriaxone 1 g to be given."),
    ],
)
def test_a_line_with_the_notes_status_or_none_to_compare_passes(note: str, text: str) -> None:
    assert _said(note, text) is not LineStatus.NO_SOURCE


def test_a_status_is_read_in_the_note_even_when_the_quote_starts_after_the_not() -> None:
    assert _said("paracetamol not given", "Paracetamol given.", "given") is LineStatus.NO_SOURCE


@pytest.mark.parametrize(
    "note",
    [
        "paracetamol 500 mg held",
        "paracetamol 500 mg, held for vomiting",
        "paracetamol 500 mg. Refused.",
    ],
)
def test_a_quote_that_stops_right_before_the_verb_does_not_hide_it(note: str) -> None:
    assert _said(note, "Paracetamol 500 mg given.", "paracetamol 500 mg") is LineStatus.NO_SOURCE
    assert _said(note, "Paracetamol 500 mg due.", "paracetamol 500 mg") is LineStatus.SOURCE_FOUND


def test_a_verb_further_on_than_the_next_clause_is_not_read_past_the_quote() -> None:
    note = "paracetamol 500 mg at 0800, T 37.2, asleep, refused"
    assert _said(note, "Paracetamol 500 mg given.", "paracetamol 500 mg at 0800") is (
        LineStatus.SOURCE_FOUND
    )


def test_an_edited_line_with_the_wrong_status_is_flagged() -> None:
    note = "paracetamol held"
    line = _check(note, "Paracetamol held.", [note])
    assert recheck_line(line, "Paracetamol given.", prepare(note), PH).status is (
        LineStatus.NO_SOURCE
    )


@pytest.mark.parametrize(
    ("note", "text", "status"),
    [
        ("paracetamol 500 mg IV wasn't given", "Paracetamol given.", LineStatus.NO_SOURCE),
        ("metoprolol held given low BP", "Metoprolol given.", LineStatus.NO_SOURCE),
        ("metoprolol held given low BP", "Metoprolol held.", LineStatus.SOURCE_FOUND),
        (
            "Refused paracetamol earlier, given at 1200",
            "Paracetamol given.",
            LineStatus.SOURCE_FOUND,
        ),
    ],
)
def test_the_status_of_a_medicine_is_read_from_its_own_verb(
    note: str, text: str, status: LineStatus
) -> None:
    assert _said(note, text) is status


@pytest.fixture
def kcl_is_potassium(monkeypatch: pytest.MonkeyPatch) -> None:
    """The link a glossary entry for "KCl" makes, so these tests don't depend on the word list
    holding one."""
    linked = dict(drug_words_module._linked())  # pyright: ignore[reportPrivateUsage]
    for one, other in (("kcl", "potassium"), ("potassium", "kcl")):
        linked[one] = linked.get(one, frozenset()) | {other}
    monkeypatch.setattr(drug_words_module, "_linked", lambda: linked)


@pytest.mark.parametrize(
    ("note", "text"),
    [
        ("potassium chloride 20 mEq IV given", "Potassium phosphate 20 mEq IV given."),
        ("KCl 20 mEq IV given", "Potassium phosphate 20 mEq IV given."),
        ("potassium phosphate 20 mmol IV given", "KCl 20 mmol IV given."),
        ("calcium gluconate 1 g IV given", "Calcium chloride 1 g IV given."),
        ("sodium bicarbonate 50 mEq IV given", "Sodium chloride 50 mEq IV given."),
        ("sodium chloride 50 mEq IV given", "Sodium bicarbonate 50 mEq IV given."),
    ],
)
@pytest.mark.usefixtures("kcl_is_potassium")
def test_one_salt_of_a_medicine_never_sources_another(note: str, text: str) -> None:
    assert _said(note, text) is LineStatus.NO_SOURCE


@pytest.mark.parametrize(
    ("note", "text"),
    [
        ("KCl 20 mEq IV given", "Potassium chloride 20 mEq IV given."),
        ("potassium chloride 20 mEq IV given", "KCl 20 mEq IV given."),
        ("morphine sulfate 2 mg IV given", "Morphine sulphate 2 mg IV given."),
        ("tramadol hydrochloride 50 mg IV given", "Tramadol HCl 50 mg IV given."),
        # A side that writes no salt: as before.
        ("morphine 2 mg IV given", "Morphine sulfate 2 mg IV given."),
        ("morphine sulfate 2 mg IV given", "Morphine 2 mg IV given."),
        # One of the salts the note writes for that medicine.
        (
            "potassium chloride 20 mEq IV given, potassium phosphate 15 mmol IV given",
            "Potassium phosphate 15 mmol IV given.",
        ),
        # Another medicine's salt, and a salt that is a lab result beside no medicine word.
        ("morphine sulfate 2 mg, hydroxyzine HCl 25 mg", "Morphine sulfate 2 mg."),
    ],
)
@pytest.mark.usefixtures("kcl_is_potassium")
def test_the_same_salt_or_none_is_no_finding(note: str, text: str) -> None:
    assert _said(note, text) is LineStatus.SOURCE_FOUND


@pytest.mark.parametrize(
    ("note", "text", "status"),
    [
        # The dose is written under the medicine's other name, a reading under the line's own.
        ("morphine level 3.1, MS 2 mg IV given", "Morphine 2 mg IV given.", None),
        ("morphine 1 mg IV, MS 2 mg IV given", "Morphine 2 mg IV given.", None),
        ("morphine level 3.1, MS 2 mg IV given", "Morphine 4 mg IV given.", "4"),
        ("morphine level 3.1, MS 2 mg IV given", "Morphine 3.1 mg IV given.", "3.1"),
    ],
)
def test_a_dose_may_be_written_under_the_medicines_other_name(
    note: str, text: str, status: str | None
) -> None:
    line = _check(note, text, [note])
    wrong = [mismatch.draft_text for mismatch in line.number_mismatches]
    assert wrong == ([] if status is None else [status])
    if status is None:
        assert line.status is LineStatus.SOURCE_FOUND


@pytest.mark.usefixtures("kcl_is_potassium")
def test_a_potassium_level_does_not_flag_the_kcl_dose_beside_it() -> None:
    note = "potassium 3.1, KCl 20 mEq given"
    assert _said(note, "Potassium 3.1, potassium chloride 20 mEq given.") is (
        LineStatus.SOURCE_FOUND
    )


def test_a_bed_number_is_no_not() -> None:
    assert _said("Bed no 4 paracetamol given", "Paracetamol given.") is LineStatus.SOURCE_FOUND


@pytest.mark.parametrize(
    "note",
    [
        "metoprolol 50 mg PO due, held for HR 52",
        "metoprolol 50 mg PO, not given, HR 52",
        "metoprolol 50 mg PO. Held for HR 52.",
        "metoprolol 50 mg PO, pt refused",
        "metoprolol 50 mg PO (held, HR 52)",
        "metoprolol 50 mg PO due 0800\nheld for HR 52",
        "metoprolol 50 mg PO due 0800. HR 52, BP 90/60, MD informed, held",
        "metoprolol 50 mg PO due, dose not given",
        "metoprolol 50 mg PO due, med held for HR 52",
        "metoprolol 50 mg PO due, pt refused to take it",
        "metoprolol 50 mg PO due, wasn't given",
        "metoprolol 50 mg, losartan 50 mg due, both held",
        "metoprolol 50 mg and losartan 50 mg due. All meds held for BP 80/50.",
        "Metoprolol due at 0800, held for HR 52",
        "Held for HR 52, metoprolol 50 mg PO",
        "pt refused to take metoprolol 50 mg",
        "pt refused taking metoprolol 50 mg",
        "pt refusing metoprolol 50 mg",
        "pt refuses metoprolol 50 mg",
        "pt did not take metoprolol 50 mg",
        "pt didn't take his metoprolol 50 mg",
        "metoprolol 50 mg not taken",
        "All due meds given except metoprolol (50 mg), HR 52",
        "all meds given except for metoprolol 50 mg",
        "AM meds given without metoprolol 50 mg, HR 52",
        "metoprolol 50 mg held. Paracetamol 500 mg PO. Given at 0800.",
        "metoprolol 50 mg PO for HTN held",
        "metoprolol 50 mg PO held secondary to HR 52",
        "metoprolol 50 mg - not given yet",
        "metoprolol 50 mg PO, pt would not take it",
        "metoprolol 50 mg PO due.\n\nHeld for HR 52.",
        "metoprolol 50 mg PO and losartan 50 mg PO held",
        "amlodipine 5 mg, metoprolol 50 mg and losartan 50 mg held",
        "held losartan 50 mg, metoprolol 50 mg and amlodipine 5 mg",
        "metoprolol 50 mg & losartan 50 mg due, held",
    ],
)
def test_given_never_passes_for_a_medicine_held_or_refused_in_another_clause(note: str) -> None:
    assert _said(note, "Metoprolol given.") is LineStatus.NO_SOURCE
    assert _said(note, "Metoprolol 50 mg PO, given at the bedside.") is LineStatus.NO_SOURCE


@pytest.mark.parametrize(
    ("note", "text"),
    [
        ("metoprolol 50 mg PO, given at 0800", "Metoprolol 50 mg PO held."),
        ("metoprolol 50 mg PO held for HR 52", "Metoprolol 50 mg PO, given."),
        ("metoprolol 50 mg PO held for HR 52", "Metoprolol 50 mg PO due. Given."),
        ("metoprolol 50 mg PO due, held for HR 52", "Metoprolol 50 mg PO refused."),
        ("All meds refused except paracetamol 500 mg", "Paracetamol 500 mg refused."),
        ("pt refused to take paracetamol 500 mg", "Patient refused to take ibuprofen 500 mg."),
        ("pt refused to take paracetamol", "Patient refused to take ibuprofen."),
    ],
)
def test_another_wrong_status_across_clauses_is_flagged(note: str, text: str) -> None:
    assert _said(note, text) is LineStatus.NO_SOURCE


@pytest.mark.parametrize(
    ("note", "text"),
    [
        ("metoprolol 50 mg PO due, held for HR 52", "Metoprolol 50 mg PO held for HR 52."),
        ("metoprolol 50 mg PO due, held for HR 52", "Metoprolol 50 mg PO due, held for HR 52."),
        ("metoprolol 50 mg PO due, held for HR 52", "Metoprolol 50 mg not given, HR 52."),
        ("metoprolol 50 mg PO, pt refused", "Patient refused metoprolol 50 mg PO."),
        ("pt refused to take metoprolol 50 mg", "Patient refused to take metoprolol 50 mg."),
        ("pt did not take metoprolol 50 mg", "Metoprolol 50 mg not given."),
        ("metoprolol 50 mg PO, given at 0800", "Metoprolol 50 mg PO given at 0800."),
        ("metoprolol 50 mg PO. Given at 0800.", "Metoprolol 50 mg PO, given at 0800."),
        ("All due meds given except metoprolol (50 mg), HR 52", "Metoprolol not given, HR 52."),
        ("All due meds given except metoprolol, HR 52", "Metoprolol held, other meds given."),
        ("No meds given except paracetamol 500 mg", "Paracetamol 500 mg given."),
        ("All meds refused except paracetamol 500 mg", "Paracetamol 500 mg given."),
        # Given after all.
        ("paracetamol 500 mg refused at 0800, given at 1200", "Paracetamol 500 mg given at 1200."),
        (
            "metoprolol 50 mg, held at 0800. HR 70, given at 1000.",
            "Metoprolol 50 mg given at 1000.",
        ),
        # What was refused or held is no medicine, or another one.
        ("paracetamol 500 mg PO at 1200. Breakfast offered, refused.", "Paracetamol 500 mg given."),
        ("paracetamol 500 mg PO at 1200, refused to eat", "Paracetamol 500 mg given."),
        ("paracetamol 500 mg PO at 1200. NGT feeding held.", "Paracetamol 500 mg given."),
        ("paracetamol 500 mg PO given 1200. Pt refused.", "Paracetamol 500 mg given."),
        ("paracetamol 500 mg PO given without relief", "Paracetamol 500 mg given."),
        ("paracetamol 500 mg given, other meds held", "Paracetamol 500 mg given."),
        ("metoprolol 50 mg held for HR 52. losartan 50 mg, given", "Losartan 50 mg given."),
        ("metoprolol 50 mg held for HR 52. losartan 50 mg, given", "Metoprolol 50 mg held."),
        ("losartan 50 mg PO 0800. Metoprolol due, held for HR 52", "Losartan 50 mg given."),
        ("metoprolol 50 mg held and losartan 50 mg given", "Losartan 50 mg given."),
        ("losartan 50 mg given and metoprolol 50 mg held", "Losartan 50 mg given."),
        ("losartan 50 mg, metoprolol 50 mg held", "Losartan 50 mg given."),
        ("BP not taken, paracetamol 500 mg PO", "Paracetamol 500 mg given."),
        ("paracetamol 500 mg PO at 1200. BP 120/80, not taken again.", "Paracetamol 500 mg given."),
        ("paracetamol 500 mg PO, to be given at 1200", "Paracetamol 500 mg given."),
    ],
)
def test_a_line_with_the_status_of_its_own_medicine_passes(note: str, text: str) -> None:
    assert _said(note, text) is LineStatus.SOURCE_FOUND


@pytest.mark.parametrize(
    ("note", "text"),
    [
        ("calcium gluconate 1 g IV given", "Potassium gluconate 1 g IV given."),
        ("calcium gluconate 1 g IV given", "Magnesium gluconate 1 g IV given."),
        ("Ca gluconate 1 g IV given", "Potassium gluconate 1 g IV given."),
        ("sodium bicarbonate 50 mEq IV given", "Potassium bicarbonate 50 mEq IV given."),
        ("potassium bicarbonate 25 mEq PO given", "Sodium bicarbonate 25 mEq PO given."),
        ("calcium carbonate 500 mg PO given", "Lithium carbonate 500 mg PO given."),
        ("aluminum hydroxide 30 mg PO given", "Magnesium hydroxide 30 mg PO given."),
        ("piperacillin tazobactam 4.5 g IV given", "Ceftolozane tazobactam 4.5 g IV given."),
        ("piperacillin/tazobactam 4.5 g IV given", "Ceftolozane-tazobactam 4.5 g IV given."),
        ("ampicillin sulbactam 1.5 g IV given", "Cefoperazone sulbactam 1.5 g IV given."),
        ("amoxicillin clavulanate 625 mg PO given", "Ticarcillin clavulanate 625 mg PO given."),
        ("oxycodone acetaminophen 1 tab PO given", "Hydrocodone acetaminophen 1 tab PO given."),
        ("losartan hydrochlorothiazide 1 tab given", "Lisinopril hydrochlorothiazide 1 tab given."),
        ("regular insulin 10 units SC given", "NPH insulin 10 units SC given."),
        ("10 units insulin lispro SC given", "10 units insulin glargine SC given."),
        # With no dose, and in a line of its own verb.
        ("given sodium bicarbonate", "Given potassium bicarbonate."),
        ("calcium gluconate given", "Potassium gluconate given."),
    ],
)
def test_a_medicine_that_shares_only_its_second_word_is_another_one(note: str, text: str) -> None:
    assert _said(note, text) is LineStatus.NO_SOURCE


@pytest.mark.parametrize(
    "text", ["Calcium gluconate 2 g IV given.", "Potassium gluconate 1 g IV given."]
)
def test_a_dose_is_matched_with_the_whole_name_of_its_medicine(text: str) -> None:
    note = "calcium gluconate 1 g IV given, potassium gluconate 2 g IV given"
    assert _said(note, text) is LineStatus.NUMBER_MISMATCH


@pytest.mark.parametrize(
    ("note", "text"),
    [
        ("calcium gluconate 1 g IV given", "Calcium gluconate 1 g IV given."),
        ("Ca gluconate 1 g IV given", "Calcium gluconate 1 g IV given."),
        ("Na bicarbonate 50 mEq IV given", "Sodium bicarbonate 50 mEq IV given."),
        ("calcium gluconate 1 g IV, potassium gluconate 2 g PO", "Potassium gluconate 2 g PO."),
        ("piperacillin-tazobactam 4.5 g IV given", "Piperacillin/tazobactam 4.5 g IV given."),
        ("piperacilin tazobactam 4.5 g IV given", "Piperacillin tazobactam 4.5 g IV given."),
        ("pip tazobactam 4.5 g IV given", "Piperacillin tazobactam 4.5 g IV given."),
        # A side that writes one word only.
        ("bicarbonate 50 mEq IV given", "Sodium bicarbonate 50 mEq IV given."),
        ("sodium bicarbonate 50 mEq IV given", "Infused bicarbonate 50 mEq IV."),
        ("hooked bicarbonate 50 mEq IV", "Infused bicarbonate 50 mEq IV."),
        ("insulin 10 units SC given", "Given 10 units insulin SC."),
        ("regular insulin 10 units SC given", "Insulin 10 units SC given."),
        ("isophane insulin 10 units SC given", "NPH insulin 10 units SC given."),
        ("fever 38.5, paracetamol 500 mg PO given", "Oral paracetamol 500 mg given."),
    ],
)
def test_the_same_medicine_by_its_two_words_or_one_passes(note: str, text: str) -> None:
    line = _check(note, text, [note])
    assert (line.status, line.number_mismatches) == (LineStatus.SOURCE_FOUND, [])


@pytest.mark.parametrize(
    ("note", "text", "status"),
    [
        ("NaCl tab 1 g PO given", "Sodium chloride tab 1 g PO given.", LineStatus.SOURCE_FOUND),
        ("sodium chloride tab 1 g PO given", "NaCl tab 1 g PO given.", LineStatus.SOURCE_FOUND),
        ("NaHCO3 50 mEq IV given", "Sodium bicarbonate 50 mEq IV given.", LineStatus.SOURCE_FOUND),
        ("NaCl tab 1 g PO given", "Sodium bicarbonate tab 1 g PO given.", LineStatus.NO_SOURCE),
        ("NaCl tab 1 g PO given", "Potassium chloride tab 1 g PO given.", LineStatus.NO_SOURCE),
        ("NaHCO3 50 mEq IV given", "Potassium bicarbonate 50 mEq IV given.", LineStatus.NO_SOURCE),
        ("KCl 20 mEq PO given", "NaCl 20 mEq PO given.", LineStatus.NO_SOURCE),
    ],
)
def test_a_formula_is_its_medicine(note: str, text: str, status: LineStatus) -> None:
    assert _said(note, text) is status


@pytest.mark.parametrize(
    ("note", "text", "wrong"),
    [
        ("paracetamol 500 mg PO given at 10:00 AM", "Paracetamol given at 10:00 PM.", "10:00 PM"),
        ("paracetamol 500 mg PO given at 8 AM", "Paracetamol given at 8 PM.", "8 PM"),
        ("paracetamol 500 mg PO given at 0800", "Paracetamol given at 8:00 PM.", "8:00 PM"),
        ("paracetamol 500 mg PO given at 2000", "Paracetamol given at 8 AM.", "8 AM"),
        ("given at 0800, RR 28", "Given at 08:28.", "08:28"),
        ("18 Nov 2026: given at 0900", "Given at 18:00.", "18:00"),
        ("UO 1800", "Voided at 18:00.", "18:00"),
        ("turned 8-9 PM", "Turned 8-9 AM.", "9 AM"),
        ("NPO from 12MN", "NPO from 12 noon.", "12 noon"),
        ("seen at 9:00, 18 Nov", "Seen on 9 Nov.", "9 Nov"),
    ],
)
def test_a_wrong_time_or_date_is_one_finding_over_all_of_it(
    note: str, text: str, wrong: str
) -> None:
    line = _check(note, text, [note])
    assert line.status is LineStatus.NUMBER_MISMATCH
    assert [m.draft_text for m in line.number_mismatches] == [wrong]


def test_a_time_twelve_hours_off_offers_the_notes_time() -> None:
    note = "paracetamol 500 mg PO given at 10:00 AM"
    line = _check(note, "Paracetamol given at 10:00 PM.", [note])
    (mismatch,) = line.number_mismatches
    assert (mismatch.draft_text, mismatch.note_text) == ("10:00 PM", "10:00 AM")
    assert mismatch.note_span == Span(start=31, end=39)


@pytest.mark.parametrize(
    ("note", "text"),
    [
        ("paracetamol 500 mg PO given at 10:00 AM", "Paracetamol 500 mg PO given at 10 AM."),
        ("paracetamol 500 mg PO given at 10:00 AM", "Paracetamol 500 mg PO given at 10:00."),
        ("paracetamol 500 mg PO given at 10:00", "Paracetamol 500 mg PO given at 10:00 PM."),
        ("paracetamol 500 mg PO given at 8", "Paracetamol 500 mg PO given at 8 PM."),
        ("paracetamol 500 mg PO given @ 2000", "Paracetamol 500 mg PO given at 8:00 PM."),
        ("ROD informed 1805", "ROD informed at 18:05."),
        ("ROD informed 1805", "ROD informed at 6:05 PM."),
        ("ROD informed 18:05", "ROD informed 1805."),
        ("PNSS started 1430", "PNSS started at 14:30."),
        ("CBC sent 1400", "CBC sent at 14:00."),
        ("FC inserted 1600", "Foley catheter inserted at 16:00."),
        ("turned 1400/1600/1800", "Turned at 14:00, 16:00 and 18:00."),
        ("NPO from 12MN", "NPO from 00:00."),
        ("NPO post midnight", "NPO after 12:00 AM."),
        ("turned 8-9 AM", "Turned 8-9 AM."),
        ("BP stable 0100-0500", "BP stable from 01:00 to 05:00."),
        ("dilution 1:20 given", "Dilution 1:20 given."),
        ("admitted 18 nov, seen 0900", "Admitted 18 Nov, seen at 09:00."),
    ],
)
def test_the_notes_time_in_any_spelling_passes(note: str, text: str) -> None:
    line = _check(note, text, [note])
    assert (line.status, line.number_mismatches) == (LineStatus.SOURCE_FOUND, [])


@pytest.mark.parametrize(
    ("note", "text"),
    [
        # a reading right after or before the verb is why, not what
        ("metoprolol 25 mg PO held BP 88/50", "Metoprolol 25 mg PO given."),
        ("insulin lispro 6 units SC not given CBG 62", "Insulin lispro 6 units SC given."),
        ("morphine 2 mg IV held RR 9, sedated", "Morphine 2 mg IV given."),
        ("digoxin 0.25 mg held HR: 48", "Digoxin 0.25 mg given."),
        ("insulin lispro 6 units SC due, CBG 62 so held", "Insulin lispro 6 units SC given."),
        ("warfarin 5 mg tonight: INR 4.2 so held", "Warfarin 5 mg given."),
        ("metoprolol 25 mg PO, HR 48 kaya held", "Metoprolol 25 mg PO given."),
        ("metoprolol 25 mg PO, HR 48, therefore held", "Metoprolol 25 mg PO given."),
        ("metoprolol 25 mg PO, BP 88/50 - held", "Metoprolol 25 mg PO given."),
        ("metoprolol 25 mg PO due, nahihilo kaya held", "Metoprolol 25 mg PO given."),
        # each medicine before its own verb
        ("metoprolol 25 mg held losartan 50 mg given", "Metoprolol 25 mg given."),
        ("metoprolol 25 mg held losartan 50 mg given", "Losartan 50 mg held."),
        # other forms of the verbs
        ("Did not give metoprolol 25 mg HR 48", "Metoprolol 25 mg given."),
        ("pt refuse metoprolol 25 mg", "Metoprolol 25 mg given."),
    ],
)
def test_held_or_refused_is_read_past_its_reason(note: str, text: str) -> None:
    assert _said(note, text) is LineStatus.NO_SOURCE


@pytest.mark.parametrize(
    ("note", "text"),
    [
        ("metoprolol 25 mg held losartan 50 mg given", "Metoprolol 25 mg held, losartan given."),
        ("held metoprolol 25 mg gave losartan 50 mg", "Losartan 50 mg given, metoprolol held."),
        # something else was refused or held
        (
            "ondansetron 4 mg IV given 1400 for nausea. Offered crackers, pt refused",
            "Ondansetron 4 mg IV given at 14:00 for nausea.",
        ),
        ("ondansetron 4 mg IV at 1400. Shower offered, pt refused", "Ondansetron 4 mg IV given."),
        ("ketorolac 30 mg IV. Encouraged ambulation, refused", "Ketorolac 30 mg IV given."),
        ("cefuroxime 750 mg IV. IV reinsertion attempted, refused", "Cefuroxime 750 mg IV given."),
        ("insulin 4 units SC at 0600. Later pt refused CBG", "Insulin 4 units SC given at 06:00."),
        ("insulin 4 units SC at 0600. CBG refused at 1100", "Insulin 4 units SC given at 06:00."),
        ("heparin 5000 units SC. Pressure held on site", "Heparin 5000 units SC given."),
    ],
)
def test_what_else_was_held_or_refused_is_not_the_medicine(note: str, text: str) -> None:
    assert _said(note, text) is LineStatus.SOURCE_FOUND


@pytest.mark.parametrize(
    "note",
    [
        "metoprolol 25 mg PO due. Offered twice, pt refused",
        "metoprolol 25 mg PO offered, refused",
        "offered metoprolol 25 mg PO, pt refused",
        "metoprolol 25 mg PO due, encouraged to take it, refused",
    ],
)
def test_a_medicine_offered_and_refused_was_not_given(note: str) -> None:
    assert _said(note, "Metoprolol 25 mg PO given.") is LineStatus.NO_SOURCE


@pytest.mark.parametrize(
    ("note", "text", "passes"),
    [
        ("Foley inserted 1115 pm, clear urine", "Foley inserted at 11:15 PM.", True),
        ("Foley inserted 1115 pm, clear urine", "Foley inserted at 23:15.", True),
        ("Foley inserted 1115 pm, clear urine", "Foley inserted at 11:15 AM.", False),
        ("pt fell 1230 am, MD notified 1235 am", "Pt fell at 12:30 AM.", True),
        ("pt fell 1230 am, MD notified 1235 am", "Pt fell at 12:30 PM.", False),
        ("seen by MD at 930 pm", "Seen by MD at 21:30.", True),
        ("seen by MD at 930 pm", "Seen by MD at 9:30 AM.", False),
        ("metformin 500 pm dose given", "Metformin 500 PM dose given.", True),
        # times after "am" and a dash or a slash
        ("dialysis 7am-11am, UF 2L", "Dialysis 7 AM to 11 AM, UF 2 L.", True),
        ("dialysis 7am-11am, UF 2L", "Dialysis 7 AM to 11 PM, UF 2 L.", False),
        ("neb given 8am/2pm/8pm", "Neb given at 8 AM, 2 PM and 8 PM.", True),
        # US short forms, in a note only
        ("morphine 2 mg IV given 10p for pain", "Morphine 2 mg IV given at 10 PM for pain.", True),
        ("morphine 2 mg IV given 10p for pain", "Morphine 2 mg IV given at 10 AM for pain.", False),
        ("sitter 7a-7p", "Sitter from 7 AM to 7 PM.", True),
        ("seen 9:30a", "Seen at 09:30.", True),
        # midnight and noon
        ("rounds done 2400H", "Rounds done at 12 MN.", True),
        ("rounds done 2400H", "Rounds done at 00:00.", True),
        ("NPO after MN for FBS", "NPO after midnight for FBS.", True),
        ("NPO after MN for FBS", "NPO after noon for FBS.", False),
        ("NPO simula tanghali", "NPO since noon.", True),
        # a date beside a time
        ("BMP sent 27 Nov 0900", "BMP sent 27 Nov 9 AM.", True),
        ("warfarin due 18 Nov 1930H", "Warfarin due 18 Nov at 19:30.", True),
    ],
)
def test_short_spellings_of_times_are_read_as_their_half_of_the_day(
    note: str, text: str, passes: bool
) -> None:
    line = _check(note, text, [note])
    wanted = LineStatus.SOURCE_FOUND if passes else LineStatus.NUMBER_MISMATCH
    assert line.status is wanted, line.number_mismatches


@pytest.mark.parametrize(
    ("note", "text"),
    [
        ("venous lactate 3.2 mmol/L, ROD aware", "Serum lactate 3.2 mmol/L, ROD aware."),
        ("ABG bicarb 16", "Serum bicarbonate 16."),
        ("repeat lactate 2.1", "Latest lactate 2.1."),
        ("Al hydroxide 30 mL PO given", "Aluminum hydroxide 30 mL PO given."),
        ("atorvastatin calcium 40 mg PO given", "Atorvastatin 40 mg PO given."),
        ("enoxaparin 40 mg SC to be given 0900", "Enoxaparin 40 mg SC to be given at 09:00."),
    ],
)
def test_the_same_thing_named_another_way_passes(note: str, text: str) -> None:
    assert _said(note, text) is LineStatus.SOURCE_FOUND


@pytest.mark.parametrize(
    ("note", "text"),
    [
        ("quetiapine fumarate 25 mg PO given", "Bisoprolol fumarate 25 mg PO given."),
        ("atorvastatin calcium 40 mg PO given", "Rosuvastatin calcium 40 mg PO given."),
        ("sodium phosphate enema 118 mL given", "Potassium phosphate enema 118 mL given."),
        ("calcium 500 mg PO given", "Atorvastatin 500 mg PO given."),
    ],
)
def test_another_medicine_with_the_same_salt_is_flagged(note: str, text: str) -> None:
    assert _said(note, text) is LineStatus.NO_SOURCE


def test_a_long_list_of_medicines_and_verbs_is_read_in_good_time() -> None:
    note = "metoprolol 50 mg, " + "amlodipine 5 mg, " * 120 + "and losartan 5 mg " + "held, " * 120
    start = time.perf_counter()
    assert _said(note, "Metoprolol 50 mg given.") is LineStatus.NO_SOURCE
    assert time.perf_counter() - start < 2


@pytest.mark.parametrize(
    ("note", "text", "passes"),
    [
        ("metoprolol 25 mg PO held O2 sat 84%", "Metoprolol 25 mg PO given.", False),
        ("ferrous fumarate 1 tab given", "Ferrous sulfate 1 tab given.", False),
        # words beside a verb that are no medicine
        (
            "paracetamol 500 mg PO given 1945",
            "Paracetamol 500 mg PO had been given at 19:45.",
            True,
        ),
        ("losartan 50 mg PO due 0800", "Losartan 50 mg PO needs to be given at 08:00.", True),
        (
            "tramadol 50 mg IV 1350, cefuroxime 750 mg IV 1400",
            "Tramadol 50 mg IV at 13:50 and cefuroxime 750 mg IV at 14:00, both given.",
            True,
        ),
        (
            "18 Nov: paracetamol 500 mg PO 1945",
            "Paracetamol 500 mg PO given 18 Nov at 19:45.",
            True,
        ),
        ("18 Nov: paracetamol 500 mg PO 1945", "Ibuprofen 500 mg PO given 18 Nov at 19:45.", False),
        # a procedure refused
        ("ondansetron 4 mg IV 1400. For CT scan, pt refused", "Ondansetron 4 mg IV given.", True),
        # three digits and a dot
        ("seen by Dr 830am", "Seen by Dr at 8:30 AM.", True),
        ("paracetamol given at 6.30 pm", "Paracetamol given at 18:30.", True),
        ("seen by Dr 830am", "Seen by Dr at 8:30 PM.", False),
    ],
)
def test_words_beside_a_verb_or_a_time_are_read_for_what_they_are(
    note: str, text: str, passes: bool
) -> None:
    assert (_said(note, text) is LineStatus.SOURCE_FOUND) is passes
