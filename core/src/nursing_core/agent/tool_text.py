"""The words each chart tool answers with. Pure functions: a tool's reading in, plain lines out.

An answer is one or more blocks, `<source id="…" title="…">` and the body. Titles are made from
fixed words and times only, never from chart or user text, so they need no escaping. A string that
came from the database or the glossary goes through `show` (the door redacts there); labels,
times, numbers and units are made here from typed fields and can't hold a name, so they don't.
Each builder is run twice: once with `show` that redacts, for the answer, and once with the
identity function, for the document in the original words.
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Final, Literal
from zoneinfo import ZoneInfo

from nursing_core.domain.agent import SourceDoc
from nursing_core.domain.facility import FacilitySettings
from nursing_core.domain.handoff import Handoff, SbarSection
from nursing_core.domain.notes import LineStatus, RoughNote
from nursing_core.domain.patient import PatientContext, PatientRecord, Vitals
from nursing_core.domain.units import Quantity, Ucum
from nursing_core.glossary.lookup import TermLookup

Show = Callable[[str], str]

_MONTHS: Final = [
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "May",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Oct",
    "Nov",
    "Dec",
]
_UNITS: Final = {Ucum.CEL: "°C", Ucum.DEG_F: "°F", Ucum.MM_HG: "mmHg", Ucum.LB: "lb"}
_OLD_AGE: Final = 90
_LINE_LABELS: Final = {
    LineStatus.SOURCE_FOUND: "",
    LineStatus.SUMMARY: " (a summary, not a quote)",
    LineStatus.NUMBER_MISMATCH: " (a number differs from its source)",
    LineStatus.NO_SOURCE: " (no source found)",
}


@dataclass(frozen=True)
class Block:
    """One part of an answer: the id the model cites, the tool's kind of source, and its lines."""

    id: str
    kind: Literal["note", "chart"]
    title: str
    body: str


@dataclass(frozen=True)
class Display:
    """How a facility writes a time: its zone, and 24 or 12 hours."""

    zone: ZoneInfo
    twelve_hour: bool

    @classmethod
    def of(cls, facility: FacilitySettings) -> "Display":
        return cls(facility.zone(), facility.clock == "12h")


def when(display: Display, instant: datetime) -> str:
    """ "12 Nov 2026 05:10", or "12 Nov 2026 5:10 AM" on a 12-hour clock, in the facility's zone."""
    local = instant.astimezone(display.zone)
    day = f"{local.day} {_MONTHS[local.month - 1]} {local.year}"
    if not display.twelve_hour:
        return f"{day} {local:%H:%M}"
    return f"{day} {local.hour % 12 or 12}:{local:%M} {'AM' if local.hour < 12 else 'PM'}"


def unit(code: Ucum) -> str:
    return _UNITS.get(code, code.value)


def _quantity(measure: Quantity) -> str:
    return f"{measure.value} {unit(measure.unit)}"


def _chart(id_: str, title: str, lines: Sequence[str]) -> list[Block]:
    return [Block(id_, "chart", title, "\n".join(lines))]


def patient_summary(record: PatientRecord, show: Show) -> list[Block]:
    summary, context = record.summary, record.context
    age = "90 or older" if summary.age >= _OLD_AGE else str(summary.age)
    lines = [
        f"Age: {age}",
        f"Sex: {show(summary.sex)}",
        f"Ward: {show(summary.ward)}",
        f"Bed: {show(summary.bed_label)}",
        f"Code status: {show(context.code_status)}",
    ]
    if context.lines_tubes:
        lines.append("Lines and tubes:")
        lines += [f"- {show(t.description)}" for t in context.lines_tubes]
    else:
        lines.append("Lines and tubes: none charted")
    risk = context.fall_risk
    if risk is None:
        lines.append("Fall risk: none charted")
    else:
        high = " (the chart marks it high)" if risk.high else ""
        lines.append(f"Fall risk: {show(risk.scale)} {risk.score}{high}")
    return _chart("patient_summary", "Patient summary", lines)


def shift_notes(notes: Sequence[RoughNote], display: Display, show: Show) -> list[Block]:
    if not notes:
        return _chart(
            "shift_notes", "Rough notes this shift", ["No rough notes on this shift yet."]
        )
    return [
        Block(
            f"n{number}",
            "note",
            f"Rough note at {when(display, note.written_at)}",
            show(note.text),
        )
        for number, note in enumerate(notes, start=1)
    ]


