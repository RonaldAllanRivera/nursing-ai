"""The glossary annotation: which entries a line's quotes hold, and which terms have two meanings.

Real tokenizer and the real packaged seed; the notes are SYNTHETIC lines from the gold cases.
"""

import pytest
from nursing_core.domain.facility import Locale
from nursing_core.domain.glossary import GlossaryEntry, GlossaryFile
from nursing_core.domain.notes import (
    DraftLine,
    FdarSection,
    LineReview,
    LineStatus,
    SourceQuote,
    Span,
)
from nursing_core.glossary.seed import load_glossary
from nursing_core.pipeline.glossary_flags import annotate_glossary, typed_note

SEED = load_glossary()


def _line(
    note: str,
    *quotes: str,
    status: LineStatus = LineStatus.SOURCE_FOUND,
    spans: dict[str, tuple[int, int] | None] | None = None,
) -> DraftLine:
    """A checked line whose quotes sit where `note.find` puts them (or where `spans` says)."""
    found: list[SourceQuote] = []
    for quote in quotes:
        where = (spans or {}).get(quote, (note.index(quote), note.index(quote) + len(quote)))
        found.append(
            SourceQuote(
                text=quote, span=None if where is None else Span(start=where[0], end=where[1])
            )
        )
    return DraftLine(
        id="e1-D1",
        section=FdarSection.DATA,
        text="x",
        ai_text="x",
        status=status,
        review=LineReview.PENDING,
        source_quotes=found,
        number_mismatches=[],
    )


def _annotate(note: str, *quotes: str, locale: Locale = Locale.EN_PH) -> DraftLine:
    return annotate_glossary(_line(note, *quotes), note, SEED, locale)


def _ids(line: DraftLine) -> list[str]:
    return [ref.entry_id for ref in line.glossary_refs]


def test_ms_in_a_quote_flags_the_line_ambiguous() -> None:
    note = "MS given IVTT as ordered."  # gold case GC-04
    line = _annotate(note, "MS given IVTT as ordered")
    assert line.ambiguous_terms == ["MS"]
    assert "G033" in _ids(line)


@pytest.mark.parametrize(
    ("note", "quote"),
    [("Pain 8/10.MS given IVTT.", "8/10.MS given"), ("Meds:MS 2mg IVTT.", "Meds:MS 2mg")],
)
def test_ms_glued_to_a_pain_score_or_a_label_still_flags_the_line(note: str, quote: str) -> None:
    assert _annotate(note, quote).ambiguous_terms == ["MS"]


def test_ms_flagged_in_both_locales() -> None:
    note = "MS given IVTT as ordered."
    for locale in Locale:
        assert _annotate(note, "MS given", locale=locale).ambiguous_terms == ["MS"]


def test_a_title_before_a_name_is_not_ms() -> None:
    note = "Ms. Villareal awake, calm."  # gold case GC-01
    quote = "Ms. Villareal awake"
    line = annotate_glossary(_line(note, quote), note, SEED, Locale.EN_PH, names=["Villareal"])
    assert line.glossary_refs == []
    assert line.ambiguous_terms == []


@pytest.mark.parametrize(
    "note",
    [
        "Ms IVTT 2mg given for pain",
        "Pain 8/10. Ms IVTT given",
        "Ms. Given IVTT at 0800",
        "Ms 2mg IVTT given",
        "Ms. Received 2mg IV",
        "Ms. Was given IVTT",
        "Ms. Not given",
        "Ms. Prn given",
        "Ms Inj 2mg IVTT",
        "Ms. Due at 1400",
        "Ms IVTT 2mg given",
        "Ms. Given IVTT",
        "endorsed to Ms. Reyes",  # not the patient or a relative: the safe direction is MS
    ],
)
def test_ms_before_an_all_capitals_word_or_a_sentence_word_is_still_ms(note: str) -> None:
    assert _annotate(note, note).ambiguous_terms == ["MS"]


