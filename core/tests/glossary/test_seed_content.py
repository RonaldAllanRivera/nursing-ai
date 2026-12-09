"""What the packaged seed says, by ward locale: US shorthand, the `#` sign and the Taglish tags.

SYNTHETIC notes. The validator's own rules are tested in test_seed.py; these pin the content.
"""

import pytest
from nursing_core.domain.facility import Locale
from nursing_core.domain.glossary import GlossaryEntry
from nursing_core.domain.notes import (
    DraftLine,
    FdarSection,
    LineReview,
    LineStatus,
    SourceQuote,
    Span,
)
from nursing_core.glossary.seed import SEED_PATH, load_glossary, validate_glossary
from nursing_core.glossary.tokens import find_form, note_tokens
from nursing_core.pipeline.glossary_flags import annotate_glossary

SEED = load_glossary()
BY_TERM = {entry.term: entry for entry in SEED.terms}

# Vital-sign abbreviations are not flagged when their number follows ("PR 88").
VITALS = {"PR", "RR", "BT", "HR", "BS"}
# Words written neutrally: the glossary shows them, never flags them.
PEOPLE = {"anak", "apo", "asawa", "siya"}
# The only rules an ambiguous entry may carry besides `always`.
RA = "unless_after_spo2"

US_TERMS = [
    "A&Ox4", "VSS", "SCDs", "OOB", "HOB", "KVO", "POC", "T", "Tmax", "IVPB", "mL/hr",
    "SOB", "I&O", "BRP", "ADLs", "N/V", "PRN", "WNL", "PIV", "HR", "BS",
]  # fmt: skip


def _line(note: str, quote: str) -> DraftLine:
    start = note.index(quote)
    return DraftLine(
        id="e1-D1",
        section=FdarSection.DATA,
        text="x",
        ai_text="x",
        status=LineStatus.SOURCE_FOUND,
        review=LineReview.PENDING,
        source_quotes=[SourceQuote(text=quote, span=Span(start=start, end=start + len(quote)))],
        number_mismatches=[],
    )


def _annotate(note: str, quote: str, locale: Locale) -> DraftLine:
    return annotate_glossary(_line(note, quote), note, SEED, locale)


def _meanings(term: str, locale: Locale) -> list[str]:
    return [m.text for m in BY_TERM[term].meanings_for(locale)]


def test_seed_content_pr_and_pound_sign_by_locale() -> None:
    for term in ("PR", "FBC"):
        for locale in Locale:
            assert len(_meanings(term, locale)) == 2, (term, locale)
    pound = BY_TERM["#"]
    assert pound.ambiguous
    assert pound.flag == "unless_number_follows"
    assert len(_meanings("#", Locale.EN_PH)) == 1
    assert len(_meanings("#", Locale.EN_US)) == 2
    assert any("pounds" in m for m in _meanings("#", Locale.EN_US))
    assert not any("pounds" in m for m in _meanings("#", Locale.EN_PH))

    weight = _annotate("wt 176# on admission", "wt 176#", Locale.EN_US)
    assert weight.ambiguous_terms == ["#"]
    bottle = _annotate("IVF #3 started", "IVF #3", Locale.EN_PH)
    assert bottle.ambiguous_terms == []
    assert pound.id in [ref.entry_id for ref in bottle.glossary_refs]
    # On a US ward "#" has two meanings, but a number after it makes it a count, not pounds.
    assert _annotate("IVF #3 started", "IVF #3", Locale.EN_US).ambiguous_terms == []
    assert _annotate("#16 Fr foley inserted", "#16 Fr foley", Locale.EN_US).ambiguous_terms == []


def test_every_entry_validates() -> None:
    validate_glossary(SEED)
    assert SEED_PATH.read_text(encoding="utf-8").count("\n  - id: G") == len(SEED.terms)
    for entry in SEED.terms:
        assert entry.example.strip(), entry.id
        assert entry.ambiguous == entry.is_ambiguous_somewhere(), entry.id


def test_the_us_entries_are_there_and_each_example_uses_its_term() -> None:
    for term in US_TERMS:
        entry = BY_TERM[term]
        tokens = note_tokens(entry.example)
        assert any(find_form(entry.example, tokens, form) for form in entry.forms), term
    for term in ("POC",):
        assert BY_TERM[term].ambiguous, term


def test_vitals_carry_unless_number_follows_and_people_words_never() -> None:
    for term in VITALS:
        assert BY_TERM[term].flag == "unless_number_follows", term
    for term in PEOPLE:
        assert BY_TERM[term].flag == "never", term
    for entry in SEED.terms:
        if entry.term in VITALS | PEOPLE | {"RA", "#"}:
            continue
        assert entry.flag == "always", entry.term
    assert BY_TERM["RA"].flag == RA
    assert BY_TERM["#"].flag == "unless_number_follows"
    # a vital sign before its number is shown but not flagged; without one it is
    pr = _annotate("BP 110/70 PR 88 RR 20", "PR 88 RR 20", Locale.EN_US)
    assert pr.ambiguous_terms == []
    assert len(pr.glossary_refs) == 2
    assert _annotate("supp 1 PR given", "supp 1 PR", Locale.EN_US).ambiguous_terms == ["PR"]


