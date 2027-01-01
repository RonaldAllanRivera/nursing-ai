"""Clock times and dates as a line or a source writes them, and which time a line's reading is at.

A time is "18:00", "6:00 PM", "6 PM", or four digits that can't be taken for a dose or a reading:
they start with "0", are followed by "H", "hrs", "AM" or "PM", stand after a word that says so
("at", "@", "since", "by", "given", "simula"), open a sentence or a stretch ("1800 BP 106/64",
"From 1430 to 2030"), stand alone in brackets, or come next in a list after a time. "1800 mL",
"UO 1800" and "UO up from 1500 to 1800" are no time. "12NN" and "12 noon" are 12:00, "12MN" and
"24:00" are 00:00. Three or four digits before "AM" or "PM" are a time of the 12-hour clock: "1115
pm" is 23:15. A note may also write a time where a line may not (`possible_times`): four digits
after any word that is no quantity ("ROD informed 1805"), a bare hour after "at" or "@", "10p",
"9a", "830am" and "6.30 pm", and "noon" or "midnight".

Two times are one when they are the same minute of the day. One written with no AM or PM and not as
a 24-hour time ("8:00", but not "08:00" or "0800") may be either half of the day beside one that
says which (`same_time`). A date
is a day and a month name, "18 Nov" or "Nov 18", with or without a year.

A line's reading and its time belong together by where they stand, and only loosely: the nearest
stretch of times before the reading and the nearest after it may each be its own
(`times_of_reading`). Times joined by "and", "to", a comma or a dash are one stretch, and a reading
may be at any of them. A time right after "since" dates the start of a trend and is no reading's.
"""

import re
from dataclasses import dataclass, replace

from nursing_core.domain.notes import Span
from nursing_core.pipeline.unit_check import time_after, written_unit

_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
# Title case or capitals only: "may 2 tabs" is no date.
_MONTH_NAME = (
    r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|June?|July?|Aug(?:ust)?"
    r"|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
)
_IN_CAPITALS = rf"{_MONTH_NAME}|{_MONTH_NAME.upper()}"


def _date_patterns(names: str) -> tuple[re.Pattern[str], re.Pattern[str]]:
    """A day and a month in either order, the month written as one of `names`."""
    month = rf"(?P<month>{names})(?![^\W\d_])"
    day = r"(?P<day>0?[1-9]|[12]\d|3[01])"
    # "18 Nov 1930H" is a day and a time.
    year = r"(?:\.?,?[ \t]+(?P<year>(?:19|20)\d\d)(?!\d|[ \t]?[hH](?![^\W_])))?"
    return (
        re.compile(rf"(?<![\d:./-]){day}[ \t]+{month}{year}"),
        # "27 Nov 9 AM" has no "Nov 9" in it.
        re.compile(
            rf"(?<![^\W_])(?<!\b\d[ \t])(?<!\b\d\d[ \t]){month}\.?[ \t]+{day}"
            rf"(?![\d:/]|[ \t]?[aApP]\.?[mM]){year}"
        ),
    )


