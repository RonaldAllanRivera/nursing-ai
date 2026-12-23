"""Looking a word up in the glossary: the entry, its meanings for a locale, or close spellings."""

from nursing_core.domain.facility import Locale
from nursing_core.domain.glossary import GlossaryEntry, GlossaryFile, GlossaryType
from nursing_core.glossary.lookup import TermLookup, look_up
from nursing_core.glossary.seed import load_glossary


def entry(
    n: int, term: str, meanings: list[object], variants: tuple[str, ...] = ()
) -> GlossaryEntry:
    return GlossaryEntry.model_validate(
        {
            "id": f"G{n:03d}",
            "term": term,
            "type": GlossaryType.SHORTHAND,
            "variants": variants,
            "meanings": meanings,
            "example": f"{term} in a note",
            "ambiguous": len(meanings) >= 2,
        }
    )


GLOSSARY = GlossaryFile(
    version="test",
    review_status="ai_reviewed",
    terms=(
        entry(1, "hilo", ["dizzy"], ("hilo na",)),
        entry(2, "RA", ["room air", "right arm"], ("R.A.",)),
        entry(3, "#", ["number", {"text": "pounds", "regions": ["en-US"]}]),
        entry(4, "anak", [{"text": "son or daughter", "regions": ["en-PH"]}]),
        entry(5, "hilot", ["a massage"]),
        entry(6, "hila", ["to pull"]),
        entry(7, "hilom", ["to heal"]),
        entry(8, "hilaw", ["raw"]),
    ),
)


def test_a_term_matches_its_entry_whatever_the_case_or_the_full_stop() -> None:
    found = look_up("  r.a. ", Locale.EN_PH, GLOSSARY)
    assert found == TermLookup(
        term="RA", meanings=("room air", "right arm"), ambiguous=True, close=()
    )


def test_a_variant_matches_its_entry() -> None:
    assert look_up("HILO NA", Locale.EN_PH, GLOSSARY).term == "hilo"


def test_one_meaning_is_not_ambiguous() -> None:
    found = look_up("hilo", Locale.EN_PH, GLOSSARY)
    assert (found.meanings, found.ambiguous) == (("dizzy",), False)


def test_a_symbol_is_ambiguous_only_where_it_has_two_meanings() -> None:
    assert look_up("#", Locale.EN_PH, GLOSSARY).meanings == ("number",)
    assert look_up("#", Locale.EN_PH, GLOSSARY).ambiguous is False
    us = look_up("#", Locale.EN_US, GLOSSARY)
    assert (us.meanings, us.ambiguous) == (("number", "pounds"), True)


def test_an_entry_with_no_meaning_for_the_locale_does_not_match() -> None:
    found = look_up("anak", Locale.EN_US, GLOSSARY)
    assert found.term is None
    assert found.meanings == ()
    assert "anak" not in found.close


def test_nothing_matched_lists_at_most_three_close_spellings() -> None:
    found = look_up("hilu", Locale.EN_PH, GLOSSARY)
    assert found.term is None
    assert found.meanings == ()
    assert found.ambiguous is False
    assert len(found.close) == 3
    assert found.close[0] == "hilo"
    assert set(found.close) <= {"hilo", "hilot", "hila", "hilom", "hilaw"}


def test_close_spellings_have_a_cutoff() -> None:
    assert look_up("zzzz", Locale.EN_PH, GLOSSARY).close == ()


def test_close_spellings_are_entry_terms_without_repeats() -> None:
    found = look_up("hilo n", Locale.EN_PH, GLOSSARY)  # near both of hilo's forms
    assert found.close.count("hilo") == 1


def test_the_packaged_glossary_answers() -> None:
    found = look_up("BT", Locale.EN_PH, load_glossary())
    assert found.term == "BT"
    assert found.ambiguous is True
    assert len(found.meanings) == 4


def test_a_glossary_with_nothing_for_the_locale_finds_nothing() -> None:
    nothing = look_up(
        "hilo", Locale.EN_PH, GlossaryFile(version="t", review_status="ai_reviewed", terms=())
    )
    assert nothing == TermLookup(term=None, meanings=(), ambiguous=False, close=())
    only_ph = GlossaryFile(version="t", review_status="ai_reviewed", terms=(GLOSSARY.terms[3],))
    assert look_up("anak", Locale.EN_US, only_ph).close == ()