def test_seed_has_about_100_entries_all_ai_reviewed() -> None:
    assert 95 <= len(SEED.terms) <= 110
    assert SEED.review_status == "ai_reviewed"


def test_every_taglish_meaning_applies_on_philippine_wards_only() -> None:
    taglish = [e for e in SEED.terms if e.type == "taglish"]
    assert len(taglish) >= 30
    for entry in taglish:
        assert all(m.regions == (Locale.EN_PH,) for m in entry.meanings), entry.id
        assert not entry.meanings_for(Locale.EN_US), entry.id


def _ids(note: str, quote: str, locale: Locale) -> list[str]:
    return [r.entry_id for r in _annotate(note, quote, locale).glossary_refs]


def test_a_us_ward_finds_no_taglish_pa() -> None:
    pa = BY_TERM["pa"].id
    assert pa not in _ids("NPO pa, for OR mamaya", "NPO pa", Locale.EN_US)
    assert pa not in _ids("PA notified of results", "PA notified", Locale.EN_US)
    assert pa in _ids("NPO pa, for OR mamaya", "NPO pa", Locale.EN_PH)
    # "PA" in capitals is not Taglish "pa" on a Philippine ward either
    assert pa not in _ids("PA notified of results", "PA notified", Locale.EN_PH)


def test_capitals_pt_is_not_the_patient_on_either_ward() -> None:
    pt = BY_TERM["pt"].id
    for locale in Locale:
        assert pt not in _ids("ambulated with PT, tolerated", "with PT", locale)
        assert pt in _ids("pt ambulated, tolerated", "pt ambulated", locale)
        assert pt in _ids("Pt ambulated, tolerated", "Pt ambulated", locale)


@pytest.mark.parametrize("term", ["SOB", "POC"])
def test_a_us_term_is_found_on_a_us_ward(term: str) -> None:
    entry: GlossaryEntry = BY_TERM[term]
    line = _annotate(entry.example, entry.example, Locale.EN_US)
    assert entry.id in [r.entry_id for r in line.glossary_refs]


def test_temperature_t_applies_on_every_ward() -> None:
    t = BY_TERM["T"]
    assert t.meanings_for(Locale.EN_PH)
    assert t.meanings_for(Locale.EN_US)
    assert not any("98" in m.text for m in t.meanings)
    for locale in Locale:
        assert t.id in _ids("BT ok, T 37.9 at 3am", "T 37.9", locale)


def test_tmax_is_found_in_capitals_too() -> None:
    assert BY_TERM["Tmax"].id in _ids("TMAX 99.1 overnight", "TMAX 99.1", Locale.EN_US)


def test_a_philippine_only_meaning_is_not_shown_on_a_us_ward() -> None:
    for_ = BY_TERM["for"].id
    assert for_ not in _ids("Tylenol given for pain", "given for pain", Locale.EN_US)
    assert for_ in _ids("for CBC tomorrow", "for CBC", Locale.EN_PH)
    prn = BY_TERM["PRN"].example
    assert for_ not in _ids(prn, prn, Locale.EN_US)
    dob = BY_TERM["DOB"]
    us = _annotate("pt identified by name and DOB", "name and DOB", Locale.EN_US)
    assert dob.id in [r.entry_id for r in us.glossary_refs]
    assert us.ambiguous_terms == []
    ph = _annotate("c/o DOB pag nakahiga", "c/o DOB", Locale.EN_PH)
    assert ph.ambiguous_terms == ["DOB"]
    assert not any("comfort room" in m for m in _meanings("CR", Locale.EN_US))
    assert any("comfort room" in m for m in _meanings("CR", Locale.EN_PH))


def test_for_states_its_scope_first_and_the_ordinary_english_sense() -> None:
    """On a Philippine ward "given for pain" shows the chip too: the meaning says first where
    "for" means planned, and what it means everywhere else, and stays one meaning (no flag)."""
    entry = BY_TERM["for"]
    (meaning,) = _meanings("for", Locale.EN_PH)
    assert meaning.startswith("before a test, procedure or order: ordered or planned, not done yet")
    assert meaning.endswith("otherwise the ordinary English 'for'")
    assert entry.version == 3
    assert not entry.ambiguous
    line = _annotate("Paracetamol given for pain", "given for pain", Locale.EN_PH)
    assert [r.meanings for r in line.glossary_refs] == [(meaning,)]
    assert line.ambiguous_terms == []


def test_heart_rate_and_blood_sugar_are_flagged_only_without_their_number() -> None:
    assert BY_TERM["HR"].id == "G102"
    assert BY_TERM["BS"].id == "G109"
    for locale in Locale:
        reading = _annotate("HR 96, BS 142 before lunch", "HR 96, BS 142", locale)
        assert {"G102", "G109"} <= {ref.entry_id for ref in reading.glossary_refs}
        assert reading.ambiguous_terms == []
        assert _annotate("BS present x4 quadrants", "BS present", locale).ambiguous_terms == ["BS"]
        # "hr" for an hour has no number after it, so it is flagged: the price of the rule.
        assert _annotate("NPO x 8 hr", "NPO x 8 hr", locale).ambiguous_terms == ["HR"]


def test_the_pound_note_says_pounds_only_after_a_weight() -> None:
    note = BY_TERM["#"].note or ""
    assert "usually in pounds" not in note
    assert "After a weight" in note
