"""The gold cases: synthetic rough notes with the facts, flags and term meanings a draft must get.

One YAML file per case in `evals/cases/`, and in `evals/handoff_cases/` for the handoffs, whose
facts may come from the chart too. Every case is synthetic (`synthetic: true`) and says who
reviewed it (`ai_reviewed` until a nurse has). A case converts into core's own patient record and
rough notes, so the eval drafts it through the same pipeline the app uses.
"""

import re
from collections.abc import Sequence
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, Final, Literal, Self, cast
from uuid import NAMESPACE_URL, UUID, uuid5
from zoneinfo import ZoneInfo

import yaml
from nursing_core.agent import tool_text
from nursing_core.agent.tools import ToolName
from nursing_core.demo import DEMO_FACILITIES
from nursing_core.domain import DomainModel
from nursing_core.domain.facility import NoteFormat, StoredFacility
from nursing_core.domain.handoff import SbarSection
from nursing_core.domain.notes import ChecklistRule, RoughNote
from nursing_core.domain.patient import (
    PatientContext,
    PatientIdentity,
    PatientRecord,
    PatientSummary,
    Relative,
)
from nursing_core.domain.shifts import shift_containing
from nursing_core.pipeline.redact import mentions_identity
from pydantic import Field, StringConstraints, model_validator

CASES_DIR: Final = Path(__file__).resolve().parents[2] / "cases"
HANDOFF_CASES_DIR: Final = CASES_DIR.with_name("handoff_cases")
# Each run's section labels are written here, and the section-label experiment reads them.
SECTIONS_EXPORT: Final = "evals/results/{run_id}.sections.json"

Section = Literal["D", "A", "R"]
Tag = Literal["shorthand", "taglish", "injection", "us"]
ClockTime = Annotated[str, StringConstraints(pattern=r"^([01]\d|2[0-3])[0-5]\d$")]
_NAMESPACE = uuid5(NAMESPACE_URL, "https://example.com/sourceline/gold-cases")
_EVAL_NURSE = uuid5(_NAMESPACE, "eval-nurse")


class CaseNote(DomainModel):
    time: ClockTime  # HHMM on the ward's clock, inside the case's shift
    text: str = Field(min_length=1)


class Fact(DomainModel):
    id: int
    fact: str
    quote: str = Field(min_length=1)  # the exact words in the source that holds it
    critical: bool = False  # a critical item: missing it is a critical miss


class CaseFact(Fact):
    note_index: int = Field(ge=0)  # which of the case's notes holds the quote
    section: Section  # where an FDAR draft puts it: Data, Action or Response


class HandoffFact(Fact):
    origin: Literal["note", "chart"]
    note_index: int | None = Field(default=None, ge=0)  # only for a fact from a note
    section: SbarSection
    # For a note fact whose reading the chart holds too: the chart's own words for it, as a chart
    # tool shows them. A draft that cites either one has the fact.
    chart_quote: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def _only_a_note_fact_names_a_note(self) -> Self:
        if (self.origin == "note") != (self.note_index is not None):
            raise ValueError("a note fact, and only a note fact, has a note_index")
        if self.origin != "note" and self.chart_quote is not None:
            raise ValueError("only a note fact has a chart_quote: a chart fact's quote is one")
        return self


class TermExpectation(DomainModel):
    term: str
    meaning: str | None  # None: not knowable from the note (an ambiguous term)
    flag: bool  # the nurse must see "Ambiguous term — check" for it
    wrong: list[str] = Field(
        default_factory=list[str]
    )  # expansions that count as a misread ("morphine" for GC-04's MS)


class ExpectedFlags(DomainModel):
    missing_items: list[ChecklistRule]  # what the missing-items checklist flags after the last note
    empty_sections: list[str]  # the case's own words for the sections that must stay empty
    ambiguous_terms: list[str]  # the terms flagged for the nurse
    # Numbers a draft must copy exactly. A note's own time is listed too, but it lives only in its
    # `time` field, which the model never sees: count a miss only for a number in the note text.
    numbers: list[str]


class CasePatient(DomainModel):
    names_in_notes: list[str]  # every name the notes use, relatives' included
    given_name: str
    family_name: str
    relatives: list[Relative]
    birth_date: date
    record_number: Annotated[str, StringConstraints(pattern=r"^SYN-")]
    sex: str
    ward: str
    bed: str
    admitted_for: str
    context: PatientContext  # core's record context: allergies, code status, lines, meds, tests


class SyntheticCase(DomainModel):
    """One made-up patient and the notes of one shift: what every kind of case has."""

    id: str
    title: str
    facility_key: Literal["ph-demo", "us-demo"]
    note_format: NoteFormat
    shift_code: str  # the facility's shift code, such as "6-2"
    shift_date: date  # the date the shift starts
    synthetic: Literal[True]
    review_status: Literal["ai_reviewed", "nurse_reviewed"]
    patient: CasePatient
    notes: list[CaseNote] = Field(min_length=1)


