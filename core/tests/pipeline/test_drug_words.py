"""Which medicine words a draft line names, and whether the quoted words name them too."""

import pytest
from nursing_core.pipeline.drug_words import (
    dose_after,
    dose_readings,
    drug_words,
    ends_between_medicines,
    names,
    normal_form,
    similarity,
    unnamed_drug_word,
    within_one_edit,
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
        ("Metoprolol held per protocol.", ["metoprolol"]),
        ("Paracetamol 125 mg given per rectum.", ["paracetamol"]),
        ("Insulin given per sliding scale.", ["insulin"]),
        ("Paracetamol 500 mg given per GT.", ["paracetamol"]),
        ("Ibuprofen given per orem.", ["ibuprofen"]),
        ("Given per os ibuprofen.", ["ibuprofen"]),
        ("Ceftriaxone 1 g IV given over 30 minutes.", ["ceftriaxone"]),
        ("Metoprolol held temporarily, HR 52.", ["metoprolol"]),
        ("Metoprolol held again.", ["metoprolol"]),
        ("Tranexamic acid 500 mg PO given.", ["tranexamic"]),
        ("Valproic acid 1 mg PO.", ["valproic"]),
        ("Metformin dose held.", ["metformin"]),
        ("Ceftriaxone therapy held.", ["ceftriaxone"]),
        ("Paracetamol 500 mg PO; ceftriaxone dose given.", ["paracetamol", "ceftriaxone"]),
        ("Ipratropium neb given.", ["ipratropium"]),
        ("Ipratropium nebulization given.", ["ipratropium"]),
        ("Total of 1 g ceftriaxone given.", ["ceftriaxone"]),
        ("Given second dose of ceftriaxone.", ["ceftriaxone"]),
        ("Metformin last dose held.", ["metformin"]),
        ("Ceftriaxone first dose given.", ["ceftriaxone"]),
        ("Metformin bedtime dose held.", ["metformin"]),
        ("Paracetamol next dose 500 mg at 6pm.", ["paracetamol"]),
        ("Additional 2 units insulin given.", ["insulin"]),
        ("Extra dose of insulin given.", ["insulin"]),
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
        "Nebulization given.",
        "Held per protocol.",
        "Given per orem.",
        "Feeding held off due to vomiting.",
        "PNSS 1 L given over 8 hours.",
        "Given as ordered by RN.",
        "Given 1x/wk.",
        "Given two tabs.",
        "Gave half a tab.",
        "Given today.",
        "Pain medication given.",
        "Given pain medication.",
        "First dose given.",
        "Last dose given at 6am.",
        "Breathing treatment given.",
        "Physical therapy given.",
        "Sleeping medication refused.",
        "Single dose given.",
        "MD held.",
        "Doctor gave.",
        "Tolerance of medication given.",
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


@pytest.mark.parametrize(
    "word",
    ["orally", "intravenously", "rectally", "sublingually", "subcutaneously", "intramuscularly"],
)
def test_a_route_word_is_read_past_not_taken_for_a_medicine(word: str) -> None:
    assert drug_words(f"Given {word} ibuprofen.") == ["ibuprofen"]
    assert drug_words(f"Ibuprofen 400 mg {word} given.") == ["ibuprofen"]


@pytest.mark.parametrize(
    "word",
    ["into", "within", "during", "upon", "again", "already", "promptly", "slowly", "over", "off"],
)
def test_a_preposition_or_adverb_after_given_ends_the_object(word: str) -> None:
    assert drug_words(f"Paracetamol 500 mg PO given {word} NGT.") == ["paracetamol"]
    assert drug_words(f"Given {word} NGT.") == []


def test_a_word_through_is_a_function_word() -> None:
    assert drug_words("Ibuprofen given through NGT.") == ["ibuprofen"]


def test_a_medicine_whose_name_differs_by_more_than_one_edit_is_another_medicine() -> None:
    assert within_one_edit("metoclopromide", "metoclopramide")
    assert within_one_edit("amoxycillin", "amoxicillin")
    assert within_one_edit("metoclopramied", "metoclopramide")  # two neighbours swapped
    assert within_one_edit("ibuprofen", "ibuprofe")
    assert within_one_edit("ibuprofen", "ibuprofenn")
    assert not within_one_edit("prednisone", "prednisolone")  # two letters added
    assert not within_one_edit("quinine", "quinidine")
    assert not within_one_edit("omeprazole", "esomeprazole")
    assert not within_one_edit("metoclopramide", "metoclopromid")  # two edits


@pytest.mark.parametrize(
    ("medicine", "quoted"),
    [
        ("prednisone", "prednisolone"),
        ("quinine", "quinidine"),
        ("omeprazole", "esomeprazole"),
    ],
)
def test_look_alike_medicines_are_told_apart(medicine: str, quoted: str) -> None:
    assert similarity(medicine, quoted) >= 0.6
    assert not names(medicine, [f"{quoted} 20 mg PO given"])


def test_a_swapped_pair_of_letters_is_the_same_medicine() -> None:
    assert names("metoclopramide", ["metoclopramied 10 mg IV given"])


def test_a_meaning_that_holds_in_one_region_still_names_a_word() -> None:
    assert names("comfort", ["CR"])


def test_a_dose_reading_has_the_word_before_the_dose_and_the_word_after_it() -> None:
    text = "MTX 2 tabs -> 1 tabs folic acid"
    first, second = dose_readings(text)
    assert (first.word, first.before, first.start) == ("mtx", True, 4)
    # The dose written after another number takes the medicine written right after it.
    assert (second.word, second.before, second.after_word) == ("folic", False, "folic")
    [only] = dose_readings("2 tabs of paracetamol")
    assert (only.word, only.before, only.after_word) == ("paracetamol", False, "paracetamol")
    assert dose_readings("HR 88, T 38") == ()


@pytest.mark.parametrize(
    "trailing",
    [
        "protocol",
        "coverage",
        "replacement",
        "relief noted",
        "titrated",
        "titration",
        "started",
        "increased",
        "decreased",
        "continued",
        "running",
        "infusing",
        "effect",
        "response",
        "achieved",
        "maintained",
        "sliding scale",
        "per protocol",
    ],
)
def test_a_word_that_trails_a_dose_change_is_no_medicine(trailing: str) -> None:
    [_, second] = dose_readings(f"heparin 1000 units -> 1200 units {trailing}")
    assert second.after_word is None
    assert second.word == "heparin"


def test_a_dose_after_a_position_is_the_one_whose_medicine_follows() -> None:
    text = "NS 1,000 mL then daily KCl 20 mEq"
    doses = dose_readings(text)
    assert dose_after(text, text.index("daily") + len("daily"), doses) == text.index("20")
    assert dose_after(text, text.index("then"), doses) is None
    text = "daily, KCl 20 mEq"
    assert dose_after(text, len("daily"), dose_readings(text)) is None
    text = "KCl 20 mEq daily"
    assert dose_after(text, len(text), dose_readings(text)) is None
    # A route, "the" or "also" may stand between; a dose written before its medicine counts.
    for text in (
        "daily PO KCl 20 mEq",
        "daily the KCl 20 mEq",
        "daily also KCl 20 mEq",
        "daily 20 mEq KCl",
    ):
        assert dose_after(text, len("daily"), dose_readings(text)) == text.index("20"), text


def test_an_and_before_a_medicine_and_its_dose_ends_the_clause_before_it() -> None:
    text = "paracetamol 15, 1x/d and heparin 2 units"
    ends = ends_between_medicines(text, dose_readings(text))
    assert ends == [(text.index("and"), text.index("and") + 3)]
    for text in (
        "paracetamol 15, 1x/d and 2 units heparin",
        "paracetamol 15, 1x/d and SC heparin 2 units",
        "paracetamol 15, 1x/d and also heparin 2 units",
        "paracetamol 15, 1x/d and the heparin 2 units",
    ):
        assert len(ends_between_medicines(text, dose_readings(text))) == 1, text
    for text in (
        "every morning and evening",
        "paracetamol 500 mg and 2 tabs",
        "paracetamol 500 mg and rest, heparin 2 units",
    ):
        assert ends_between_medicines(text, dose_readings(text)) == [], text
    text = "paracetamol 500 mg & ibuprofen 400 mg"
    assert ends_between_medicines(text, dose_readings(text)) == [(19, 20)]


def test_the_stop_of_a_dotted_route_does_not_cut_a_dose_from_its_medicine() -> None:
    [reading] = dose_readings("Gave 500 mg p.o. paracetamol.")
    assert reading.after_word == "paracetamol"
    # A stop after a whole word still ends the clause.
    assert dose_readings("Gave 500 mg PO. Paracetamol.") == ()


def test_a_dotted_word_that_is_no_medicine_leaves_the_dose_to_the_medicine_after_it() -> None:
    # "a.c." (before meals) is read back across its own stop, but it is a frequency.
    [reading] = dose_readings("Insulin a.c. 4 units glargine.")
    assert (reading.word, reading.before) == ("glargine", False)


@pytest.mark.parametrize("text", ["M.S. 2 mg IV given.", "M.S. 2 mg slow IV push."])
def test_a_dotted_medicine_keeps_its_dose_whatever_word_follows_it(text: str) -> None:
    [reading] = dose_readings(text)
    assert (reading.word, reading.before) == ("ms", True)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Ibuprofen given stat.", ["ibuprofen"]),
        ("Ibuprofen given PRN.", ["ibuprofen"]),
        ("Ibuprofen given today.", ["ibuprofen"]),
        ("Ibuprofen given once.", ["ibuprofen"]),
        ("Ibuprofen given q6h.", ["ibuprofen"]),
        ("Insulin held this morning.", ["insulin"]),
        ("Insulin held this AM.", ["insulin"]),
        ("Amlodipine held tonight.", ["amlodipine"]),
        ("Metformin held NPO.", ["metformin"]),
        ("Ibuprofen given w/ water.", ["ibuprofen"]),
        ("Paracetamol 500 mg PO given q6h.", ["paracetamol"]),
        ("Paracetamol given q6h.", ["paracetamol"]),
        ("Ibuprofen given PR.", ["ibuprofen"]),
        ("Ibuprofen P.R. given.", ["ibuprofen"]),
        ("Given PR ibuprofen.", ["ibuprofen"]),
        ("Senna given PR.", ["senna"]),
        ("Given patient's ibuprofen.", ["ibuprofen"]),
        ("Given pt's paracetamol.", ["paracetamol"]),
        ("GIVEN PT'S IBUPROFEN.", ["ibuprofen"]),
        ("M.S. 2 mg IV given.", ["ms"]),
        ("P.C.M. 500 mg PO given.", ["pcm"]),
        ("Paracetamol 500 mg p.o. 400 mg ibuprofen.", ["paracetamol", "ibuprofen"]),
        ("Given at 8 a.m. 500 mg ibuprofen.", ["ibuprofen"]),
        ("Given at 8 AM 500 mg ibuprofen.", ["ibuprofen"]),
        ("At 10 p.m. 5 mg hydromorphone given.", ["hydromorphone"]),
        ("Ibuprofen am dose given.", ["ibuprofen"]),
        ("PRN meds e.g. 500 mg ibuprofen.", ["ibuprofen"]),
        ("Given s.o.s. 500 mg ibuprofen.", ["ibuprofen"]),
        ("Insulin a.c. 4 units glargine.", ["glargine"]),
        ("Insulin p.c. 4 units glargine.", ["glargine"]),
        ("Heparin d.c. 5000 units dalteparin started.", ["dalteparin"]),
        ("AC 50 g PO given.", ["ac"]),
        ("Ibuprofen SOS given.", ["ibuprofen"]),
    ],
)
def test_the_medicine_is_read_in_the_common_ways_a_nurse_writes_it(
    text: str, expected: list[str]
) -> None:
    assert drug_words(text) == expected


