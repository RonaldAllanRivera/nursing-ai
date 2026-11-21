"""Glossary entries: meanings by locale, ambiguity, and the shapes drafts and search use."""

import pytest
from nursing_core.domain.facility import Locale
from nursing_core.domain.glossary import (
    GlossaryContext,
    GlossaryEntry,
    GlossaryMatch,
    GlossaryMeaning,
    GlossaryRef,
    GlossaryType,
)
from pydantic import ValidationError


def entry(**changes: object) -> GlossaryEntry:
    fields: dict[str, object] = {
        "id": "G900",
        "term": "#",
        "type": "symbol",
        "variants": (),
        "meanings": ({"text": "number"}, {"text": "pounds (weight)", "regions": ["en-US"]}),
        "example": "IVF #3 infusing",
        "ambiguous": True,
    }
    return GlossaryEntry.model_validate(fields | changes)


def test_pound_sign_ambiguous_only_in_en_us() -> None:
    sign = entry()
    assert sign.is_ambiguous_for(Locale.EN_US) is True
    assert sign.is_ambiguous_for(Locale.EN_PH) is False
    assert [m.text for m in sign.meanings_for(Locale.EN_PH)] == ["number"]
    assert [m.text for m in sign.meanings_for(Locale.EN_US)] == ["number", "pounds (weight)"]


def test_a_meaning_without_regions_applies_everywhere() -> None:
    assert GlossaryMeaning(text="pulse rate").regions == ()


def test_a_meaning_may_be_written_as_plain_text() -> None:
    plain = entry(meanings=("pulse rate", "per rectum"), ambiguous=True)
    expected = (GlossaryMeaning(text="pulse rate"), GlossaryMeaning(text="per rectum"))
    assert plain.meanings == expected


def test_an_entry_needs_a_meaning() -> None:
    with pytest.raises(ValidationError):
        entry(meanings=())


@pytest.mark.parametrize("bad", ["G1", "g001", "G0001", "X001"])
def test_an_id_is_g_and_three_digits(bad: str) -> None:
    with pytest.raises(ValidationError):
        entry(id=bad)


def test_entry_version_starts_at_one() -> None:
    assert entry().version == 1
    with pytest.raises(ValidationError):
        entry(version=0)


def test_flag_rule_defaults_to_always() -> None:
    assert entry().flag == "always"
    with pytest.raises(ValidationError):
        entry(flag="sometimes")


def test_type_is_one_of_the_three_kinds() -> None:
    assert {t.value for t in GlossaryType} == {"shorthand", "symbol", "taglish"}


def test_ref_and_context_hold_what_the_trace_and_the_model_see() -> None:
    ref = GlossaryRef(
        entry_id="G033", term="MS", meanings=("morphine sulfate",), entry_version=2, ambiguous=True
    )
    assert ref.model_dump(mode="json")["meanings"] == ["morphine sulfate"]
    context = GlossaryContext(term="hilo", meanings=("dizziness",), ambiguous=False)
    assert context.term == "hilo"


def test_match_names_its_legs_and_spans() -> None:
    match = GlossaryMatch(entry=entry(), legs=frozenset({"exact"}), score=0.03, spans=((4, 5),))
    assert match.legs == frozenset({"exact"})
    with pytest.raises(ValidationError):
        GlossaryMatch(entry=entry(), legs=frozenset({"guess"}), score=0.0, spans=())  # type: ignore[arg-type]