def test_a_long_typed_name_before_the_term_keeps_the_spans_true() -> None:
    # The quote sits far into the typed note, after a name much longer than any placeholder.
    note = "Maria Clara Villareal-Santos y de la Cruz c/o pain 6/10. MS given IVTT as ordered."
    assert _annotate(note, "MS given IVTT").ambiguous_terms == ["MS"]
    # ... and a quote that begins with the long name still finds the term at its end.
    quote = "Maria Clara Villareal-Santos y de la Cruz MS"
    assert _annotate(quote + " given", quote).ambiguous_terms == ["MS"]


def test_only_the_quotes_span_is_searched() -> None:
    note = "MS given IVTT as ordered. Pain 3/10."
    assert _annotate(note, "Pain 3/10").glossary_refs == []
    unfound = annotate_glossary(
        _line(note, "MS given", spans={"MS given": None}), note, SEED, Locale.EN_PH
    )
    assert (unfound.glossary_refs, unfound.ambiguous_terms) == ([], [])


def test_pr_flagged_as_a_route_not_before_its_number() -> None:
    before_number = _annotate("BP 120/80, PR 88, RR 20", "BP 120/80, PR 88, RR 20")
    assert {"G010", "G011"} <= set(_ids(before_number))  # still explained
    assert before_number.ambiguous_terms == []
    route = _annotate("Paracetamol supp 1 PR given", "Paracetamol supp 1 PR given")
    assert route.ambiguous_terms == ["PR"]
    # the rule reads the whole note: the quote may stop right after the term
    assert _annotate("PR 88 noted", "PR").ambiguous_terms == []


@pytest.mark.parametrize(
    ("note", "term", "locale"),
    [
        ("0200 Paracetamol 650 mg PR\n0400 T 37.8", "PR", Locale.EN_PH),
        ("Transferred to RR\n1400 VS taken", "RR", Locale.EN_PH),
        ("Transferred to RR. 1400 VS taken", "RR", Locale.EN_PH),
        ("for BT\n0600 consent signed", "BT", Locale.EN_PH),
        ("for BT. 0600 consent signed", "BT", Locale.EN_PH),
        ("noted HR\n0800 voided", "HR", Locale.EN_PH),
        ("checked BS\n0800 voided", "BS", Locale.EN_PH),
        ("Wt 176#\n0800 voided", "#", Locale.EN_US),
        ("Wt 176# . 1400 voided", "#", Locale.EN_US),
    ],
)
def test_a_number_on_the_next_line_or_after_a_stop_does_not_clear_the_flag(
    note: str, term: str, locale: Locale
) -> None:
    line = _annotate(note, note, locale=locale)
    assert term in line.ambiguous_terms


@pytest.mark.parametrize(
    ("note", "term"),
    [("PR 88 noted", "PR"), ("RR: 20", "RR"), ("HR=72", "HR"), ("BS \t110", "BS")],
)
def test_a_number_on_the_same_line_after_spaces_a_colon_or_equals_clears_it(
    note: str, term: str
) -> None:
    assert term not in _annotate(note, note).ambiguous_terms


@pytest.mark.parametrize(
    "note",
    [
        "SpO2 95% RA",
        "SpO2 98% @ RA, comfortable",  # gold case GC-03
        "SpO2 95%RA",  # gold case GC-05, glued
    ],
)
def test_ra_after_an_spo2_value_not_flagged(note: str) -> None:
    line = _annotate(note, note)
    assert "G014" in _ids(line)
    assert line.ambiguous_terms == []


def test_ra_elsewhere_is_flagged() -> None:
    assert _annotate("pt on RA since morning", "pt on RA").ambiguous_terms == ["RA"]


def test_siya_never_flagged() -> None:
    line = _annotate("sabi nya nahihilo siya", "nahihilo siya")
    assert "G071" in _ids(line)
    assert next(r for r in line.glossary_refs if r.entry_id == "G071").ambiguous is True
    assert line.ambiguous_terms == []


def test_ref_snapshot_keeps_meaning_and_version() -> None:
    entry = next(e for e in SEED.terms if e.id == "G033")
    line = _annotate("MS given IVTT as ordered.", "MS given")
    ref = next(r for r in line.glossary_refs if r.entry_id == "G033")
    assert ref.term == "MS"
    assert ref.entry_version == entry.version
    assert ref.ambiguous is True
    assert ref.meanings == tuple(m.text for m in entry.meanings_for(Locale.EN_PH))
    assert "morphine sulfate" in ref.meanings


