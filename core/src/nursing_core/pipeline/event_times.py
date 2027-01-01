"""What a time of a line says it is the time of: an event of a note, or a row of the chart.

A note's title says when the note was written. It may date anything the note tells of, but not
what the note itself gives another time for: in a note of 18:00 that says "ROD informed 1805",
"BP 106/64 at 18:00" stands and "ROD notified at 18:00" does not (`dated_otherwise`).

A chart lists medicines due and tests sent one to a row, each with its time. A time of the line
written beside a row's name must be that row's (`moved_from_their_rows`): with both rows quoted,
"Enoxaparin due 06:00, omeprazole due 09:00" is no reading of the chart's 09:00 and 06:00.

Both read only what stands close by. Words that come between ("enoxaparin given at 21:00, next
due 09:00") make a time something else's, and then nothing is flagged.
"""

import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from itertools import pairwise

from nursing_core.domain.notes import Span
from nursing_core.pipeline.clock_times import ClockTime, same_time
from nursing_core.pipeline.drug_words import names, normal_form

_WORD = re.compile(r"[^\W\d_]+")


def _set_of(text: str) -> frozenset[str]:
    return frozenset(text.split())


_CLAUSE_END = re.compile(r"[,;:()\n]|[.!?](?=\s|$)")
# Words for one deed, as a draft may write another of them than the note does.
_DEEDS = {
    word: number
    for number, words in enumerate(
        (
            "given gave administered took taken received",
            "notified notify informed inform aware called relayed referred updated told",
            "started start hooked initiated commenced resumed infused infusing",
            "inserted insert placed catheterized",
            "sent send collected drawn extracted taken obtained",
            "turned turn repositioned reposition positioned",
            "seen examined visited assessed evaluated",
            "held withheld hold",
            "refused declined",
            "removed discontinued pulled stopped ended",
            "transferred moved wheeled transported",
            "admitted arrived",
            "voided urinated",
            "vomited vomiting vomit emesis nagsuka pagsusuka suka",
        )
    )
    for word in words.split()
}
# Words that say nothing of which event it is.
_PLAIN = _set_of(
    "the and for with was were has had been not now then still per via note notes nurse shift "
    "patient pasyente this that from until since after before about around noted well "
    "nov dec jan feb mar apr may jun jul aug sep oct hrs hour hours"
)


def _words(text: str) -> set[str]:
    return {
        form
        for form in (normal_form(word) for word in _WORD.findall(text))
        if len(form) >= 3 and form not in _PLAIN
    }


def _same_event(one: str, other: str) -> bool:
    if one == other or (one in _DEEDS and _DEEDS[one] == _DEEDS.get(other)):
        return True
    alike = len(one) >= 5 and len(other) >= 5 and one[:5] == other[:5]
    return alike or names(one, [other])


def _event_of(text: str, at: Span, labels: Collection[str]) -> set[str]:
    """The words of the clause a time stands in, or, when it stands alone, of the clause after
    it ("At 18:00, ROD notified"), else of the one before."""
    cuts = [m.start() for m in _CLAUSE_END.finditer(text) if not at.start <= m.start() < at.end]
    starts = [0, *(cut + 1 for cut in cuts)]
    clauses = list(zip(starts, [*cuts, len(text)], strict=True))
    here = next(i for i, (low, high) in enumerate(clauses) if low <= at.start <= high)
    for index in (here, here + 1, here - 1):
        if 0 <= index < len(clauses):
            low, high = clauses[index]
            clause = text[low:high]
            if index == here:
                clause = f"{text[low : at.start]} {text[at.end : high]}"
            if found := _words(clause) - set(labels):
                return found
    return set()


_A_NOTE = re.compile(r"[ \t]*(?:rough[ \t]+)?notes?(?![^\W_])", re.IGNORECASE)


