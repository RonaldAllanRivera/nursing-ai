"""Clock times and dates as a line or a source writes them, and which time a line's reading is at.

A time is "18:00", "6:00 PM", "6 PM", or four digits that can't be taken for a dose or a reading:
they start with "0", are followed by "H" or "hrs", stand after "at", "@", "since", "until", "due",
"as of" or "time", or open a line before ":" or ",". "1800 mL" and "UO 1800" are no time. A date
is a day and a month name, "18 Nov" or "Nov 18", with or without a year.

A line's reading and its time belong together by where they stand. In a clause that writes the
time first ("at 05:00 BP 84/50") a reading takes the time before it, in one that writes it last
("BP 84/50 at 05:00") the time after it, and a clause with no time shares the one of a clause
beside it that was written the same way ("At 01:00 BP 94/58, HR 118"; "BP 94/58, HR 118 at
01:00"). Times joined by "and", "to" or a dash are one stretch, and a reading there may be at any
of them. A reading that none of this reaches has no time, and neither has an earlier one named for
comparison ("down from 94/58") unless a time follows it.
"""

import re
from bisect import bisect_right
from dataclasses import dataclass

from nursing_core.domain.notes import Span
from nursing_core.pipeline.unit_check import written_unit

_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
# Title case or capitals only: "may 2 tabs" is no date.
_MONTH_NAME = (
    r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|June?|July?|Aug(?:ust)?"
    r"|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
)
_MONTH = rf"(?:{_MONTH_NAME}|{_MONTH_NAME.upper()})(?![^\W\d_])"
_DAY = r"(?<![\d:./-])(?P<day>0?[1-9]|[12]\d|3[01])"
_YEAR = r"(?:,?[ \t]+(?P<year>(?:19|20)\d\d))?"
_DATES = (
    re.compile(rf"{_DAY}[ \t]+(?P<month>{_MONTH})\.?{_YEAR}"),
    re.compile(
        rf"(?<![^\W_])(?P<month>{_MONTH})\.?[ \t]+(?P<day>0?[1-9]|[12]\d|3[01])(?![\d:/]){_YEAR}"
    ),
)
_HALF = r"[ \t]?(?P<half>[aApP])\.?[mM]\.?(?![^\W_])"
_WITH_COLON = re.compile(
    rf"(?<![\d:./-])(?P<hour>[01]?\d|2[0-3]):(?P<minute>[0-5]\d)(?![\d]|:\d)(?:{_HALF})?"
)
_WHOLE_HOUR = re.compile(rf"(?<![\d:./-])(?P<hour>1[0-2]|[1-9]){_HALF}")
_FOUR_DIGITS = re.compile(
    r"(?<![\w:./-])(?P<hour>[01]\d|2[0-3])(?P<minute>[0-5]\d)"
    r"(?P<hours>[ \t]?(?:[hH]|[hH][rR][sS]?)(?![^\W_]))?(?![\w%]|[:./-]\d)"
)
# What says that four digits are a time.
_SAYS_TIME = re.compile(r"(?:(?<![^\W_])(?:at|since|until|due|as of|time)[ \t]*:?|@)[ \t]*$", re.I)


@dataclass(frozen=True, slots=True)
class ClockTime:
    span: Span
    minutes: int  # past midnight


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


