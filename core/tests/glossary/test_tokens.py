"""Splitting a redacted note into the tokens the glossary is matched against. SYNTHETIC notes."""

import re

import pytest
from nursing_core.demo import load_demo_cases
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


@pytest.mark.parametrize("text", ["Ms. Villareal awake", "Ms. [PATIENT_1] awake", "Ms Cruz here"])
def test_ms_written_as_a_title_is_not_ms(text: str) -> None:
    tokens = note_tokens(text)
    assert is_title(text, tokens[0])
    assert find_form(text, tokens, "MS") == []


@pytest.mark.parametrize("text", ["MS given IVTT", "ms given", "Ms. given", "MS. Villareal"])
def test_other_writings_are_ms(text: str) -> None:
    tokens = note_tokens(text)
    assert not is_title(text, tokens[0])
    assert len(find_form(text, tokens, "MS")) == 1