def dated_otherwise(
    text: str,
    time: ClockTime,
    note: str,
    times: Sequence[ClockTime],
    given: Sequence[ClockTime],
    labels: Collection[str],
) -> bool:
    """Whether a time of the line, which only the note's title bears out, stands beside an event
    that the note gives another time for. `times` are the times the quotes of that note write,
    placed in `note`; one the line writes too (`given`) leaves the title's time alone. `labels`
    are words of measured readings: those are compared by their numbers elsewhere."""
    if _A_NOTE.match(text, time.span.end):
        return False  # "per the 18:00 note"
    event = _event_of(text, time.span, labels)
    for other in times:
        if any(same_time(other, written) for written in given):
            continue
        theirs = _event_of(note, other.span, labels)
        if any(_same_event(one, two) for one in event for two in theirs):
            return True
    return False


def beside(text: str, low: int, high: int, labels: Collection[str]) -> bool:
    """Whether only labels, units and joining words stand in text[low:high], between a reading
    and a time: "BP 84/50, HR 118 at 05:40"."""
    return all(
        normal_form(word) in labels or normal_form(word) in _BETWEEN_READINGS
        for word in _WORD.findall(text[low:high])
    )


_BETWEEN_READINGS = _set_of(
    "at by is was and with then now of on taken checked rechecked recheck ra room air o spo "
    "sats "
    "mmhg mm hg bpm cpm min c f l lpm via nc blood pressure pulse rate heart respiratory "
    "temperature vitals vs v s latest last repeat repeated"
)


@dataclass(frozen=True, slots=True)
class DueRow:
    """A chart row of a medicine due or a test sent: its name's words, and its time."""

    name: tuple[str, ...]
    sent: bool
    times: tuple[ClockTime, ...]  # placed in the joined source text


_DUE_ROW = re.compile(r"- (?P<name>.+), (?P<what>due|sent) ")
_A_NUMBER = re.compile(r"\s*\d")


def due_row(row: str, times: Sequence[ClockTime]) -> DueRow | None:
    """A line of "Medicines due" or "Pending tests" as a `DueRow`; None for any other line."""
    match = _DUE_ROW.match(row)
    if match is None or not times:
        return None
    sent = match["what"] == "sent"
    name = match["name"] if sent else re.split(r"\s+(?=\d)", match["name"], maxsplit=1)[0]
    words = tuple(normal_form(word) for word in _WORD.findall(name))
    return DueRow(words, sent, tuple(times)) if words else None