_DATES = _date_patterns(_IN_CAPITALS)
# A note may write a month in small letters, but "may" is a word of its own.
_NOTE_DATES = _date_patterns(rf"{_IN_CAPITALS}|(?!may){_MONTH_NAME.casefold()}")
# The stop after "PM" ends the sentence; the last one of "p.m." is its own.
_HALF = r"[ \t]?(?P<half>[aApP])(?:\.[mM]\.?|[mM])(?![^\W_])"
# Not inside a longer number, but "11am" is a time of its own in "7am-11am" and "7am/11am".
_STARTS = r"(?:(?<![\d:./-])|(?<=[aApP][mM][-/]))"
_WITH_COLON = re.compile(
    rf"{_STARTS}"
    r"(?:(?P<hour>[01]?\d|2[0-3]):(?P<minute>[0-5]\d)|(?P<end>24):00)(?![\d]|:\d)"
    rf"(?:{_HALF})?"
)
_NOON = re.compile(r"(?<![\w:./-])12[ \t]?(?:(?P<noon>noon|nn)|midnight|mn)(?!\w)", re.IGNORECASE)
_WHOLE_HOUR = re.compile(rf"{_STARTS}(?P<hour>1[0-2]|[1-9]){_HALF}")
# "1115 pm", and "930 pm" after "at": "metformin 500 pm" is a dose for the evening.
_NO_COLON = re.compile(rf"{_STARTS}(?P<hour>1[0-2]|0?[1-9])(?P<minute>[0-5]\d){_HALF}")
_AT = re.compile(r"(?:(?<![^\W_])at[ \t]+|@[ \t]*)$", re.IGNORECASE)
_FOUR_DIGITS = re.compile(
    r"(?<![\w:./-])(?P<hour>[01]\d|2[0-3])(?P<minute>[0-5]\d)"
    r"(?P<hours>[ \t]?(?:[hH]|[hH][rR][sS]?)(?![^\W_]))?"
    # "1000/min" is a rate.
    r"(?![\w%]|[:./-]\d|[ \t]?/[ \t]?[^\W\d_])"
)
_DAYS_END = re.compile(r"(?<![\w:./-])2400(?P<hours>[ \t]?[hH](?:[rR][sS]?)?)?(?![\w%]|[:./-]\d)")
# What says that four digits are a time.
_SAYS_TIME = re.compile(
    r"(?:(?<![^\W_])(?:at|since|until|till|due|as of|time|given|notified|latest|vitals|simula"
    r"|noong)[ \t]*:?|@)"
    r"[ \t]*$",
    re.IGNORECASE,
)
# "By 2030", but never how much something changed ("UO up by 1800").
_BY = re.compile(r"(?<![^\W_])by[ \t]+$", re.IGNORECASE)
_CHANGED = re.compile(
    r"(?<![^\W_])(?:up|down|rose|risen|fell|fallen|increased|decreased|dropped)[ \t]+by[ \t]+$",
    re.IGNORECASE,
)
# "From 1430" and "between 1430" open a stretch of time only where they open the sentence: "UO up
# from 1500 to 1800" is a reading.
_OPENS_A_STRETCH = re.compile(r"(?:\A|[\n.;(:])[ \t]*(?:from|between)[ \t]+$", re.IGNORECASE)
# A time that opens a line or a sentence, before punctuation or a reading ("1800 BP 106/64").
_OPENS = re.compile(r"(?:\A|[\n.;])[ \t]*$")
_OPENED = re.compile(
    r"[ \t]*[:,\-\u2013]|[ \t]+(?:BP|HR|PR|RR|BT|T|Temp|SpO2|O2 sat|note)(?![^\W_])"
)
# "(1430)", but not after a quantity ("UO (1800)").
_QUANTITY_BRACKET = re.compile(
    r"(?<![^\W_])(?:UO|intake|output|CBG|HGT|RBS|FBS|wt|weight|feeding|IVF)[ \t]*\([ \t]*$",
    re.IGNORECASE,
)
# Another time of the same list: "at 1430, 1800 and 2030".
_AFTER_A_TIME = re.compile(r"[ \t]*(?:,|and|&|to|-|\u2013)[ \t]*(?:and[ \t]+)?", re.IGNORECASE)
_ENDS_AN_ITEM = re.compile(r"[ \t]*(?:\Z|[.,;)\n\-\u2013]|(?:and|to|&)(?![^\W_]))", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class ClockTime:
    span: Span
    minutes: int  # past midnight, of the first half of the day when `either`
    half: bool = False  # whether it says which half of the day it is: "AM", "PM", "noon"
    either: bool = False  # whether it may be either half: "8:00", but not "08:00" or "0800"


def same_time(one: ClockTime, other: ClockTime) -> bool:
    """Whether two written times can be one: the same minute, or 12 hours apart when one says
    its half of the day and the other leaves it open."""
    if one.minutes == other.minutes:
        return True
    open_half = (one.either and other.half) or (other.either and one.half)
    return open_half and (one.minutes - other.minutes) % 720 == 0


@dataclass(frozen=True, slots=True)
class CalendarDate:
    span: Span
    day: int
    month: int
    year: int | None


def _minutes(hour: int, minute: int, half: str | None) -> int | None:
    if half is not None:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if half in "pP" else 0)
    return hour * 60 + minute


_TIME_IN_A_RANGE = r"(?:\d{1,2}:\d\d|\d{4})(?:[ \t]?(?:[aApP]\.?[mM]\.?|[hH](?:[rR][sS]?)?))?"
# The hyphen of "0100-0500", "10:00-11:30 PM" and "8-9 AM".
_RANGE = re.compile(
    rf"(?<![\d:./-])(?:{_TIME_IN_A_RANGE}|\d{{1,2}}(?=-\d{{1,2}}[ \t]?[aApP]\.?[mM](?![^\W_])))-"
    rf"(?={_TIME_IN_A_RANGE}(?![\d/-])|\d{{1,2}}[ \t]?[aApP]\.?[mM](?![^\W_]))"
)