def test_pr_before_a_number_is_still_a_pulse_label_and_a_time_route() -> None:
    assert drug_words("PR 88.") == []
    assert drug_words("Paracetamol 1 g PR 1400.") == ["paracetamol"]
    assert drug_words("Paracetamol 1 g P.R. 1400.") == ["paracetamol"]


@pytest.mark.xfail(
    strict=True,
    reason='The read stops at "for", so the medicine before it is never found: a known limit.',
)
def test_a_medicine_before_for_and_a_reason_is_still_a_medicine() -> None:
    assert drug_words("Paracetamol for pain given.") == ["paracetamol"]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Sodium chloride 20 mEq PO given.", ["sodium"]),
        ("Given sodium chloride 1 g PO.", ["sodium"]),
        ("Given 20 mEq sodium chloride.", ["sodium"]),
        # A medicine beside the salt is the dose's word, as before.
        ("Heparin sodium 5000 units SC.", ["heparin"]),
        ("Potassium chloride 20 mEq PO.", ["potassium"]),
        ("Sodium bicarbonate 50 mEq IV.", ["bicarbonate"]),
        ("Given 500 mg sodium valproate.", []),
        # A fluid's volume is no dose, so a fluid is never compared as a medicine.
        ("0.9% sodium chloride 1 L given.", []),
        ("Sodium 135 mmol/L.", []),
    ],
)
def test_sodium_is_a_doses_word_only_when_no_medicine_is_beside_it(
    text: str, expected: list[str]
) -> None:
    assert drug_words(text) == expected
