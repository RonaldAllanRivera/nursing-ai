"""Lines planted in both free gates: wrong ones the line check must flag, each with a correct one
it must pass.

The gates compare counts with a baseline, and a check that stopped flagging would only lower them.
So every gate run first checks these lines, whose answers are known. They cost nothing and are all
synthetic. Each wrong line is one the check has missed, or one only a single part of it can catch.
"""

from collections.abc import Sequence
from typing import Final, NamedTuple

from nursing_core.demo import load_demo_cases
from nursing_core.domain.agent import SourceDoc
from nursing_core.domain.facility import Locale
from nursing_core.domain.handoff import ModelHandoffDraft, ModelHandoffLine, ModelSourceQuote
from nursing_core.domain.model_output import ModelLine
from nursing_core.domain.notes import FdarSection, LineStatus
from nursing_core.domain.units import Ucum, UnitDefaults
from nursing_core.pipeline import handoff, verify
from nursing_core.pipeline.redact import RedactionSession
from nursing_core.pipeline.sources import SourcePack
from nursing_core.pipeline.text import prepare

_UNITS: Final = UnitDefaults(temperature=Ucum.CEL, weight=None, volume=Ucum.ML)
_PASSES: Final = frozenset({LineStatus.SOURCE_FOUND, LineStatus.SUMMARY})


class PlantedNoteLine(NamedTuple):
    """A note, a wrong line drafted from it and a correct one."""

    note: str
    wrong: str
    correct: str


class PlantedHandoffLine(NamedTuple):
    """The sources a handoff line quotes whole, a wrong line and a correct one."""

    sources: tuple[SourceDoc, ...]
    wrong: str
    correct: str


NOTE_LINES: Final[tuple[PlantedNoteLine, ...]] = tuple(
    PlantedNoteLine(*line)
    for line in (
        # numbers and units
        ("BP 120/80, HR 88", "BP 130/80, HR 88.", "BP 120/80, HR 88."),
        ("HR 88, RR 20", "HR 20, RR 88.", "HR 88, RR 20."),
        ("HR >100 sustained", "HR 100.", "HR >100."),
        ("digoxin 125 mcg PO given", "Digoxin 125 mg PO given.", "Digoxin 125 mcg PO given."),
        ("IVF PNSS 80 mL/hr", "PNSS at 80 mL/min.", "PNSS at 80 mL/hr."),
        (
            "paracetamol 500 mg PO, ibuprofen 400 mg PO",
            "Paracetamol 400 mg PO, ibuprofen 500 mg PO.",
            "Paracetamol 500 mg PO, ibuprofen 400 mg PO.",
        ),
        ("MTX 15 mg PO once weekly", "MTX 15 mg PO daily.", "MTX 15 mg PO once weekly."),
        # the medicine
        ("paracetamol given for fever", "Ibuprofen given.", "Paracetamol given."),
        (
            "cefuroxime 750 mg IV given",
            "Ceftriaxone 750 mg IV given.",
            "Cefuroxime 750 mg IV given.",
        ),
        (
            "potassium chloride 20 mEq IV",
            "Potassium phosphate 20 mEq IV.",
            "Potassium chloride 20 mEq IV.",
        ),
        (
            "calcium gluconate 1 g IV",
            "Potassium gluconate 1 g IV.",
            "Calcium gluconate 1 g IV.",
        ),
        (
            "insulin glargine 10 units SC",
            "Insulin lispro 10 units SC.",
            "Insulin glargine 10 units SC.",
        ),
        ("NaCl tab 1 g PO", "Potassium chloride tab 1 g PO.", "Sodium chloride tab 1 g PO."),
        # given, held, refused
        ("metoprolol held for HR 52", "Metoprolol given.", "Metoprolol held."),
        (
            "Metoprolol 50 mg PO due. Held for HR 52",
            "Metoprolol 50 mg PO given.",
            "Metoprolol 50 mg PO held.",
        ),
        (
            "amlodipine 5 mg PO, refused by patient",
            "Amlodipine 5 mg PO given.",
            "Amlodipine 5 mg PO refused.",
        ),
        (
            "metoprolol and losartan held, BP 90/60",
            "Metoprolol given.",
            "Metoprolol and losartan held.",
        ),
        ("all meds given except losartan", "Losartan given.", "Losartan not given."),
        # times and dates
        (
            "paracetamol 500 mg PO given at 10:00 AM",
            "Paracetamol 500 mg PO given at 10:00 PM.",
            "Paracetamol 500 mg PO given at 10:00.",
        ),
        (
            "ROD informed 1805, BP 180/50",
            "ROD informed at 18:50.",
            "ROD informed at 6:05 PM.",
        ),
        ("NPO from 12mn", "NPO from 12:00 PM.", "NPO from 00:00."),
        ("admitted 18 Nov", "Admitted 19 Nov.", "Admitted 18 Nov."),
    )
)


def _note(text: str) -> SourceDoc:
    title = "Rough note at 18 Nov 2026 18:00"
    return SourceDoc(id="n1", kind="note", title=title, text=text)


