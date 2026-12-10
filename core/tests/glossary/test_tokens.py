"""Splitting a redacted note into the tokens the glossary is matched against. SYNTHETIC notes."""

import re

import pytest
from nursing_core.demo import load_demo_cases
from nursing_core.glossary.seed import load_glossary
from nursing_core.glossary.tokens import (
    PLACEHOLDER,
    find_form,
    is_title,
    note_tokens,
)
from nursing_core.pipeline.redact import redact

TEODORA = load_demo_cases()[1].patient


def words(text: str) -> list[str]:
    return [t.text for t in note_tokens(text)]


def test_tokens_carry_code_point_offsets_into_the_text() -> None:
    text = "pt  nahihilo, PR 88."
    for token in note_tokens(text):
        assert text[token.start : token.end] == token.text
    assert words(text) == ["pt", "nahihilo", "PR", "88."]


def test_special_forms_stay_tokens() -> None:
    assert words("c/o dizziness @ 0800 SpO2 95%") == [
        "c/o",
        "dizziness",
        "@",
        "0800",
        "SpO2",
        "95%",
    ]


def test_a_hash_or_percent_glued_to_a_number_is_split_off() -> None:
    assert words("wt 176# IVF #2") == ["wt", "176", "#", "IVF", "#", "2"]
    assert words("SpO2 95%RA") == ["SpO2", "95%", "RA"]


def test_punctuation_around_a_word_is_not_part_of_it() -> None:
    assert words("(PR), RR; BP") == ["PR", "RR", "BP"]


def test_placeholders_are_skipped_and_the_pattern_matches_what_redact_makes() -> None:
    redacted = redact("Teodora Dimaculangan, anak na si Ramil, Lola Dora, BP 110/70", TEODORA).text
    assert PLACEHOLDER.findall(redacted)  # redact really produced placeholders
    assert all(PLACEHOLDER.fullmatch(p) for p in PLACEHOLDER.findall(redacted))
    assert PLACEHOLDER.findall(redacted) == re.findall(r"\[[A-Z_]+_\d+\]", redacted)
    assert words(redacted) == ["anak", "na", "si", "BP", "110/70"]
    assert words("[PATIENT_1] [RECORD_NO_2]") == []


def test_a_form_is_found_by_normal_form_with_a_trailing_stop_or_colon() -> None:
    text = "PR: 88 pr. M.S. given"
    tokens = note_tokens(text)
    assert find_form(text, tokens, "PR") == [(0, 3), (7, 10)]
    assert find_form(text, tokens, "MS") == []
    assert find_form(text, tokens, "M.S.") == [(11, 15)]


def test_a_multi_token_form_matches_a_token_sequence() -> None:
    text = "IVF #2 started, O2 sat 95, U/O 300"
    tokens = note_tokens(text)
    assert find_form(text, tokens, "IVF #2") == [(0, 6)]
    assert find_form(text, tokens, "O2 sat") == [(16, 22)]
    assert find_form(text, tokens, "U/O") == [(27, 30)]


def test_a_multi_token_form_does_not_jump_over_a_placeholder_or_comma() -> None:
    assert find_form("IVF [PATIENT_1] #2", note_tokens("IVF [PATIENT_1] #2"), "IVF #2") == []
    assert find_form("O2, sat", note_tokens("O2, sat"), "O2 sat") == []


@pytest.mark.parametrize(
    "text",
    [
        "Ms. [PATIENT_1] awake",
        "Ms [PATIENT_1] awake",
        "Ms. [NICKNAME_1] awake",
        "Ms. [RELATIVE_2] here",
    ],
)
def test_ms_written_as_a_title_is_not_ms(text: str) -> None:
    tokens = note_tokens(text)
    assert is_title(text, tokens[0])
    assert find_form(text, tokens, "MS") == []


@pytest.mark.parametrize(
    "text",
    ["[PATIENT_1] T. [PATIENT_1] awake", "T. [PATIENT_1] awake", "si [RELATIVE_1] B.[RELATIVE_2]"],
)
def test_a_middle_initial_before_a_name_placeholder_is_no_hit(text: str) -> None:
    letter = "B" if "B." in text else "T"
    assert find_form(text, note_tokens(text), letter) == []


def test_a_redacted_middle_initial_is_no_hit_and_the_vital_sign_still_is() -> None:
    redacted = redact("Teodora T. Dimaculangan, T 37.4, T. 37.8", TEODORA).text
    assert redacted.startswith("[PATIENT_1] T. [PATIENT_")  # redact keeps the initial
    hits = find_form(redacted, note_tokens(redacted), "T")
    assert [redacted[a:b] for a, b in hits] == ["T", "T."]


@pytest.mark.parametrize(
    "text",
    [
        "MS given IVTT",
        "ms given",
        "Ms. given",
        "MS. Villareal",
        "Ms IVTT 2mg given for pain",  # an all-capitals word is no name
        "Pain 8/10. Ms IVTT given",
        "Ms. Given IVTT at 0800",  # a capitalised common word after a full stop
        "Ms 2mg IVTT given",
        "Ms. Villareal awake",  # a name is known only from the placeholder or the patient's names
        "Ms. Received 2mg IV",
        "Ms Inj 2mg IVTT",
    ],
)
def test_other_writings_are_ms(text: str) -> None:
    tokens = note_tokens(text)
    first = next(t for t in tokens if t.text.rstrip(".").casefold() == "ms")
    assert not is_title(text, first)
    assert len(find_form(text, tokens, "MS")) == 1


@pytest.mark.parametrize("text", ["Ms. [PATIENT_1] awake", "Ms [PATIENT_1] here"])
def test_a_name_placeholder_after_ms_is_a_title(text: str) -> None:
    assert is_title(text, note_tokens(text)[0])