def test_ambiguous_flag_leaves_the_status_alone() -> None:
    note = "MS given IVTT as ordered."
    for status in LineStatus:
        before = _line(note, "MS given", status=status)
        after = annotate_glossary(before, note, SEED, Locale.EN_PH)
        assert after.status is status
        assert after.model_copy(update={"glossary_refs": [], "ambiguous_terms": []}) == before


def test_one_ref_per_entry_in_order_of_first_appearance() -> None:
    note = "RR 20, MS given. MS again, c/o pain"
    line = _annotate(note, "RR 20, MS given", "MS again")
    ids = _ids(line)
    assert ids.index("G011") < ids.index("G033")
    assert ids.count("G033") == 1
    assert line.ambiguous_terms == ["MS"]


def _entry(
    *meanings: object,
    flag: str = "always",
    entry_id: str = "G900",
    term: str = "zork",
    variants: tuple[str, ...] = (),
) -> GlossaryEntry:
    return GlossaryEntry.model_validate(
        {
            "id": entry_id,
            "variants": variants,
            "term": term,
            "type": "shorthand",
            "meanings": list(meanings),
            "example": "zork noted",
            "ambiguous": len(meanings) > 1,
            "flag": flag,
        }
    )


def test_an_entry_with_no_meaning_for_the_locale_is_skipped() -> None:
    glossary = GlossaryFile(
        version="t",
        review_status="ai_reviewed",
        terms=(_entry({"text": "a thing", "regions": ["en-US"]}),),
    )
    line = _line("zork noted", "zork noted")
    assert annotate_glossary(line, "zork noted", glossary, Locale.EN_PH).glossary_refs == []
    us = annotate_glossary(line, "zork noted", glossary, Locale.EN_US)
    assert [r.entry_id for r in us.glossary_refs] == ["G900"]


def test_a_term_is_ambiguous_only_where_two_meanings_apply() -> None:
    glossary = GlossaryFile(
        version="t",
        review_status="ai_reviewed",
        terms=(_entry("a thing", {"text": "another thing", "regions": ["en-US"]}),),
    )
    line = _line("zork noted", "zork noted")
    ph = annotate_glossary(line, "zork noted", glossary, Locale.EN_PH)
    us = annotate_glossary(line, "zork noted", glossary, Locale.EN_US)
    assert (ph.glossary_refs[0].ambiguous, ph.ambiguous_terms) == (False, [])
    assert (us.glossary_refs[0].ambiguous, us.ambiguous_terms) == (True, ["zork"])


def test_annotation_tokenizes_the_note_once_per_draft(monkeypatch: pytest.MonkeyPatch) -> None:
    from nursing_core.glossary import tokens
    from nursing_core.pipeline import glossary_flags

    calls: list[str] = []
    real = tokens.note_tokens

    def counting(text: str) -> list[tokens.Token]:
        calls.append(text)
        return real(text)

    monkeypatch.setattr(glossary_flags, "note_tokens", counting)  # pyright: ignore[reportPrivateImportUsage]
    note = "RR 20, MS given. MS again"
    typed = typed_note(note)
    for quote in ("RR 20, MS given", "MS again"):
        annotate_glossary(_line(note, quote), note, SEED, Locale.EN_PH, typed=typed)
    assert calls == [note]
    # Nothing is kept between drafts: each one tokenizes its own note.
    annotate_glossary(_line(note, "MS again"), note, SEED, Locale.EN_PH)
    assert calls == [note, note]


@pytest.mark.parametrize(
    ("note", "quote", "entry", "terms"),
    [
        ("Pain 8/10, given MS.", "given MS", "G033", ["MS"]),
        ("Paracetamol supp given PR.", "Paracetamol supp given PR", "G010", ["PR"]),
        ("pt on RA.", "pt on RA", "G014", ["RA"]),
        ("MS: given IVTT", "MS", "G033", ["MS"]),
    ],
)
def test_a_term_just_before_a_full_stop_or_colon_is_found(
    note: str, quote: str, entry: str, terms: list[str]
) -> None:
    line = _annotate(note, quote)
    assert entry in _ids(line)
    assert line.ambiguous_terms == terms