def _with_open_ranges(text: str) -> str:
    """The text with an en dash between the two times of a range, so each is read on its own.
    Every character keeps its place."""
    return _RANGE.sub(lambda match: match.group()[:-1] + "\u2013", text)


def clock_times(text: str) -> list[ClockTime]:
    """Every clock time of a text, in order."""
    text = _with_open_ranges(text)
    found: list[ClockTime] = []
    for match in _WITH_COLON.finditer(text):
        span = Span(start=match.start(), end=match.end())
        if match["end"]:
            found.append(ClockTime(span, 0))
            continue
        hour, half = match["hour"], match["half"]
        minutes = _minutes(int(hour), int(match["minute"]), half)
        if minutes is not None:
            either = half is None and not hour.startswith("0") and int(hour) <= 12
            found.append(ClockTime(span, minutes, half is not None, either))
    for match in _WHOLE_HOUR.finditer(text):
        minutes = _minutes(int(match["hour"]), 0, match["half"])
        if minutes is not None:
            found.append(ClockTime(Span(start=match.start(), end=match.end()), minutes, half=True))
    for match in _NO_COLON.finditer(text):
        three = match.end("minute") - match.start() == 3
        if three and not _AT.search(text[max(0, match.start() - 8) : match.start()]):
            continue
        minutes = _minutes(int(match["hour"]), int(match["minute"]), match["half"])
        if minutes is not None:
            found.append(ClockTime(Span(start=match.start(), end=match.end()), minutes, half=True))
    with_a_half = {time.span.start for time in found}
    for match in _DAYS_END.finditer(text):
        if match["hours"] or _SAYS_TIME.search(text[max(0, match.start() - 24) : match.start()]):
            found.append(ClockTime(Span(start=match.start(), end=match.end()), 0))
    for match in _NOON.finditer(text):
        span = Span(start=match.start(), end=match.end())
        found.append(ClockTime(span, 720 if match["noon"] else 0, half=True))
    for match in _FOUR_DIGITS.finditer(text):
        number = Span(start=match.start(), end=match.end("minute"))
        if number.start in with_a_half:
            continue
        if match["hours"] is None and written_unit(text, number) is not None:
            continue  # "0500 mL" is a volume
        if not _is_a_time(text, match, found):
            continue
        minutes = int(match["hour"]) * 60 + int(match["minute"])
        found.append(ClockTime(Span(start=match.start(), end=match.end()), minutes))
    return sorted(found, key=lambda time: time.span.start)


# Four digits of a note that no word says are a time, each of a list too ("1400/1600/1800").
_LOOSE_DIGITS = re.compile(r"(?<![\w.:])(?P<hour>[01]\d|2[0-3])(?P<minute>[0-5]\d)(?![\w%]|[.:]\d)")
# What is written before a quantity, never before a time.
_QUANTITY = re.compile(
    r"(?:(?<![^\W_])(?:UO|urine|output|intake|in|out|I|O|total|balance|CBG|HGT|RBS|FBS|glucose|wt"
    r"|weight|feeding|drain|drained|aspirate|aspirated|residual|IVF|PNSS|NSS|PLRS?|LR|D5\w*|NS"
    r"|bolus|heparin|platelets?|plt|WBC|BP|HR|RR|of|no|room|rm|bed|local|year)[ \t]*[:=(~#]*"
    r"|\d[/-]\d{1,2}[/-]|#|(?<![^\W_])(?:from|to|by|->)[ \t]+)[ \t]*$",
    re.IGNORECASE,
)
_BARE_HOUR = re.compile(
    r"(?:(?<![^\W_])(?:at|since|until|till|by|around|before|after|alas)[ \t]+|@[ \t]*|~[ \t]*)"
    r"(?P<hour>1[0-2]|[1-9])(?![\w%:/-]|[.,]\d)",
    re.IGNORECASE,
)
_HALF_OF_THE_DAY = re.compile(
    r"(?<![^\W_])(?:(?P<noon>noon|NN|tanghali)|midnight|MN|hatinggabi)(?![^\W_])", re.IGNORECASE
)
# "10p", "9:30a", "7a-7p", and "830am" and "6.30 pm" with no "at" before them.
_SHORT_HALF = re.compile(
    r"(?<![\w:./])(?P<hour>1[0-2]|0?[1-9])(?:[:.]?(?P<minute>[0-5]\d))?"
    r"(?:(?P<half>[aApP])|[ \t]?(?P<whole>[aApP])\.?[mM]\.?)(?![^\W_])"
)