# Fragments quoted exactly from the gold cases: "level 600cc, infusing", "IVF PNSS 1L lvl 300cc",
# "02sat 96% RA", "di nagsuka.BP 100/60", "@ bedside.02 sat 95%RA". Made up from their patterns:
# the abbreviations with stops, the "?!" and quote marks, and the POD2 line (the gold note has
# "POD2." in a longer sentence).
def test_a_number_glued_to_a_unit_splits_there() -> None:
    assert words("level 600cc, infusing") == ["level", "600", "cc", "infusing"]
    assert words("IVF PNSS 1L lvl 300cc") == ["IVF", "PNSS", "1", "L", "lvl", "300", "cc"]
    assert words("02sat 96% RA") == ["02", "sat", "96%", "RA"]


def test_a_full_stop_between_words_with_no_space_splits_there() -> None:
    assert words("di nagsuka.BP 100/60") == ["di", "nagsuka", "BP", "100/60"]
    assert words("@ bedside.02 sat 95%RA") == ["@", "bedside", "02", "sat", "95%", "RA"]


def test_abbreviations_and_decimals_with_stops_stay_whole() -> None:
    assert words("M.S. N.P.O. c.c. BT 37.2") == ["M.S.", "N.P.O.", "c.c.", "BT", "37.2"]


def test_a_reading_glued_to_the_next_word_splits_there() -> None:
    assert words("pain 8/10.MS given") == ["pain", "8/10", "MS", "given"]
    assert words("BP 120/80HR 88") == ["BP", "120/80", "HR", "88"]
    assert words("at 12:30PM, 0.5mg, 4-6hrs") == ["at", "12:30", "PM", "0.5", "mg", "4-6", "hrs"]
    assert words("1.Pt asleep") == ["1", "Pt", "asleep"]


def test_a_colon_glued_before_a_word_splits_there() -> None:
    assert words("Meds:MS 2mg IV") == ["Meds", "MS", "2", "mg", "IV"]
    assert words("D:pt awake") == ["D", "pt", "awake"]


def test_letters_first_and_a_colon_or_stop_before_a_digit_stay_whole() -> None:
    assert words("D5W 1L, SpO2 97%, q4h, BP:120/80, T 37.2") == [
        "D5W",
        "1",
        "L",
        "SpO2",
        "97%",
        "q4h",
        "BP:120/80",
        "T",
        "37.2",
    ]


@pytest.mark.parametrize("text", ["pain 8/10.MS given", "Meds:MS 2mg IV"])
def test_ms_glued_to_a_reading_or_a_label_is_found(text: str) -> None:
    assert len(find_form(text, note_tokens(text), "MS")) == 1


def test_question_and_exclamation_marks_and_quotes_are_separators() -> None:
    assert words('MS? "PR" ok!') == ["MS", "PR", "ok"]
    text = "MS?"
    assert find_form(text, note_tokens(text), "MS") == [(0, 2)]


def test_letters_then_digits_do_not_split_so_pod2_is_a_known_miss() -> None:
    assert words("Tatay Romy POD2. SpO2 97%") == ["Tatay", "Romy", "POD2.", "SpO2", "97%"]
    text = "POD2."
    assert find_form(text, note_tokens(text), "POD") == []  # known miss; "POD1" is a variant


def test_parenthesised_signs_stay_whole_and_a_bare_dash_is_not_one() -> None:
    assert words("(-) flatus, (+) BM") == ["(-)", "flatus", "(+)", "BM"]
    text = "wala - flatus, + flatus x1"
    tokens = note_tokens(text)
    assert find_form(text, tokens, "(-)") == []
    assert find_form(text, tokens, "+") == [(15, 16)]


def test_every_seed_form_is_found_in_itself() -> None:
    for entry in load_glossary().terms:
        for form in entry.forms:
            assert find_form(form, note_tokens(form), form), form


def test_a_title_needs_a_name_placeholder_not_a_capital() -> None:
    assert not is_title("Ms. ñora", note_tokens("Ms. ñora")[0])
    assert not is_title("Ms. Ñora", note_tokens("Ms. Ñora")[0])  # only a placeholder says so
    assert is_title("Ms.[PATIENT_1]", note_tokens("Ms.[PATIENT_1]")[0])


def test_a_glued_title_is_no_ms_redacted_and_a_glued_name_is_ms() -> None:
    assert find_form("Ms.[PATIENT_1] awake", note_tokens("Ms.[PATIENT_1] awake"), "MS") == []
    assert find_form("Ms.Cruz awake", note_tokens("Ms.Cruz awake"), "MS") == [(0, 2)]


def _found(text: str, form: str) -> list[str]:
    return [text[a:b] for a, b in find_form(text, note_tokens(text), form)]


def test_an_all_capitals_word_does_not_match_an_all_lowercase_form() -> None:
    assert _found("pt seen with PT", "pt") == ["pt"]
    assert _found("200CC and 200cc", "cc") == ["cc"]
    assert _found("PA notified, NPO pa", "pa") == ["pa"]


def test_a_capital_first_letter_or_a_single_letter_still_matches_a_lowercase_form() -> None:
    assert _found("Pt resting, pt resting", "pt") == ["Pt", "pt"]
    assert _found("pt X", "x") == ["X"]


def test_a_listed_uppercase_form_still_matches_and_symbols_are_not_letters() -> None:
    assert _found("PT given", "PT") == ["PT"]
    assert _found("C/O pain, c/o pain", "c/o") == ["c/o"]
    assert _found("C/O pain, c/o pain", "C/O") == ["C/O", "c/o"]
