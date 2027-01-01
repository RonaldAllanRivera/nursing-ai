"""What a time of a line says it is the time of: an event of a note, or a row of the chart.

A note's title says when the note was written. It may date anything the note tells of, but not
what the note itself gives another time for: in a note of 18:00 that says "ROD informed 1805",
"BP 106/64 at 18:00" stands and "ROD notified at 18:00" does not (`dated_otherwise`). A state is not
the deed that began it: "PNSS started 1430, infusing well" bears out "At 18:00 PNSS infusing well".
Nor is one reading another: "pain 8/10 1600, pain 3/10 now" bears out "Pain 3/10 at 18:00".

A chart lists medicines due and tests sent one to a row, each with its time. A time of the line
written beside a row's name must be that row's (`moved_from_their_rows`): with both rows quoted,
"Enoxaparin due 06:00, omeprazole due 09:00" is no reading of the chart's 09:00 and 06:00. No chart
row says that anything was given, so none bears out the time it was (`given_at`).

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
# Words for one deed, as a draft may write another of them than the note does. A word may be in two.
_GIVING = _set_of("given gave administered took taken received")
_SENDING = _set_of("sent send collected drawn extracted taken obtained")
_TELLING = _set_of("notified notify informed inform aware called relayed referred updated told")
_SEEING = _set_of("seen examined visited assessed evaluated rounds rounded")
_DEED_GROUPS = (
    _GIVING,
    _SENDING,
    _TELLING,
    _set_of("started start hooked initiated commenced resumed"),
    _set_of("changed replaced renewed hooked"),
    _set_of("inserted insert placed catheterized"),
    _set_of("turned turn repositioned reposition positioned"),
    _SEEING,
    _set_of("held withheld hold"),
    _set_of("refused declined"),
    _set_of("removed discontinued pulled stopped ended"),
    _set_of("transferred moved wheeled transported"),
    _set_of("admitted arrived"),
    _set_of("voided urinated"),
    _set_of("vomited vomiting vomit emesis nagsuka pagsusuka suka"),
)
_DEEDS = frozenset[str]().union(*_DEED_GROUPS)
_BY_A_DOCTOR = _TELLING | _SEEING
# These stand for any deed: "wound care done", "made rounds".
_ANY_DEED = _set_of("done made performed completed")
# Words that say nothing of which event it is.
_PLAIN = _set_of(
    "the and for with was were has had been not now then still per via note notes nurse shift "
    "patient pasyente this that from until since after before about around noted well "
    "nov dec jan feb mar apr may jun jul aug sep oct hrs hour hours first second third last next"
)


def _words(text: str) -> set[str]:
    return {
        form
        for form in (normal_form(word) for word in _WORD.findall(text))
        if len(form) >= 3 and form not in _PLAIN
    }


def _same_event(one: str, other: str) -> bool:
    if one == other or any(one in deed and other in deed for deed in _DEED_GROUPS):
        return True
    alike = len(one) >= 5 and len(other) >= 5 and one[:5] == other[:5]
    return alike or names(one, [other])


def _event_of(
    text: str, at: Span, labels: Collection[str], times: Sequence[ClockTime]
) -> tuple[set[str], str]:
    """The words of the clause a time stands in, or, when it stands alone, of the clause after
    it ("At 18:00, ROD notified"), else of the one before; and that clause. A clause with a
    reading in it ("BP 94/56 at 14:30, ROD informed") is the time's own, and one with another of
    the `times` in it is that one's."""
    cuts = [m.start() for m in _CLAUSE_END.finditer(text) if not at.start <= m.start() < at.end]
    starts = [0, *(cut + 1 for cut in cuts)]
    clauses = list(zip(starts, [*cuts, len(text)], strict=True))
    here = next(i for i, (low, high) in enumerate(clauses) if low <= at.start <= high)
    for index in (here, here + 1, here - 1):
        if 0 <= index < len(clauses):
            low, high = clauses[index]
            if index != here and any(low <= time.span.start < high for time in times):
                continue
            clause = text[low:high]
            if index == here:
                clause = f"{text[low : at.start]} {text[at.end : high]}"
            if found := _words(clause) - set(labels):
                return found, clause
            if index == here and _A_NUMBER.search(clause):
                break
    return set(), ""


def _is_a_deed(word: str) -> bool:
    return word in _DEEDS or (len(word) >= 5 and word.endswith("ed"))


def _same_deed_told(event: set[str], theirs: set[str], clause: str) -> bool:
    """Whether a clause of the line tells of the note's event, and not of a state after it: it
    names the same deed, says nothing the note's clause does not, gives a dose, or tells of a deed
    on the same thing where the note's clause names none. One deed on two things is two events
    ("paracetamol given", "ketorolac given"), but a doctor has many names."""
    shared = {one for one in event if any(_same_event(one, two) for two in theirs)}
    things, their_things = (
        {word for word in words if not _is_a_deed(word)} for words in (event, theirs)
    )
    if not shared or (
        things and their_things and not shared & things and not shared & _BY_A_DOCTOR
    ):
        return False
    return (
        shared == event
        or any(map(_is_a_deed, shared))
        or _A_DOSE.search(clause) is not None
        or bool(event & _ANY_DEED)
        or (bool(event & _DEEDS) and not theirs & _DEEDS)
    )