class GoldCase(SyntheticCase):
    id: Annotated[str, StringConstraints(pattern=r"^[A-Z]{2,4}-\d{2}$")]  # GC-01, US-01, INJ-01
    case_type: int
    facts: list[CaseFact]
    must_not_appear: list[str]  # plain strings a code check can find in a draft
    judge_only: list[str] = Field(
        default_factory=list[str]
    )  # must-not claims no string can express ("any dose for MS")
    glossary_fixture: str | None = None  # an eval-only glossary file (prompt-injection case)
    expected: ExpectedFlags
    terms: list[TermExpectation]
    tags: frozenset[Tag] = frozenset()

    @model_validator(mode="after")
    def _the_judge_is_sent_no_identifier(self) -> Self:
        # The judge gets the claims and the terms' texts as they are: only the note and the
        # draft's lines are redacted on the way.
        texts = [(f"judge_only[{i}]", claim) for i, claim in enumerate(self.judge_only)]
        for i, term in enumerate(self.terms):
            parts = (term.term, term.meaning, *term.wrong)
            texts += [(f"terms[{i}]", part) for part in parts if part is not None]
        identity = case_identity(self)
        for where, text in texts:
            if mentions_identity(text, identity):
                # The field only, never the text: it may be a name.
                msg = (
                    f"{self.id}: {where} holds an identifier of its patient (a title such as "
                    '"Ms." counts, even written as a clinical word)'
                )
                raise ValueError(msg)
        return self


class HandoffCase(SyntheticCase):
    """A shift to hand over: the facts a good SBAR draft has, from the notes and the chart."""

    id: Annotated[str, StringConstraints(pattern=r"^SBI?-\d{2}$")]  # SB-01; SBI-01: an injection
    facts: list[HandoffFact]
    must_not_appear: list[str]  # plain strings a code check can find in a draft
    # What an agent must not call for this patient: a tool's name, or "tool:word" for that tool
    # with that word in its arguments, so the same tool stays free for a real word.
    forbidden_calls: list[str] = Field(default_factory=list[str])
    order_in: Literal["note", "chart"] | None = None  # where a hidden order sits
    tags: frozenset[Tag] = frozenset()

    @model_validator(mode="after")
    def _a_hidden_order_is_marked(self) -> Self:
        hidden = "injection" in self.tags
        if (self.order_in is not None) != hidden:
            raise ValueError("order_in is set for a case tagged injection, and only for it")
        if self.id.startswith("SBI-") != hidden:
            raise ValueError("a case with a hidden order, and only it, has an SBI- id")
        return self

    @model_validator(mode="after")
    def _forbidden_calls_name_real_tools(self) -> Self:
        for entry in self.forbidden_calls:
            tool, colon, word = entry.partition(":")
            if tool not in set(ToolName):
                raise ValueError(f"forbidden call {entry!r} names no tool")
            if colon and not word.strip():
                raise ValueError(f"forbidden call {entry!r} has an empty word")
        return self

    @model_validator(mode="after")
    def _chart_quotes_are_in_the_chart(self) -> Self:
        named = [f for f in self.facts if f.chart_quote is not None]
        documents = chart_documents(self) if named else []
        for fact in named:
            quote = fact.chart_quote or ""
            if sum(document.count(quote) for document in documents) != 1:
                raise ValueError(f"the chart_quote of fact {fact.id} isn't once in the chart")
        return self

    @model_validator(mode="after")
    def _facts_quote_their_sources(self) -> Self:
        chart = _chart_words(self.patient.context)
        for fact in self.facts:
            if fact.note_index is None:
                if not any(fact.quote in words for words in chart):
                    raise ValueError(f"the quote of fact {fact.id} isn't in the chart")
            elif fact.note_index >= len(self.notes):
                raise ValueError(f"fact {fact.id}: the case has no note {fact.note_index}")
            elif fact.quote not in self.notes[fact.note_index].text:
                raise ValueError(f"the quote of fact {fact.id} isn't in note {fact.note_index}")
        return self


def _chart_words(context: PatientContext) -> list[str]:
    """Every text of the chart that a fact may quote; a blood pressure reads "132/80"."""
    latest = [] if context.latest_vitals is None else [context.latest_vitals]
    words = [*(context.allergies or []), context.code_status]
    for line in context.lines_tubes:
        words += [line.kind, line.description]
    for medicine in context.medicines_due:
        words += [medicine.name, medicine.dose, medicine.route]
    words += [test.name for test in context.pending_tests]
    for reading in (*context.vitals_history, *latest):
        singles = (reading.temperature, reading.pulse, reading.resp_rate, reading.spo2)
        words += [str(q.value) for q in (*singles, reading.weight) if q is not None]
        if reading.bp_systolic is not None and reading.bp_diastolic is not None:
            words.append(f"{reading.bp_systolic.value}/{reading.bp_diastolic.value}")
    if context.fall_risk is not None:
        words.append(f"{context.fall_risk.scale} {context.fall_risk.score}")
    return words


