"""Which medicine words a draft line names, and whether the quoted words name them too."""

import pytest
from nursing_core.pipeline.drug_words import (
    drug_words,
    names,
    normal_form,
    similarity,
    unnamed_drug_word,
)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Paracetamol 500 mg PO given.", ["paracetamol"]),
        ("Paracetamol 500mg PO.", ["paracetamol"]),
        ("Morphine sulfate 2 mg IV given.", ["morphine"]),
        ("Metoprolol XR 25 mg PO.", ["metoprolol"]),
        ("Insulin 4 units SC given.", ["insulin"]),
        ("Paracetamol PRN 500 mg.", ["paracetamol"]),
        ("Heparin 5000 units/hr infusing.", ["heparin"]),
        ("Dopamine 5 mcg/kg/min.", ["dopamine"]),
        ("2 tabs of paracetamol given.", ["paracetamol"]),
        ("1 g ceftriaxone IV.", ["ceftriaxone"]),
        ("Gave 500 mg ibuprofen.", ["ibuprofen"]),
        ("Paracetamol 500 mg, ibuprofen 400 mg.", ["paracetamol", "ibuprofen"]),
    ],
)
def test_a_dose_gives_the_word_it_belongs_to(text: str, expected: list[str]) -> None:
    assert drug_words(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "K 3.5 mmol/L.",
        "Hgb 12 g/dL.",
        "Given 200 mL of water to drink.",
        "IV fluid D5LR 1 L at 30 gtts/min.",
        "O2 at 2 L via NC.",
        "PO intake 200 mL juice.",
        "HR 88 bpm.",
        "Wt 60 kg.",
    ],
)
def test_volumes_concentrations_and_vital_signs_have_no_medicine(text: str) -> None:
    assert drug_words(text) == []


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Given ibuprofen.", ["ibuprofen"]),
        ("Gave the patient paracetamol.", ["paracetamol"]),
        ("Administered IV ceftriaxone.", ["ceftriaxone"]),
        ("Refused ibuprofen.", ["ibuprofen"]),
        ("Held furosemide due to low BP.", ["furosemide"]),
        ("GIVEN Ibuprofen as ordered.", ["ibuprofen"]),
        ("Given 2 tabs ibuprofen.", ["ibuprofen"]),
        ("Metoclopramide given.", ["metoclopramide"]),
        ("Metoprolol held for HR 52", ["metoprolol"]),
        ("Metoclopramide 10 mg IV given.", ["metoclopramide"]),
        ("Morphine sulfate IV given.", ["morphine"]),
        ("Ibuprofen was given by mouth.", ["ibuprofen"]),
        ("Ketorolac 30mg given via IV push (IVTT) for pain.", ["ketorolac"]),
        ("Ketorolac 30mg given IV (IV push/IVTT as written).", ["ketorolac"]),
    ],
)
def test_the_object_of_given_held_or_refused_is_a_medicine_word(
    text: str, expected: list[str]
) -> None:
    assert drug_words(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "Given as ordered.",
        "Given 200 mL of water.",
        "Refused breakfast.",
        "Refused meals.",
        "Meds given.",
        "Patient refused.",
        "Given 2 tabs.",
        "Held per MD.",
        "Given nebulization.",
        "Sponge bath given.",
        "Given IVF.",
    ],
)
def test_food_fluids_and_care_are_no_medicine(text: str) -> None:
    assert drug_words(text) == []


def test_a_word_of_the_table_of_measures_is_no_medicine_when_given_as_labels() -> None:
    assert drug_words("Held pulse.") == ["pulse"]
    assert drug_words("Held pulse.", labels=frozenset({"pulse"})) == []


def test_a_word_is_compared_by_its_normal_form() -> None:
    assert normal_form("P.C.M.") == "pcm"
    assert normal_form("Paracetamol,") == "paracetamol"
    assert normal_form("\uff2d\uff33") == "ms"
    assert names("pcm", ["P.C.M. 500 mg PO given"])


def test_the_same_word_names_a_medicine_in_any_case() -> None:
    assert names("paracetamol", ["PARACETAMOL 500 mg PO given"])
    assert not names("ibuprofen", ["paracetamol 500 mg PO given"])


def test_a_glossary_entry_links_an_abbreviation_and_what_it_stands_for_both_ways() -> None:
    assert names("insulin", ["SSI 4 units SC given"])
    assert names("ssi", ["sliding scale insulin 4 units"])
    assert names("morphine", ["MS 2 mg IV given"])
    assert names("ms", ["morphine 2 mg IV given"])
    assert not names("ibuprofen", ["MS 2 mg IV given"])


def test_a_close_misspelling_is_the_same_medicine_by_trigram_similarity() -> None:
    assert similarity("metoclopramide", "metoclopromide") == pytest.approx(10 / 15)
    assert similarity("amoxicillin", "amoxycillin") == pytest.approx(0.6)
    assert similarity("furosemide", "furosamide") == pytest.approx(8 / 14)
    assert similarity("ibuprofen", "paracetamol") == 0.0
    assert names("metoclopramide", ["metoclopromide 10mg IV given"])
    assert names("amoxicillin", ["amoxycillin 500 mg"])
    assert not names("furosemide", ["furosamide 40 mg"])
    assert not names("ibuprofen", ["ibuprofin 400 mg"])


def test_the_first_medicine_no_quote_names_is_returned() -> None:
    assert unnamed_drug_word("Paracetamol 500 mg, ibuprofen 400 mg.", ["paracetamol 500 mg"]) == (
        "ibuprofen"
    )
    assert unnamed_drug_word("Paracetamol 500 mg.", ["paracetamol 500 mg"]) is None
    assert unnamed_drug_word("BP 120/80.", []) is None
    assert unnamed_drug_word("Ibuprofen 400 mg.", []) == "ibuprofen"
