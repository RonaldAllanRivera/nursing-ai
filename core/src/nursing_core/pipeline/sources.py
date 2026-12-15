"""The documents of one handoff run, joined into the one text its lines are checked against."""

from collections.abc import Sequence

from nursing_core.domain.agent import SourceDoc
from nursing_core.domain.handoff import SourceSpan
from nursing_core.domain.notes import Span
from nursing_core.pipeline.text import MatchText, find_span, prepare

# A blank line between documents, so a quote or a number reading never runs from one into the next.
_JOIN = "\n\n"


class SourcePack:
    """Every source of a run in one text, and where each one sits in it.

    A quote is searched in the one source it cites, so "BP 90/60" written in two notes points
    into the note the model named, not into the first note that happens to hold the same words.
    """

    def __init__(self, docs: Sequence[SourceDoc]) -> None:
        ids = [doc.id for doc in docs]
        if len(set(ids)) != len(ids):
            raise ValueError("a run passes each document once: two documents share an id")
        # An empty document is left out: a span can't be empty, and it holds nothing to cite.
        kept = [doc for doc in docs if doc.text]
        self.sources: list[SourceSpan] = []
        self._prepared: dict[str, tuple[int, MatchText]] = {}
        parts: list[str] = []
        position = 0
        for doc in kept:
            start = position
            end = start + len(doc.text)
            self.sources.append(
                SourceSpan(id=doc.id, kind=doc.kind, title=doc.title, start=start, end=end)
            )
            self._prepared[doc.id] = (start, prepare(doc.text))
            parts.append(doc.text)
            position = end + len(_JOIN)
        self.source_text: str = _JOIN.join(parts)

    def locate(self, source_id: str, quote: str) -> Span | None:
        """Where the quote is in that source, as a span of `source_text`; None when the id is
        unknown or the quote isn't in that source."""
        known = self._prepared.get(source_id)
        if known is None:
            return None
        start, text = known
        found = find_span(text, quote)
        if found is None:
            return None
        return Span(start=found.start + start, end=found.end + start)