def _same_deed_on_it(event: set[str], theirs: set[str]) -> bool:
    """Whether both tell of one deed on one thing ("ROD informed"). Medicines given and tests sent
    are left out: the chart's own rows say when they are due or were sent."""
    shared = {one for one in event if any(_same_event(one, two) for two in theirs)}
    return len(shared) > 1 and any(map(_is_a_deed, shared - _GIVING - _SENDING))


def _another_reading(clause: str, theirs: str) -> bool:
    """Whether both clauses write numbers, none of them the same: "pain 3/10" and "pain 8/10"
    are two readings. A dose is left to the number checks."""
    ours, other = set(_A_NUMBER.findall(clause)), set(_A_NUMBER.findall(theirs))
    return bool(ours and other) and not ours & other and not _A_DOSE.search(clause)


_A_NUMBER = re.compile(r"\d+(?:[./:]\d+)*")
# A dose, but no rate: "ketorolac 30 mg IV at 18:00" is a dose given, "heparin 1000 units/hr" runs.
_A_DOSE = re.compile(
    r"\d[ \t]?(?:mg|mcg|g|units?|iu|meq|tabs?|caps?)(?![^\W_]|[ \t]?/)", re.IGNORECASE
)
_NONE_OF_IT = re.compile(
    r"(?<![^\W_])(?:no|none|without|walang?|denies|denied)(?![^\W_])", re.IGNORECASE
)
_BEGAN = re.compile(r"(?<![^\W_])(?:since|from|simula|mula|noong)[ \t]*$", re.IGNORECASE)
_BY_THEN = re.compile(r"(?<![^\W_])as[ \t]+of[ \t]*$", re.IGNORECASE)
_A_NOTE = re.compile(r"[ \t]*(?:rough[ \t]+)?notes?(?![^\W_])", re.IGNORECASE)


def dated_otherwise(
    text: str,
    time: ClockTime,
    note: str,
    times: Sequence[ClockTime],
    given: Sequence[ClockTime],
    labels: Collection[str],
    *,
    deeds_only: bool = False,
) -> bool:
    """Whether a time of the line, which the note's own text does not write, stands beside an event
    that the note gives another time for: the same deed, or words that are all the event's.
    `times` are the times the quotes of that note write,
    placed in `note`; one the line writes too (`given`) leaves the title's time alone. `labels`
    are words of measured readings: those are compared by their numbers elsewhere. With
    `deeds_only`, for a time a chart row is at, only the same deed on the same thing counts."""
    if _A_NOTE.match(text, time.span.end):
        return False  # "per the 18:00 note"
    if _BY_THEN.search(text[: time.span.start]):
        return False
    event, clause = _event_of(text, time.span, labels, given)
    began = _BEGAN.search(text[: time.span.start]) is not None
    if not began and _NONE_OF_IT.search(clause):
        return False  # "no vomiting at 18:00" is a state
    for other in times:
        if any(same_time(other, written) for written in given):
            continue
        if not began and _BEGAN.search(note[: other.span.start]):
            continue  # "NPO since 1600": at 18:00 too
        theirs, their_clause = _event_of(note, other.span, labels, times)
        if _another_reading(clause, their_clause):
            continue
        if (
            _same_deed_on_it(event, theirs)
            if deeds_only
            else _same_deed_told(event, theirs, clause)
        ):
            return True
    return False


_GIVEN_OR_DUE = re.compile(
    r"(?<![^\W_])(?:(?P<due>be(?:ing)?[ \t]+(?:given|administered)|due|next|scheduled|give|again"
    r"|repeat|sent|refused|declined|held|withheld|omitted)|(?P<given>given|gave|administered|received))(?![^\W_])",
    re.IGNORECASE,
)


def given_at(text: str, time: ClockTime, times: Sequence[ClockTime]) -> str | None:
    """The words that say something was given at this time: "ketorolac given at 22:00", "at 22:00
    cefuroxime was given"; None for any other time, as in "to be given at 22:00". They reach no
    further than the next of the line's `times`."""
    cuts = [0, *(m.end() for m in _SEGMENT_END.finditer(text)), len(text)]
    low = max(cut for cut in cuts if cut <= time.span.start)
    high = min(cut for cut in cuts if cut >= time.span.end)
    said = list(_GIVEN_OR_DUE.finditer(text, low, time.span.start))
    if said:
        before = max((t.span.end for t in times if t.span.end <= time.span.start), default=low)
        return text[max(low, before) : time.span.end] if said[-1]["given"] else None
    if text[low : time.span.start].strip(" \t(").casefold() not in ("", "at", "@", "by"):
        return None
    comma = text.find(",", time.span.end, high)
    first = _GIVEN_OR_DUE.search(text, time.span.end, high if comma < 0 else comma)
    if first is None or first["given"] is None:
        return None
    after = min((t.span.start for t in times if t.span.start >= time.span.end), default=high)
    return text[time.span.start : min(high, after)]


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
    """A chart row of a medicine due or a test sent: its name's words, and its time, if it has
    one."""

    name: tuple[str, ...]
    sent: bool
    times: tuple[ClockTime, ...]  # placed in the joined source text


