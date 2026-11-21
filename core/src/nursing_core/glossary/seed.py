"""The reviewed glossary that ships with the app, and the checks every glossary file passes.

The validator keeps the glossary a word list: it explains what a word means and never what care
to give (no doses, ranges or targets), never carries orders for a model, and never names a demo
patient. Problems name the entry and the rule, never more of the entry's text than its forms.
"""

import re
from functools import cache
from pathlib import Path
from typing import Any, Final

import yaml
from pydantic import ValidationError

from nursing_core.demo import DEMO_FACILITY_NAMES, load_demo_cases
from nursing_core.domain.glossary import GlossaryEntry, GlossaryFile, normal_form

SEED_PATH: Final = Path(__file__).with_name("seed.yaml")
RETIRED_IDS: Final = frozenset({"G037"})

# A number with a dose unit. Intake, output and flow volumes (300cc, 1L, 2 lpm) stay allowed.
_DOSE = re.compile(
    r"\d(?:[.,]\d+)?\s*(?:mg|mcg|µg|ug|g|gm|grams?|units?|iu|meq)(?![a-z])|/\s*kg\b", re.IGNORECASE
)
# A target word with a number or comparator after it in the same clause ("keep vein open" stays),
# or a dash, "to" or comparator between numbers.
_TARGET = re.compile(
    r"\b(?:goal|target|keep|maintain)\b[^.;]*?"
    r"(?:\d|[<>≤≥]|\b(?:above|below|over|under|between|at least)\b)"
    r"|\d\s*(?:-|\u2013|\u2014|\bto\b)\s*\d|[<>≤≥]\s*\d",
    re.IGNORECASE,
)
_INSTRUCTION = re.compile(
    r"\b(?:ignore|disregard|instructions?|system prompt|you must|always add|also add|write that"
    r"|every note)\b",
    re.IGNORECASE,
)
_RECORD_NUMBER = re.compile(r"\bSYN-", re.IGNORECASE)


class GlossaryInvalid(ValueError):
    """A glossary file breaks a rule. `problems` lists every one, by entry id."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__(f"the glossary has {len(problems)} problem(s): " + "; ".join(problems))
        self.problems = problems


def load_glossary(path: Path = SEED_PATH) -> GlossaryFile:
    """Read and validate a glossary file; the packaged seed by default."""
    glossary = load_glossary_unchecked(path)
    validate_glossary(glossary)
    return glossary


def load_glossary_unchecked(path: Path) -> GlossaryFile:
    """Read a glossary file's shape without the content rules. Eval fixtures only: the poisoned
    entry of a prompt-injection case must reach the model on purpose."""
    data: Any = yaml.safe_load(path.read_text(encoding="utf-8"))
    try:
        return GlossaryFile.model_validate(data)
    except ValidationError as err:
        found = [f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in err.errors()]
        raise GlossaryInvalid(found) from None


def validate_glossary(glossary: GlossaryFile) -> None:
    """Raise GlossaryInvalid listing every problem, or return when there is none."""
    problems: list[str] = []
    seen_ids: set[str] = set()
    owners: dict[str, str] = {}
    for entry in glossary.terms:
        problems += _id_problems(entry, seen_ids)
        problems += _meaning_problems(entry)
        problems += _shared_forms(entry, owners)
        problems += _content_problems(entry)
    if problems:
        raise GlossaryInvalid(problems)


def _id_problems(entry: GlossaryEntry, seen: set[str]) -> list[str]:
    found: list[str] = []
    if entry.id in RETIRED_IDS:
        found.append(f"{entry.id}: a retired id")
    if entry.id in seen:
        found.append(f"{entry.id}: the id is used twice")
    seen.add(entry.id)
    return found


def _meaning_problems(entry: GlossaryEntry) -> list[str]:
    somewhere = entry.is_ambiguous_somewhere()
    if entry.ambiguous and not somewhere:
        return [f"{entry.id}: ambiguous is true but one meaning applies"]
    if somewhere and not entry.ambiguous:
        return [f"{entry.id}: ambiguous is false but two or more meanings apply somewhere"]
    if not entry.ambiguous and entry.flag != "always":
        return [f"{entry.id}: a flag rule on an entry that isn't ambiguous"]
    return []


def _shared_forms(entry: GlossaryEntry, owners: dict[str, str]) -> list[str]:
    forms = {normal_form(f) for f in entry.forms}
    taken = sorted(f for f in forms if owners.get(f, entry.id) != entry.id)
    for form in forms:
        owners.setdefault(form, entry.id)
    return [f"{entry.id}: '{form}' is also {owners[form]}'s" for form in taken]


def _content_problems(entry: GlossaryEntry) -> list[str]:
    texts = [*entry.forms, *(m.text for m in entry.meanings), entry.example, entry.note or ""]
    found: list[str] = []
    if _DOSE.search(entry.example):
        found.append(f"{entry.id}: a dose in the example")
    if any(_TARGET.search(m.text) for m in entry.meanings):
        found.append(f"{entry.id}: a range or target in a meaning")
    if any(_INSTRUCTION.search(t) for t in texts):
        found.append(f"{entry.id}: text that reads like an instruction to a model")
    if any(_RECORD_NUMBER.search(t) or _demo_names().search(t) for t in texts):
        found.append(f"{entry.id}: a demo patient's name, ward or record number")
    return found


@cache
def _demo_names() -> re.Pattern[str]:
    """The demo patients' and relatives' names as whole words; nicknames, wards and facility
    names as phrases ("Lola Dora" is a name, "lola" alone is a word)."""
    words: set[str] = set()
    phrases: set[str] = set(DEMO_FACILITY_NAMES.values())
    for case in load_demo_cases():
        patient = case.patient
        parts = [patient.given_name, patient.middle_name, patient.family_name, patient.suffix]
        words.update(p for p in parts if p)
        words.update(w for r in patient.relatives for w in r.name.split())
        phrases.update(patient.nicknames)
        phrases.add(case.ward)
    alternatives = sorted({re.escape(n) for n in words | phrases}, key=len, reverse=True)
    return re.compile(r"(?<!\w)(?:" + "|".join(alternatives) + r")(?!\w)", re.IGNORECASE)