def possible_times(text: str) -> list[ClockTime]:
    """Every clock time of a note, in order, with the numbers and words that may well be one.
    They can bear out a line's time, and are never themselves checked as one."""
    found = clock_times(text)
    dates = [date.span for date in calendar_dates(text)]

    def is_new(span: Span) -> bool:
        taken = [time.span for time in found] + dates
        return not any(span.start < other.end and other.start < span.end for other in taken)

    for match in _SHORT_HALF.finditer(text):
        half = match["half"] or match["whole"]
        minutes = _minutes(int(match["hour"]), int(match["minute"] or 0), half)
        if minutes is not None:
            span = Span(start=match.start(), end=match.end())
            # "9:30a" was read as 9:30 of either half.
            found = [time for time in found if time.span.start != span.start]
            found.append(ClockTime(span, minutes, half=True))
    for match in _LOOSE_DIGITS.finditer(text):
        span = Span(start=match.start(), end=match.end())
        if (
            is_new(span)
            and written_unit(text, span) is None
            and not _QUANTITY.search(text[max(0, span.start - 24) : span.start])
        ):
            found.append(ClockTime(span, int(match["hour"]) * 60 + int(match["minute"])))
    for match in _BARE_HOUR.finditer(text):
        span = Span(start=match.start("hour"), end=match.end("hour"))
        if is_new(span) and written_unit(text, span) is None and time_after(text, span) is None:
            found.append(ClockTime(span, int(match["hour"]) * 60, either=True))
    for match in _HALF_OF_THE_DAY.finditer(text):
        span = Span(start=match.start(), end=match.end())
        if is_new(span):
            found.append(ClockTime(span, 720 if match["noon"] else 0, half=True))
    return sorted(found, key=lambda time: time.span.start)


def as_charted(time: ClockTime) -> ClockTime:
    """A time the chart writes: with no AM or PM it is a 24-hour time, whatever its hour."""
    return replace(time, either=False)


def _is_a_time(text: str, match: re.Match[str], found: list[ClockTime]) -> bool:
    """Whether four digits are read as a time, not a dose or a reading. `found` holds the times
    read so far, the four-digit ones before this match among them."""
    start, end = match.start(), match.end()
    if match["hour"].startswith("0") or match["hours"]:
        return True
    before = text[max(0, start - 24) : start]
    if _SAYS_TIME.search(before) or (_BY.search(before) and not _CHANGED.search(before)):
        return True
    # "\A" must mean the start of the text, not of the slice.
    if _OPENS_A_STRETCH.search(text[:start]) or (
        _OPENS.search(text[:start]) and _OPENED.match(text, end)
    ):
        return True
    if before.rstrip(" \t").endswith("(") and text[end:].lstrip(" \t").startswith(")"):
        return not _QUANTITY_BRACKET.search(before)
    listed = [t for t in found if _AFTER_A_TIME.fullmatch(text, t.span.end, start)]
    # The second time of "From 1430 to 2030" may go on into the sentence.
    return bool(listed) and (
        _ENDS_AN_ITEM.match(text, end) is not None
        or any(_OPENS_A_STRETCH.search(text[: t.span.start]) for t in listed)
    )


def calendar_dates(text: str, *, in_a_note: bool = False) -> list[CalendarDate]:
    """Every date of a text written with a month name, in small letters too `in_a_note`."""
    found = [
        CalendarDate(
            Span(start=match.start(), end=match.end()),
            int(match["day"]),
            _MONTHS.index(match["month"][:3].casefold()) + 1,
            None if match["year"] is None else int(match["year"]),
        )
        for pattern in (_NOTE_DATES if in_a_note else _DATES)
        for match in pattern.finditer(text)
    ]
    return sorted(found, key=lambda date: date.span.start)