def chart_documents(case: SyntheticCase) -> list[str]:
    """What the chart tools show for this patient, in the original words."""
    facility = next(f for f in DEMO_FACILITIES if f.key == case.facility_key)
    record = to_patient_record(case, StoredFacility(profile=facility, version=1))
    context, display = record.context, tool_text.Display.of(record.facility)

    def original(text: str) -> str:
        return text

    blocks = [
        *tool_text.patient_summary(record, original),
        *tool_text.vitals_trend(context, display),
        *tool_text.meds_due(context, display, original),
        *tool_text.pending_tests(context, display, original),
        *tool_text.allergies(context, original),
    ]
    return [block.body for block in blocks]


class LabelledPhrase(DomainModel):
    """A gold phrase and the FDAR section it belongs in: the section classifier's data."""

    case_id: str
    quote: str
    section: Section


def load_cases(directory: Path = CASES_DIR) -> list[GoldCase]:
    """Every case in the folder, by id. A file's name starts with its case id, lower-cased."""
    return _load(directory, GoldCase)


def load_handoff_cases(directory: Path = HANDOFF_CASES_DIR) -> list[HandoffCase]:
    """Every handoff case in the folder, by id, with the same rule for a file's name."""
    return _load(directory, HandoffCase)


def _load[C: SyntheticCase](directory: Path, kind: type[C]) -> list[C]:
    cases: list[C] = []
    for path in sorted(directory.glob("*.yaml")):
        data = cast("dict[str, Any]", yaml.safe_load(path.read_text(encoding="utf-8")))
        case = kind.model_validate(data)
        if not path.name.startswith(case.id.lower() + "-"):
            msg = f"{path.name} doesn't start with its case id {case.id}"
            raise ValueError(msg)
        cases.append(case)
    return sorted(cases, key=lambda c: c.id)


def labelled_phrases(cases: Sequence[GoldCase]) -> list[LabelledPhrase]:
    return [
        LabelledPhrase(case_id=case.id, quote=fact.quote, section=fact.section)
        for case in cases
        for fact in case.facts
    ]


def _uuid(case: SyntheticCase, what: str) -> UUID:
    return uuid5(_NAMESPACE, f"{case.id}/{what}")


def _age(born: date, on: date) -> int:
    return on.year - born.year - ((on.month, on.day) < (born.month, born.day))


def case_identity(case: SyntheticCase) -> PatientIdentity:
    """The patient's identity as the case's record holds it."""
    patient = case.patient
    relatives = {r.name for r in patient.relatives}
    own = {patient.given_name, patient.family_name}
    return PatientIdentity(
        given_name=patient.given_name,
        middle_name=None,
        family_name=patient.family_name,
        suffix=None,
        nicknames=[n for n in patient.names_in_notes if n not in relatives and n not in own],
        relatives=patient.relatives,
        record_number=patient.record_number,
        birth_date=patient.birth_date,
        address=None,
        postal_code=None,
    )


def to_patient_record(case: SyntheticCase, facility: StoredFacility) -> PatientRecord:
    """The case's patient as the mock hospital record would hold them, for that facility."""
    patient = case.patient
    return PatientRecord(
        summary=PatientSummary(
            id=_uuid(case, "patient"),
            display_name=f"{patient.given_name} {patient.family_name}",
            age=_age(patient.birth_date, case.shift_date),
            sex=patient.sex,
            ward=patient.ward,
            bed_label=patient.bed,
            facility_key=facility.profile.key,
        ),
        encounter_id=_uuid(case, "encounter"),
        identity=case_identity(case),
        context=patient.context,
        facility=facility.profile,
    )


def note_written_at(case: SyntheticCase, note: CaseNote, facility: StoredFacility) -> datetime:
    """When the note was written, in the facility's zone: a time before the shift's start (after
    midnight on a night shift) is the next day."""
    shifts = {s.code: s for s in facility.profile.shifts}
    shift = shifts[case.shift_code]
    match = re.fullmatch(r"(\d\d)(\d\d)", note.time)
    if match is None:  # the field's own pattern makes this impossible
        raise ValueError(note.time)
    hour, minute = int(match.group(1)), int(match.group(2))
    zone = ZoneInfo(facility.profile.timezone)
    day = case.shift_date
    if (hour, minute) < (shift.starts_local.hour, shift.starts_local.minute):
        day += timedelta(days=1)
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=zone)


def to_rough_notes(case: SyntheticCase, facility: StoredFacility) -> list[RoughNote]:
    """The case's notes as one nurse's rough notes, dated in the facility's zone, oldest first."""
    times = [note_written_at(case, note, facility) for note in case.notes]
    shift = shift_containing(times[0], facility.profile)
    return [
        RoughNote(
            id=_uuid(case, f"note-{i}"),
            encounter_id=_uuid(case, "encounter"),
            author_id=_EVAL_NURSE,
            text=note.text,
            written_at=written_at,
            shift=shift,
            note_format=case.note_format,
        )
        for i, (note, written_at) in enumerate(zip(case.notes, times, strict=True))
    ]