def clock_times(text: str) -> list[ClockTime]:
    """Every clock time of a text, in order."""
    found: list[ClockTime] = []
    for match in _WITH_COLON.finditer(text):
        minutes = _minutes(int(match["hour"]), int(match["minute"]), match["half"])
        if minutes is not None:
            found.append(ClockTime(Span(start=match.start(), end=match.end()), minutes))
    for match in _WHOLE_HOUR.finditer(text):
        minutes = _minutes(int(match["hour"]), 0, match["half"])
        if minutes is not None:
            found.append(ClockTime(Span(start=match.start(), end=match.end()), minutes))
    for match in _FOUR_DIGITS.finditer(text):
        start = match.start()
        opens_a_line = text[max(0, start - 1) : start] in ("", "\n") and text[
            match.end() : match.end() + 1
        ] in (":", ",")
        if not (
            match["hour"].startswith("0")
            or match["hours"]
            or opens_a_line
            or _SAYS_TIME.search(text, max(0, start - 8), start)
        ):
            continue
        number = Span(start=start, end=match.end("minute"))
        if match["hours"] is None and written_unit(text, number) is not None:
            continue  # "0500 mL" is a volume
        minutes = int(match["hour"]) * 60 + int(match["minute"])
        found.append(ClockTime(Span(start=start, end=match.end()), minutes))
    return sorted(found, key=lambda time: time.span.start)


def calendar_dates(text: str) -> list[CalendarDate]:
    """Every date of a text written with a month name."""
    found = [
        CalendarDate(
            Span(start=match.start(), end=match.end()),
            int(match["day"]),
            _MONTHS.index(match["month"][:3].casefold()) + 1,
            None if match["year"] is None else int(match["year"]),
        )
        for pattern in _DATES
        for match in pattern.finditer(text)
    ]
    return sorted(found, key=lambda date: date.span.start)


# What makes two times one stretch: "between 01:00 and 05:00", "0100-0500".
_STRETCH = re.compile(r"[ \t]*(?:and|&|to|-|\u2013|\u2014|/)[ \t]*", re.IGNORECASE)


# An earlier reading named beside the one a line is about ("down from 94/58"): the time of the line
# is not its own. Its label may stand between ("was BP 94/58").
_COMPARED = re.compile(
    r"(?<![^\W_])(?:from|vs\.?|versus|than|was|previous(?:ly)?|prior|earlier)"
    r"[ \t]+(?:[^\W\d_][^\W_]*[ \t]+)?$",
    re.IGNORECASE,
)


def times_of_readings(
    text: str, readings: list[Span], times: list[ClockTime], stops: list[int]
) -> list[tuple[ClockTime, ...]]:
    """For each reading of a line, the time or stretch of times it is written at, else ().

    `readings` are the spans of the line's readings, `times` its clock times, both in order, and
    `stops` the places its clauses end.
    """
    stretches: list[list[ClockTime]] = []
    for time in times:
        if stretches and _STRETCH.fullmatch(text, stretches[-1][-1].span.end, time.span.start):
            stretches[-1].append(time)
        else:
            stretches.append([time])

    def clause(position: int) -> int:
        return bisect_right(stops, position)

    of_clause: dict[int, list[list[ClockTime]]] = {}
    for stretch in stretches:
        of_clause.setdefault(clause(stretch[0].span.start), []).append(stretch)
    # Whether a clause writes its first time before its first reading.
    time_first: dict[int, bool] = {}
    for number, written in of_clause.items():
        first = next((r.start for r in readings if clause(r.start) == number), None)
        time_first[number] = first is None or written[0][0].span.start < first

    def of(reading: Span) -> tuple[ClockTime, ...]:
        number = clause(reading.start)
        written = of_clause.get(number)
        if _COMPARED.search(text, max(0, reading.start - 32), reading.start):
            # Only a time written after it, in its own clause, is its own.
            after = [s for s in written or [] if s[0].span.start > reading.start][:1]
            return tuple(after[0]) if after else ()
        if written is not None:
            if time_first[number]:
                near = [s for s in written if s[0].span.start < reading.start][-1:]
            else:
                near = [s for s in written if s[0].span.start > reading.start][:1]
            return tuple(near[0]) if near else ()
        earlier = max((n for n in of_clause if n < number), default=None)
        if earlier is not None and time_first[earlier]:
            return tuple(of_clause[earlier][-1])
        later = min((n for n in of_clause if n > number), default=None)
        if later is not None and not time_first[later]:
            return tuple(of_clause[later][0])
        return ()

    return [of(reading) for reading in readings]