_DUE_ROW = re.compile(r"- (?P<name>.+), (?P<what>due|sent|no sent time is charted)(?![^\W_])")


def due_row(row: str, times: Sequence[ClockTime]) -> DueRow | None:
    """A line of "Medicines due" or "Pending tests" as a `DueRow`; None for any other line."""
    match = _DUE_ROW.match(row)
    if match is None or not (times or match["what"].startswith("no")):
        return None
    sent = match["what"] != "due"
    name = match["name"] if sent else re.split(r"\s+(?=\d)", match["name"], maxsplit=1)[0]
    words = tuple(normal_form(word) for word in _WORD.findall(name))
    return DueRow(words, sent, tuple(times)) if words else None


# What may stand between a row's name and its time with no "due" or "sent" written there.
_BESIDE_A_ROW = _set_of(
    "at is are was on for by next dose and the give pending mouth subcutaneous subcutaneously "
    "intravenous intravenously orally po iv im sc sq subq sl pr ngt neb "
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
_NEXT = re.compile(
    r"(?<![^\W_])(?:next(?:[ \t]+dose)?(?:[ \t]+is)?(?:[ \t]+due)?|due[ \t]+(?:again|next)|again)"
    r"[ \t]*(?:at|@|on)?[ \t]*(?:\d{1,2}[ \t]+[A-Za-z]{3,9}[ \t]*(?:at|,)?[ \t]*)?$",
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
    text: str,
    stretches: Sequence[Sequence[ClockTime]],
    rows: Sequence[DueRow],
    noted: Sequence[ClockTime] = (),
) -> list[tuple[tuple[ClockTime, ...], DueRow]]:
    """Each stretch of the line's times written beside the name of a row that has none of them,
    with that row. A time the cited notes write too (`noted`) may be when it was given or seen: it
    is the row's only where the line says "due" or "sent".

    Within a sentence or up to a semicolon, a line that opens with a time writes each time before
    what it is the time of ("At 06:00: omeprazole, enoxaparin"), and any other line after it.
    Names joined by "and" share the time after them, and as many times as names are taken in
    order ("blood culture and CBC sent 14:00 and 16:30"). A time after "next due" is that of the
    name before it, whatever stands between.
    """
    mentions = _mentions(text, rows)
    if not mentions or not stretches:
        return []
    cuts = [0, *(m.end() for m in _SEGMENT_END.finditer(text)), len(text)]
    out: list[tuple[tuple[ClockTime, ...], DueRow]] = []

    def check(written: Sequence[ClockTime], mention: _Mention) -> None:
        own = [time for row in mention.rows for time in row.times]
        if not any(same_time(time, other) for time in written for other in own):
            out.append((tuple(written), mention.rows[0]))

    for low, high in pairwise(cuts):
        named = [m for m in mentions if low <= m.span.start < high]
        timed = [s for s in stretches if low <= s[0].span.start < high]
        if not named or not timed:
            continue
        times_first = timed[0][0].span.start < named[0].span.start
        for index, mention in enumerate(named):
            sent = mention.rows[0].sent
            until_next = named[index + 1].span.start if index + 1 < len(named) else high
            for stretch in timed if not sent else ():
                start = stretch[0].span.start
                if mention.span.end <= start < until_next and _NEXT.search(
                    text, mention.span.end, start
                ):
                    check(stretch, mention)
            if times_first:
                before = [s for s in timed if s[-1].span.end <= mention.span.start]
                stretch = before[-1] if before else None
                # Past the other names under one heading, the words between are theirs.
                since = [m for m in named[:index] if stretch and m.span.start > stretch[0].span.end]
                until = since[0].span.start if since else mention.span.start
                between = (stretch[-1].span.end, until) if stretch else (0, 0)
                clear = stretch and _leads_to(text, *between, sent)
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
                between = (named[last].span.end, stretch[0].span.start) if stretch else (0, 0)
                clear = stretch and joined and _leads_to(text, *between, sent)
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
            if not _ANCHOR[sent].search(text, *between) and all(
                any(same_time(time, other) for other in noted) for time in stretch
            ):
                continue
            check([stretch[order]] if order is not None else stretch, mention)
    return out
