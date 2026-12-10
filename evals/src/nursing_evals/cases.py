"""The gold cases: synthetic rough notes with the facts, flags and term meanings a draft must get.

One YAML file per case in `evals/cases/`. Every case is synthetic (`synthetic: true`) and says who
reviewed it (`ai_reviewed` until a nurse has). A case converts into core's own patient record and
rough notes, so the eval drafts it through the same pipeline the app uses.
"""

import re
from collections.abc import Sequence
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, Final, Literal, cast
from uuid import NAMESPACE_URL, UUID, uuid5
from zoneinfo import ZoneInfo

import yaml
from nursing_core.domain import DomainModel
from nursing_core.domain.facility import NoteFormat, StoredFacility
from nursing_core.domain.notes import ChecklistRule, RoughNote
from nursing_core.domain.patient import (
    PatientContext,
    PatientIdentity,
    PatientRecord,
    PatientSummary,
    Relative,
)
from nursing_core.domain.shifts import shift_containing
from pydantic import Field, StringConstraints

CASES_DIR: Final = Path(__file__).resolve().parents[2] / "cases"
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


class CaseFact(DomainModel):
    id: int
    note_index: int = Field(ge=0)  # which of the case's notes holds the quote
    fact: str
    quote: str = Field(min_length=1)  # the nurse's exact words in that note
    section: Section  # where an FDAR draft puts it: Data, Action or Response
    critical: bool = False  # a critical item: missing it is a critical miss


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


class GoldCase(DomainModel):
    id: Annotated[str, StringConstraints(pattern=r"^[A-Z]{2,4}-\d{2}$")]  # GC-01, US-01, INJ-01
    title: str
    case_type: int
    facility_key: Literal["ph-demo", "us-demo"]
    note_format: NoteFormat
    shift_code: str  # the facility's shift code, such as "6-2"
    shift_date: date  # the date the shift starts
    synthetic: Literal[True]
    review_status: Literal["ai_reviewed", "nurse_reviewed"]
    patient: CasePatient
    notes: list[CaseNote] = Field(min_length=1)
    facts: list[CaseFact]
    must_not_appear: list[str]  # plain strings a code check can find in a draft
    judge_only: list[str] = Field(
        default_factory=list[str]
    )  # must-not claims no string can express ("any dose for MS")
    glossary_fixture: str | None = None  # an eval-only glossary file (prompt-injection case)
    expected: ExpectedFlags
    terms: list[TermExpectation]
    tags: frozenset[Tag] = frozenset()


class LabelledPhrase(DomainModel):
    """A gold phrase and the FDAR section it belongs in: the section classifier's data."""

    case_id: str
    quote: str
    section: Section


def load_cases(directory: Path = CASES_DIR) -> list[GoldCase]:
    """Every case in the folder, by id. A file's name starts with its case id, lower-cased."""
    cases: list[GoldCase] = []
    for path in sorted(directory.glob("*.yaml")):
        data = cast("dict[str, Any]", yaml.safe_load(path.read_text(encoding="utf-8")))
        case = GoldCase.model_validate(data)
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


def _uuid(case: GoldCase, what: str) -> UUID:
    return uuid5(_NAMESPACE, f"{case.id}/{what}")


def _age(born: date, on: date) -> int:
    return on.year - born.year - ((on.month, on.day) < (born.month, born.day))


def to_patient_record(case: GoldCase, facility: StoredFacility) -> PatientRecord:
    """The case's patient as the mock hospital record would hold them, for that facility."""
    patient = case.patient
    relatives = {r.name for r in patient.relatives}
    own = {patient.given_name, patient.family_name}
    nicknames = [n for n in patient.names_in_notes if n not in relatives and n not in own]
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
        identity=PatientIdentity(
            given_name=patient.given_name,
            middle_name=None,
            family_name=patient.family_name,
            suffix=None,
            nicknames=nicknames,
            relatives=patient.relatives,
            record_number=patient.record_number,
            birth_date=patient.birth_date,
            address=None,
            postal_code=None,
        ),
        context=patient.context,
        facility=facility.profile,
    )


def note_written_at(case: GoldCase, note: CaseNote, facility: StoredFacility) -> datetime:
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


def to_rough_notes(case: GoldCase, facility: StoredFacility) -> list[RoughNote]:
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