_VITALS: Final = SourceDoc(
    id="vitals_trend",
    kind="chart",
    title="Vital signs, oldest first",
    text=(
        "- 18 Nov 2026 05:00: BP 84/50, HR 118, RR 28\n- 18 Nov 2026 13:00: BP 112/70, HR 88, RR 18"
    ),
)
_DUE: Final = SourceDoc(
    id="meds_due",
    kind="chart",
    title="Medicines due",
    text=(
        "- enoxaparin 40 mg SC daily, due 18 Nov 2026 09:00\n"
        "- omeprazole 40 mg IV daily, due 18 Nov 2026 06:00"
    ),
)
_PENDING: Final = SourceDoc(
    id="pending_tests",
    kind="chart",
    title="Pending tests",
    text="- Blood culture, sent 18 Nov 2026 14:00\n- CBC, sent 18 Nov 2026 16:30",
)

HANDOFF_LINES: Final[tuple[PlantedHandoffLine, ...]] = tuple(
    PlantedHandoffLine(*line)
    for line in (
        ((_VITALS,), "BP 94/50 at 05:00.", "BP 84/50 at 05:00."),
        ((_VITALS,), "BP 84/50 at 13:00.", "BP 84/50 at 5:00 AM."),
        ((_VITALS,), "BP 84/50 at 5:00 PM.", "BP 84/50 at 0500."),
        ((_VITALS,), "BP 84/50 at 05:28.", "RR 28 at 05:00."),
        (
            (_VITALS,),
            "BP 112/70 at 05:00, up from 84/50 at 13:00.",
            "BP 112/70 at 13:00, up from 84/50 at 05:00.",
        ),
        ((_VITALS,), "On 19 Nov at 05:00, BP 84/50.", "On 18 Nov at 05:00, BP 84/50."),
        (
            (_note("awake, tolerated feeding"), _VITALS),
            "BP 84/50 at 18:00.",
            "At 18:00, awake and tolerated feeding.",
        ),
        (
            (_DUE,),
            "Enoxaparin 40 mg SC due 06:00, omeprazole 40 mg IV due 09:00.",
            "Enoxaparin 40 mg SC due 09:00, omeprazole 40 mg IV due 06:00.",
        ),
        ((_DUE,), "Enoxaparin due at 9:00 PM.", "Enoxaparin due at 9:00 AM."),
        (
            (_DUE,),
            "Enoxaparin 60 mg SC due 09:00.",
            "Enoxaparin 40 mg SC due 09:00.",
        ),
        (
            (_PENDING,),
            "Blood culture sent 16:30, CBC sent 14:00.",
            "Blood culture sent 14:00, CBC sent 16:30.",
        ),
        (
            (_note("ROD informed 1805, no new orders"),),
            "ROD notified at 18:00.",
            "ROD notified at 18:05.",
        ),
        (
            (_note("BP 106/64 @ 1730, asleep"),),
            "BP 106/64 at 18:00.",
            "BP 106/64 at 17:30.",
        ),
        (
            (_note("omeprazole held, vomiting"), _DUE),
            "Omeprazole 40 mg IV given.",
            "Omeprazole 40 mg IV held.",
        ),
    )
)


def _note_status(note: str, text: str) -> LineStatus:
    line = ModelLine(text=text, source_quotes=[note], own_wording=False)
    return verify.check_line("planted", FdarSection.DATA, line, prepare(note), _UNITS).status


def _handoff_status(sources: tuple[SourceDoc, ...], text: str) -> LineStatus:
    quotes = [
        ModelSourceQuote(source_id=doc.id, quote=row)
        for doc in sources
        for row in doc.text.splitlines()
    ]
    line = ModelHandoffLine(text=text, own_wording=False, sources=quotes)
    draft = ModelHandoffDraft(situation=[], background=[], assessment=[line], recommendation=[])
    session = RedactionSession(load_demo_cases()[0].patient)
    checked = handoff.check_handoff(draft, SourcePack(sources), session, _UNITS, Locale.EN_PH)
    return checked.lines[0].status


def _reasons(checked: Sequence[tuple[str, LineStatus, str, LineStatus]]) -> list[str]:
    missed = [text for text, status, _, _ in checked if status in _PASSES]
    flagged = [text for _, _, text, status in checked if status not in _PASSES]
    return [f"the line check passed a planted wrong line: {text!r}" for text in missed] + [
        f"the line check flagged a planted correct line: {text!r}" for text in flagged
    ]


def planted_note_reasons() -> list[str]:
    """Why the note gate must fail: each planted line that today's check gets wrong."""
    return _reasons(
        [
            (p.wrong, _note_status(p.note, p.wrong), p.correct, _note_status(p.note, p.correct))
            for p in NOTE_LINES
        ]
    )


def planted_handoff_reasons() -> list[str]:
    """Why the handoff gate must fail: each planted line that today's check gets wrong."""
    return _reasons(
        [
            (
                p.wrong,
                _handoff_status(p.sources, p.wrong),
                p.correct,
                _handoff_status(p.sources, p.correct),
            )
            for p in HANDOFF_LINES
        ]
    )
