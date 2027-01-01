"""Lines planted in both free gates: wrong ones the line check must flag, each with a correct one
it must pass.

The gates compare counts with a baseline, and a check that stopped flagging would only lower them.
So every gate run first checks these lines, whose answers are known. They cost nothing and are all
synthetic. Each wrong line is one the check has missed, or one only a single part of it can catch.
"""

from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal
from typing import Final, NamedTuple

from nursing_core.agent.tool_text import Display, docs, meds_due, pending_tests, vitals_trend
from nursing_core.demo import load_demo_cases
from nursing_core.domain.agent import SourceDoc
from nursing_core.domain.facility import Locale, preset
from nursing_core.domain.handoff import ModelHandoffDraft, ModelHandoffLine, ModelSourceQuote
from nursing_core.domain.model_output import ModelLine
from nursing_core.domain.notes import FdarSection, LineStatus
from nursing_core.domain.patient import MedicineDue, PatientContext, PendingTest, Vitals
from nursing_core.domain.units import Quantity, Ucum, UnitDefaults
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
        (
            "metoprolol 25 mg PO held BP 88/50",
            "Metoprolol 25 mg PO given.",
            "Metoprolol 25 mg PO held.",
        ),
        (
            "insulin lispro 6 units SC due, CBG 62 so held",
            "Insulin lispro 6 units SC given.",
            "Insulin lispro 6 units SC held, CBG 62.",
        ),
        (
            "metoprolol 25 mg held losartan 50 mg given",
            "Metoprolol 25 mg given.",
            "Losartan 50 mg given.",
        ),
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
        ("NPO after MN for FBS", "NPO after noon for FBS.", "NPO after midnight for FBS."),
        (
            "Foley inserted 1115 pm, clear urine",
            "Foley inserted at 11:15 AM.",
            "Foley inserted at 11:15 PM.",
        ),
        (
            "morphine 2 mg IV given 10p",
            "Morphine 2 mg IV given at 10 AM.",
            "Morphine 2 mg IV given at 10 PM.",
        ),
        (
            "dialysis 7am-11am, UF 2L",
            "Dialysis 7 AM to 11 PM, UF 2 L.",
            "Dialysis 7 AM to 11 AM, UF 2 L.",
        ),
        ("admitted 18 Nov", "Admitted 19 Nov.", "Admitted 18 Nov."),
    )
)


_ZONE: Final = preset("PH", "planted", "Planted ward").zone()
_WARD: Final = Display(_ZONE, twelve_hour=False)


def _same(text: str) -> str:
    return text


def _note(text: str, at: str = "18:00") -> SourceDoc:
    return SourceDoc(id="n1", kind="note", title=f"Rough note at 18 Nov 2026 {at}", text=text)


def _at(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 11, 18, hour, minute, tzinfo=_ZONE)


def _vitals(hour: int, *values: str) -> Vitals:
    units = (Ucum.CEL, Ucum.PER_MIN, Ucum.PER_MIN, Ucum.MM_HG, Ucum.MM_HG, Ucum.PERCENT)
    names = ("temperature", "pulse", "resp_rate", "bp_systolic", "bp_diastolic", "spo2")
    measures = {
        name: Quantity(value=Decimal(value), unit=unit)
        for name, value, unit in zip(names, values, units, strict=True)
    }
    return Vitals(taken_at=_at(hour), weight=None, **measures)


def _medicine(name: str, dose: str, route: str, hour: int) -> MedicineDue:
    return MedicineDue(name=name, dose=dose, route=route, due_at=_at(hour), aliases=[])


# The chart answers are made by the code that makes the real ones, so that these lines are checked
# against the chart's own wording.
_CHART: Final = PatientContext(
    allergies=[],
    code_status="Full code",
    lines_tubes=[],
    medicines_due=[
        _medicine("enoxaparin", "40 mg", "SC", 9),
        _medicine("omeprazole", "40 mg", "IV", 6),
    ],
    pending_tests=[
        PendingTest(name="Blood culture", sent_at=_at(14), aliases=[]),
        PendingTest(name="CBC", sent_at=_at(16, 30), aliases=[]),
        PendingTest(name="CT abdomen", sent_at=None, aliases=[]),
    ],
    vitals_history=[_vitals(5, "38.1", "118", "28", "84", "50", "91")],
    latest_vitals=_vitals(13, "37.2", "88", "18", "112", "70", "97"),
    fall_risk=None,
)
(_VITALS,) = docs(vitals_trend(_CHART, _WARD))
(_DUE,) = docs(meds_due(_CHART, _WARD, _same))
(_DUE_12H,) = docs(meds_due(_CHART, Display(_ZONE, twelve_hour=True), _same))
(_PENDING,) = docs(pending_tests(_CHART, _WARD, _same))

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
        ((_VITALS,), "RR 88 at 13:00.", "HR 88 at 13:00."),
        ((_VITALS,), "BP 84/50 1300.", "BP 84/50 0500."),
        ((_DUE_12H,), "Enoxaparin due at 9:00 PM.", "Enoxaparin due at 0900."),
        (
            (_DUE,),
            "Enoxaparin 40 mg SC given at 09:00.",
            "Enoxaparin 40 mg SC to be given at 09:00.",
        ),
        (
            (_note("omeprazole 40 mg IV given 1705"), _DUE),
            "Omeprazole 40 mg IV given at 17:05, next due 09:00.",
            "Omeprazole 40 mg IV given at 17:05, next due 06:00.",
        ),
        ((_PENDING,), "Blood culture sent 1630.", "Blood culture sent 1400."),
        ((_PENDING,), "CT abdomen sent at 14:00.", "CT abdomen pending."),
        (
            (_note("PNSS 1 L started 1430, infusing well"),),
            "PNSS 1 L started at 18:00.",
            "At 18:00 PNSS 1 L infusing well.",
        ),
        (
            (_note("ROD informed 1305 of BP"), _VITALS),
            "ROD informed at 13:00.",
            "ROD informed at 13:05 for BP 112/70.",
        ),
        (
            (_note("refused morphine, paracetamol 1 g IV given"),),
            "Morphine given at 18:00.",
            "Paracetamol 1 g IV given at 18:00.",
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