def test_two_entries_on_the_same_span_do_not_crash() -> None:
    glossary = GlossaryFile(
        version="t",
        review_status="ai_reviewed",
        terms=(
            _entry("one thing", "two things"),
            _entry("another", entry_id="G901", term="zork2", variants=("zork",)),
        ),
    )
    line = annotate_glossary(_line("zork noted", "zork"), "zork noted", glossary, Locale.EN_PH)
    assert sorted(_ids(line)) == ["G900", "G901"]


def test_ms_before_the_patients_name_is_a_title_even_with_a_lowercase_particle() -> None:
    note = "Ms. dela Cruz awake, calm."
    quote = "Ms. dela Cruz awake"
    assert _annotate(note, quote).ambiguous_terms == ["MS"]  # the typed text alone can't tell
    named = annotate_glossary(_line(note, quote), note, SEED, Locale.EN_PH, names=["dela Cruz"])
    assert (named.glossary_refs, named.ambiguous_terms) == ([], [])
    other = "Ms. delacruzado awake"
    still = annotate_glossary(_line(other, other), other, SEED, Locale.EN_PH, names=["dela Cruz"])
    assert still.ambiguous_terms == ["MS"]


def test_the_name_checks_build_no_pattern_from_patient_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`re` caches every pattern it compiles, process-wide: a name must never become one."""
    from nursing_core.pipeline import glossary_flags

    class NoPatterns:
        def __getattr__(self, name: str) -> object:
            raise AssertionError(f"re.{name} was called while annotating")

    monkeypatch.setattr(glossary_flags, "re", NoPatterns())
    # Small letters after "Ms.": only the patient's names can say it is a title.
    note = "Ms. dela Cruz awake. Juan T. Santos c/o pain. Ms. delacruzado also."
    names = ["dela Cruz", "Juan", "Santos"]
    line = annotate_glossary(_line(note, note), note, SEED, Locale.EN_PH, names=names)
    assert line.ambiguous_terms == ["MS"]  # the last only: "delacruzado" is not "dela Cruz"
    assert "G098" not in _ids(line)  # "T." is Juan's middle initial


@pytest.mark.parametrize(
    ("note", "names"),
    [
        ("Juan T. Santos c/o pain", ["Juan", "Santos"]),  # between two parts of the name
        ("T. Santos c/o pain", ["Juan", "Santos"]),  # before one
        ("Juan T. Santos c/o pain", ["Juan", "Santos Reyes"]),  # begins a name of two words
        ("juan t. santos c/o pain", ["Juan", "Santos"]),  # typed in small letters
    ],
)
def test_a_middle_initial_is_not_temperature(note: str, names: list[str]) -> None:
    line = annotate_glossary(_line(note, note), note, SEED, Locale.EN_PH, names=names)
    assert "G098" not in _ids(line)
    assert line.ambiguous_terms == []


@pytest.mark.parametrize(
    "note",
    [
        "Juan T 37.8 c/o pain",  # no full stop: the vital sign
        "T. 37.8, Juan Santos c/o pain",  # a number after it
        "Juan T. Santosan c/o pain",  # the next word only begins like a name
    ],
)
def test_temperature_stays_temperature_next_to_a_name(note: str) -> None:
    line = annotate_glossary(_line(note, note), note, SEED, Locale.EN_PH, names=["Juan", "Santos"])
    assert "G098" in _ids(line)


@pytest.mark.parametrize(
    "note",
    ["BP 120/80, P.R. 88, R.R. 20", "B.S. 110 mg/dL", "H.R. 72 regular", "PR\xa088"],
)
def test_dotted_variants_and_a_no_break_space_before_a_number_are_not_flagged(note: str) -> None:
    assert _annotate(note, note).ambiguous_terms == []


@pytest.mark.parametrize("note", ["PR. 1400 VS taken", "for BT\n0600 consent signed"])
def test_a_stop_after_the_term_or_a_line_break_still_ends_the_reading(note: str) -> None:
    assert _annotate(note, note).ambiguous_terms != []