def _reading(vitals: Vitals, display: Display) -> str:
    measures = [
        ("temperature", vitals.temperature),
        ("pulse", vitals.pulse),
        ("respiratory rate", vitals.resp_rate),
    ]
    if vitals.bp_systolic and vitals.bp_diastolic:
        pressure = f"blood pressure {vitals.bp_systolic.value}/{_quantity(vitals.bp_diastolic)}"
    else:
        pressure = ""
        measures += [
            ("systolic blood pressure", vitals.bp_systolic),
            ("diastolic blood pressure", vitals.bp_diastolic),
        ]
    shown = [f"{label} {_quantity(measure)}" for label, measure in measures if measure]
    if pressure:
        shown.append(pressure)
    shown += [
        f"{label} {_quantity(measure)}"
        for label, measure in (("SpO2", vitals.spo2), ("weight", vitals.weight))
        if measure
    ]
    return f"{when(display, vitals.taken_at)}: {', '.join(shown) or 'no measures are charted'}"


def vitals_trend(context: PatientContext, display: Display) -> list[Block]:
    readings = [
        *context.vitals_history,
        *([context.latest_vitals] if context.latest_vitals else []),
    ]
    lines = [_reading(vitals, display) for vitals in readings] or ["No vital signs are charted."]
    return _chart("vitals_trend", "Vital signs, oldest first", lines)


def meds_due(context: PatientContext, display: Display, show: Show) -> list[Block]:
    # Name, dose and route with no comma between them: a comma ends a clause for the checks, which
    # would cut a dose off from its medicine and let two medicines trade doses.
    lines = [
        f"- {' '.join(show(part) for part in (m.name, m.dose, m.route) if part)}, "
        f"due {when(display, m.due_at)}"
        for m in context.medicines_due
    ]
    return _chart("meds_due", "Medicines due", lines or ["Nothing is listed as due."])


def pending_tests(context: PatientContext, display: Display, show: Show) -> list[Block]:
    lines = [
        f"- {show(t.name)}, "
        + (f"sent {when(display, t.sent_at)}" if t.sent_at else "no sent time is charted")
        for t in context.pending_tests
    ]
    return _chart("pending_tests", "Pending tests", lines or ["No tests are listed as pending."])


def allergies(context: PatientContext, show: Show) -> list[Block]:
    if context.allergies is None:
        lines = ["No allergy record."]
    elif not context.allergies:
        lines = ["None known."]
    else:
        lines = [f"- {show(allergy)}" for allergy in context.allergies]
    return _chart("allergies", "Allergies", lines)


def handoff_draft(handoff: Handoff | None, display: Display, show: Show) -> list[Block]:
    title = "Latest handoff draft"
    if handoff is None or handoff.draft is None:
        return _chart(
            "latest_handoff_draft", title, ["No handoff draft yet. This tool never starts one."]
        )
    lines = [
        "This is an unsigned draft written by an AI. It is not part of the record.",
        f"Requested: {when(display, handoff.created_at)}",
    ]
    for section in SbarSection:
        written = [line for line in handoff.draft.lines if line.section is section]
        lines += [
            f"{section.value}: {show(line.text)}{_LINE_LABELS[line.status]}" for line in written
        ] or [f"{section.value}: no lines"]
    return _chart("latest_handoff_draft", title, lines)


def term(found: TermLookup, show: Show, source_id: str) -> list[Block]:
    """The entry, never the word that was asked: an answer can't repeat what a nurse typed.

    Each lookup shows another text, so its caller gives each an id of its own.
    """
    if found.term is None:
        close = ", ".join(show(spelling) for spelling in found.close)
        lines = [
            "No entry matches that word.",
            f"Close spellings: {close}" if close else "No close spellings.",
        ]
        return _chart(source_id, "Word list, no match", lines)
    lines = [f"Entry: {show(found.term)}"]
    if found.ambiguous:
        lines.append(
            f"It has {len(found.meanings)} meanings here, and the word alone doesn't say"
            " which one the note means."
        )
        lines += [f"Meaning {n}: {show(m)}" for n, m in enumerate(found.meanings, start=1)]
    else:
        lines += [f"Meaning: {show(m)}" for m in found.meanings]
    return _chart(source_id, "Word list entry", lines)


def render(blocks: Sequence[Block]) -> str:
    return "\n".join(
        f'<source id="{block.id}" title="{block.title}">\n{block.body}\n</source>'
        for block in blocks
    )


def docs(blocks: Sequence[Block]) -> tuple[SourceDoc, ...]:
    return tuple(
        SourceDoc(id=block.id, kind=block.kind, title=block.title, text=block.body)
        for block in blocks
    )