# What may stand between a row's name and its time with no "due" or "sent" written there.
_BESIDE_A_ROW = _set_of(
    "at is are was on for by next dose and the give pending po iv im sc sq subq sl pr ngt neb "
    "mg mcg g ml units unit iu meq mmol tab tabs cap caps am pm h hrs due sent scheduled "
    "result results still awaiting medicines meds medicine tests test include includes "
    "jan feb mar apr may jun jul aug sep oct nov dec"
)
_ANCHOR = {
    True: re.compile(r"(?<![^\W_])(?:sent|collected|drawn)(?![^\W_])", re.IGNORECASE),
    False: re.compile(r"(?<![^\W_])(?:due|scheduled|next)(?![^\W_])", re.IGNORECASE),
}
# A time beside one of these is the time of something else.
_ANOTHER_DEED = re.compile(
    r"(?<![^\W_])(?:given|gave|administered|last|held|refused|started|ordered|notified|informed"
    r"|received|resulted|released|followed|asleep|seen)(?![^\W_])",
    re.IGNORECASE,
)
_READING = re.compile(r"(?<![^\W_])(?:BP|HR|PR|RR|T|Temp|SpO2|CBG|UO)[ \t]*[:=]?[ \t]*\d")
_SEGMENT_END = re.compile(r"[;\n]|[.!?](?=\s|$)")
_AND = re.compile(r"(?<![^\W_])and(?![^\W_])|&|\+", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class _Mention:
    span: Span
    rows: tuple[DueRow, ...]


def _mentions(text: str, rows: Sequence[DueRow]) -> list[_Mention]:
    """Where the line names a row, by all the words of its name, or by the first when no other
    row starts with it."""
    words = [(normal_form(m.group()), m.start(), m.end()) for m in _WORD.finditer(text)]
    by_name: dict[tuple[str, ...], list[DueRow]] = {}
    for row in rows:
        by_name.setdefault(row.name, []).append(row)
    firsts = [name[0] for name in by_name]
    found: dict[int, _Mention] = {}

    def is_named(written: str, word: str, sent: bool) -> bool:
        return written in (word, f"{word}s") or (not sent and names(word, [written]))

    for name, theirs in sorted(by_name.items(), key=lambda item: -len(item[0])):
        sent = theirs[0].sent
        short = not sent and len(name) > 1 and firsts.count(name[0]) == 1
        for parts in (name, name[:1]) if short else (name,):
            for index in range(len(words) - len(parts) + 1):
                window = words[index : index + len(parts)]
                if window[0][1] in found or any(
                    other.span.start < window[-1][2] and window[0][1] < other.span.end
                    for other in found.values()
                ):
                    continue
                if all(is_named(w[0], p, sent) for w, p in zip(window, parts, strict=True)):
                    span = Span(start=window[0][1], end=window[-1][2])
                    found[span.start] = _Mention(span, tuple(theirs))
    return [found[start] for start in sorted(found)]


def _leads_to(text: str, low: int, high: int, sent: bool) -> bool:
    """Whether a time at one end of text[low:high] is that of the row named at the other."""
    between = text[low:high]
    if _ANOTHER_DEED.search(between) or _READING.search(between):
        return False
    if _ANCHOR[not sent].search(between) and not _ANCHOR[sent].search(between):
        return False  # "blood culture result due at 18:00" is no time it was sent
    return _ANCHOR[sent].search(between) is not None or all(
        normal_form(word) in _BESIDE_A_ROW for word in _WORD.findall(between)
    )


def moved_from_their_rows(
    text: str, stretches: Sequence[Sequence[ClockTime]], rows: Sequence[DueRow]
) -> list[tuple[tuple[ClockTime, ...], DueRow]]:
    """Each stretch of the line's times written beside the name of a row that has none of them,
    with that row.

    Within a sentence or up to a semicolon, a line that opens with a time writes each time before
    what it is the time of ("At 06:00: omeprazole, enoxaparin"), and any other line after it.
    Names joined by "and" share the time after them, and as many times as names are taken in
    order ("blood culture and CBC sent 14:00 and 16:30").
    """
    mentions = _mentions(text, rows)
    if not mentions or not stretches:
        return []
    cuts = [0, *(m.end() for m in _SEGMENT_END.finditer(text)), len(text)]
    out: list[tuple[tuple[ClockTime, ...], DueRow]] = []
    for low, high in pairwise(cuts):
        named = [m for m in mentions if low <= m.span.start < high]
        timed = [s for s in stretches if low <= s[0].span.start < high]
        if not named or not timed:
            continue
        times_first = timed[0][0].span.start < named[0].span.start
        for index, mention in enumerate(named):
            sent = mention.rows[0].sent
            if times_first:
                before = [s for s in timed if s[-1].span.end <= mention.span.start]
                stretch = before[-1] if before else None
                # Past the other names under one heading, the words between are theirs.
                since = [m for m in named[:index] if stretch and m.span.start > stretch[0].span.end]
                until = since[0].span.start if since else mention.span.start
                clear = stretch and _leads_to(text, stretch[-1].span.end, until, sent)
                order = None
            else:
                stretch = next((s for s in timed if s[0].span.start >= mention.span.end), None)
                last = index
                while (
                    stretch
                    and last + 1 < len(named)
                    and named[last + 1].span.start < stretch[0].span.start
                ):
                    last += 1
                joined = last == index or _AND.search(
                    text, named[last - 1].span.end, named[last].span.start
                )
                clear = (
                    stretch
                    and joined
                    and _leads_to(text, named[last].span.end, stretch[0].span.start, sent)
                )
                first = index
                while first > 0 and not any(
                    named[first - 1].span.end <= s[0].span.start < named[first].span.start
                    for s in timed
                ):
                    first -= 1
                in_order = stretch is not None and len(stretch) == last - first + 1 > 1
                order = index - first if in_order else None
            if not stretch or not clear:
                continue
            written = [stretch[order]] if order is not None else list(stretch)
            own = [time for row in mention.rows for time in row.times]
            if not any(same_time(time, other) for time in written for other in own):
                out.append((tuple(written), mention.rows[0]))
    return out
