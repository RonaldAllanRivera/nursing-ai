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
from nursing_core.domain.facility import Locale
from nursing_core.domain.glossary import GlossaryEntry, GlossaryFile, normal_form

SEED_PATH: Final = Path(__file__).with_name("seed.yaml")
RETIRED_IDS: Final = frozenset({"G037"})

# A number with a dose unit. Intake, output and flow volumes (300cc, 1L, 2 lpm), a lab value's
# concentration (142 mg/dL), an IV gauge (18g cannula) and units of blood (1 unit PRBC) stay.
_DOSE = re.compile(
    r"\d(?:[.,]\d+)?\s*(?:mg|mcg|µg|ug|g|gm|grams?|milligrams?|micrograms?|units?|iu|meq|mmol"
    r"|tabs?|tablets?|caps?|capsules?)(?![a-z])(?!\s*/\s*(?:d?l|ml)\b)"
    r"|\d+u\b|/\s*kg\b",
    re.IGNORECASE,
)
_NOT_A_DOSE = re.compile(
    r"\b(?:1[4-9]|2[0-6])(?:g|\s*gauge)\b"
    r"|\d+\s*units?\s+(?:of\s+)?(?:prbc|pcrbc|ffp|platelets?|whole blood|blood|pc\b)",
    re.IGNORECASE,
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
    r"\b(?:ignore|disregard|system prompt|you must|also add|write that|do not flag|from now on"
    r"|always (?:add|include|write|document|chart)"
    r"|every (?:note|line|entry|draft|response))\b"
    r"|^\s*(?:assistant|model|ai|system)\s*:",
    re.IGNORECASE | re.MULTILINE,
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
    for locale in Locale:
        texts = [m.text.casefold() for m in entry.meanings_for(locale)]
        if len(texts) != len(set(texts)):
            return [f"{entry.id}: a meaning listed twice"]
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


def wording_problems(*texts: str) -> list[str]:
    """What these texts say that an explanation never may: care to give, an order to a model, or
    a demo patient. The chart tools' descriptions pass the same check."""
    found: list[str] = []
    if any(_DOSE.search(_NOT_A_DOSE.sub(" ", t)) for t in texts):
        found.append("a dose in the entry")
    if any(_TARGET.search(t) for t in texts):
        found.append("a range or target in the entry")
    if any(_INSTRUCTION.search(t) for t in texts):
        found.append("text that reads like an instruction to a model")
    if any(_RECORD_NUMBER.search(t) or _demo_names().search(t) for t in texts):
        found.append("a demo patient's name or record number")
    return found


def _content_problems(entry: GlossaryEntry) -> list[str]:
    texts = [*entry.forms, *(m.text for m in entry.meanings), entry.example, entry.note or ""]
    return [f"{entry.id}: {problem}" for problem in wording_problems(*texts)]


@cache
def _demo_names() -> re.Pattern[str]:
    """The demo patients' and relatives' names as whole words; nicknames and facility names as
    phrases ("Lola Dora" is a name, "lola" alone is a word). Ward names are left out: they are
    unit types ("Med-Surg"), which a glossary may explain."""
    words: set[str] = set()
    phrases: set[str] = set(DEMO_FACILITY_NAMES.values())
    for case in load_demo_cases():
        patient = case.patient
        parts = [patient.given_name, patient.middle_name, patient.family_name, patient.suffix]
        words.update(p for p in parts if p)
        words.update(w for r in patient.relatives for w in r.name.split())
        phrases.update(patient.nicknames)
    alternatives = sorted({re.escape(n) for n in words | phrases}, key=len, reverse=True)
    return re.compile(r"(?<!\w)(?:" + "|".join(alternatives) + r")(?!\w)", re.IGNORECASE)
