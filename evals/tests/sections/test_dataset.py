"""The section classifier's data: every gold phrase is a real phrase of its own case's notes."""

from nursing_core.pipeline.text import find_span, prepare
from nursing_evals.cases import load_cases
from nursing_evals.sections.dataset import SECTIONS, load_phrases

# Phrases core's quote matcher can't find, though they are the nurse's exact words. Pinned both
# ways: a matcher change that finds one fails here until the entry is removed. A digit glued after
# a full stop reads as a decimal (the rule that keeps ".5 mg" from matching a "5 mg" quote).
MATCHER_GAPS = {("GC-05", "02 sat 95%RA RR 20")}


def test_every_phrase_is_d_a_or_r_and_in_its_note() -> None:
    notes_by_case = {case.id: [note.text for note in case.notes] for case in load_cases()}
    phrases = load_phrases()
    assert {p.section for p in phrases} == set(SECTIONS)
    assert phrases
    for phrase in phrases:
        key = (phrase.case_id, phrase.quote)
        assert phrase.section in SECTIONS, key
        assert phrase.quote.strip(), key
        texts = notes_by_case[phrase.case_id]
        assert any(phrase.quote in text for text in texts), key
        found = any(find_span(prepare(text), phrase.quote) is not None for text in texts)
        if key in MATCHER_GAPS:
            assert not found, (*key, "the matcher finds it now")
        else:
            assert found, key


def test_a_phrase_is_told_apart_by_its_case_and_quote() -> None:
    keys = [(p.case_id, p.quote) for p in load_phrases()]
    assert len(set(keys)) == len(keys)  # the comparison with Claude keys on these


def test_phrases_come_in_case_id_order() -> None:
    case_ids = [p.case_id for p in load_phrases()]
    assert case_ids == sorted(case_ids)