# What makes two times one stretch: "between 01:00 and 05:00", "0100-0500", "at 01:00, 05:00".
_STRETCH = re.compile(
    r"[ \t]*(?:,[ \t]*(?:and[ \t]+)?|(?:and|&|to|->|-|\u2013|\u2014|\u2192|/)[ \t]*)",
    re.IGNORECASE,
)
_SINCE = re.compile(r"(?<![^\W_])since[ \t]+$", re.IGNORECASE)
_SENTENCE_END = re.compile(r"[.!?](?=\s|$)|\n")
# What makes a number the start of a change, up to the number it changed to: "84 to 112".
_CHANGES_TO = re.compile(
    r"[ \t]*(?:%|mm ?hg|/min|bpm|cpm|\u00b0[cf])?[ \t]*(?:to|->|\u2192)[ \t]*", re.IGNORECASE
)
# What may stand between a number and the time written straight after it: its unit, then "at",
# "@", "by" or a bracket.
_ATTACHED = re.compile(
    r"[ \t]*(?:%|mm ?hg|/min|bpm|cpm|\u00b0[cf])?[ \t]*(?:at|@|by|\()[ \t]*", re.IGNORECASE
)
# A word for something done: a time beside it is that deed's, not a measured reading's.
DEED = re.compile(
    r"(?<![^\W_])(?:given|gave|administered|notified|informed|called|started|held|refused|due"
    r"|seen|ordered)(?![^\W_])",
    re.IGNORECASE,
)


def sentence_of(text: str, at: Span) -> Span:
    """The sentence, or the line, that `at` stands in."""
    ends = [end.end() for end in _SENTENCE_END.finditer(text)]
    return Span(
        start=max((end for end in ends if end <= at.start), default=0),
        end=min((end for end in ends if end >= at.end), default=len(text)),
    )


def stretches_of(text: str, times: list[ClockTime]) -> list[list[ClockTime]]:
    """The times of a text in stretches: times joined by "and", "to", a comma or a dash are one."""
    out: list[list[ClockTime]] = []
    for time in times:
        if out and _STRETCH.fullmatch(text, out[-1][-1].span.end, time.span.start):
            out[-1].append(time)
        else:
            out.append([time])
    return out


@dataclass(frozen=True, slots=True)
class LineNumber:
    """A number of a line that is no time or date, and what it may be a reading of."""

    span: Span
    kinds: frozenset[str]  # its measures, or "dose"; empty when it could be anything


def times_of_reading(
    text: str, numbers: list[LineNumber], index: int, times: list[ClockTime]
) -> list[tuple[ClockTime, ...]]:
    """The times `numbers[index]` may be written at: the nearest stretch of times after it and the
    nearest before it, in that order, so long as each could be its own.

    A time belongs only to the nearest number of a kind: one that stands between a reading and a
    time, and may be of the same kind, takes it. A time in another sentence, or past a semicolon,
    is not the reading's, and neither is the time of something done ("given at 18:10") that of a
    measured reading. In "at 20:30, pulse up from 84 to 112" the time is not that of the 84.
    """
    stretches = stretches_of(text, times)
    # "Since 06:00" says when a trend began, not when its nearest reading was taken.
    stretches = [s for s in stretches if not _SINCE.search(text[: s[0].span.start])]
    reading = numbers[index]

    def could_be_its_own(low: int, high: int) -> bool:
        """Whether nothing in text[low:high], between the reading and a time, says otherwise."""
        if _SENTENCE_END.search(text, low, high) or ";" in text[low:high]:
            return False
        if "dose" not in reading.kinds and DEED.search(text, low, high):
            return False
        return not any(
            low <= other.span.start < high and (not other.kinds or other.kinds & reading.kinds)
            for other in numbers
            if other is not reading
        )

    def written_after_another(stretch: list[ClockTime]) -> bool:
        """Whether the stretch is written straight after a number of the reading's kind
        ("91% at 01:00"): it is that number's."""
        return any(
            other is not reading
            and other.kinds & reading.kinds
            and _ATTACHED.fullmatch(text, other.span.end, stretch[0].span.start)
            for other in numbers
        )

    starts_a_change = any(
        other.span.start >= reading.span.end
        and other.kinds & reading.kinds
        and _CHANGES_TO.fullmatch(text, reading.span.end, other.span.start)
        for other in numbers
    )

    found: list[tuple[ClockTime, ...]] = []
    after = next((s for s in stretches if s[0].span.start >= reading.span.end), None)
    if after is not None and could_be_its_own(reading.span.end, after[0].span.start):
        found.append(tuple(after))
    before = [s for s in stretches if s[-1].span.end <= reading.span.start]
    if (
        before
        and not starts_a_change
        and could_be_its_own(before[-1][-1].span.end, reading.span.start)
        and not written_after_another(before[-1])
    ):
        found.append(tuple(before[-1]))
    return found
