"""The source pack: the documents of one run, joined, and a quote found in the one it cites."""

import pytest
from nursing_core.domain.agent import SourceDoc
from nursing_core.domain.notes import Span
from nursing_core.pipeline.sources import SourcePack


def _note(doc_id: str, text: str, title: str = "note") -> SourceDoc:
    return SourceDoc(id=doc_id, kind="note", title=title, text=text)


def test_documents_are_joined_in_order_with_their_places() -> None:
    pack = SourcePack(
        [_note("n1", "first"), SourceDoc(id="vitals_trend", kind="chart", title="v", text="second")]
    )
    assert pack.source_text == "first\n\nsecond"
    assert [(s.id, s.kind, s.start, s.end) for s in pack.sources] == [
        ("n1", "note", 0, 5),
        ("vitals_trend", "chart", 7, 13),
    ]
    for source in pack.sources:
        assert pack.source_text[source.start : source.end] in ("first", "second")


def test_an_empty_document_is_left_out() -> None:
    pack = SourcePack([_note("n1", ""), _note("n2", "text")])
    assert [s.id for s in pack.sources] == ["n2"]
    assert pack.source_text == "text"
    assert pack.locate("n1", "text") is None


def test_two_documents_with_one_id_are_refused() -> None:
    with pytest.raises(ValueError, match="share an id"):
        SourcePack([_note("n1", "a"), _note("n1", "b")])


def test_a_quote_is_searched_only_in_the_source_it_cites() -> None:
    pack = SourcePack([_note("n1", "BP 90/60 at 14:00"), _note("n2", "BP 90/60 at 18:00")])
    n2 = pack.sources[1]
    span = pack.locate("n2", "BP 90/60")
    assert span == Span(start=n2.start, end=n2.start + len("BP 90/60"))
    assert pack.locate("n1", "BP 90/60") == Span(start=0, end=8)


def test_a_quote_that_is_not_in_that_source_or_an_unknown_id_has_no_span() -> None:
    pack = SourcePack([_note("n1", "BP 90/60"), _note("n2", "pain 5/10")])
    assert pack.locate("n1", "pain 5/10") is None
    assert pack.locate("n9", "BP 90/60") is None
    assert pack.locate("n1", "   ") is None


def test_a_quote_cannot_run_from_one_source_into_the_next() -> None:
    pack = SourcePack([_note("n1", "ends here"), _note("n2", "starts there")])
    assert pack.locate("n1", "here starts") is None
    assert pack.locate("n2", "here starts") is None
