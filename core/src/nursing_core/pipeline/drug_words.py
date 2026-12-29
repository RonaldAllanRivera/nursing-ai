"""The medicine words of a draft line, and whether the words the nurse quoted name them too.

A drug word is the word a dose belongs to, or the object of "given", "gave", "administered",
"held" or "refused". The code keeps no medicine table of its own: it reads a word, never
decides whether it is a medicine. What it does keep is a list of words that are plainly not one
(`STOP_WORDS`), so food, fluids and care given never count.

A dose is a number with a dose unit (mg, mcg, g, units, iu, meq, mmol, or a count unit such as
tabs), a rate after it only per a time or per kg. Volumes, drops, oxygen flow and concentrations
("mg/dL") are no dose. A dose's word is the nearest word before the number in its clause, read
back past route words, salt and release-form words, joining words, frequency words and other
doses' numbers and units: "Morphine sulfate 2 mg IV" gives "morphine". With no word before it, the
nearest word after the dose and its unit is taken: "2 tabs of paracetamol". When a dose has no
medicine word on either side, "sodium" is its word ("Sodium chloride 20 mEq"), so it is never
taken for another chloride. A verb's object is the first word after it, read past determiners,
patient words, a number with its unit, "of" and route
words ("Given 200 mL of water" has the object "water", which is no medicine). When no object
follows (the clause ends, or a function word comes next), the word before the verb is the object,
read back in the same way but no further than an "of" (what stands before "of" is not the
medicine): "Metoclopramide given.", "Metoprolol held for HR 52", but not "Tolerance of medication
given". After the verb, frequency words and forms ("stat", "PRN", "q6h"), time words (with "am"
and "pm"), "this", "that" and "npo" are read past too ("Insulin held this morning."); "am" and
"pm" are read past before a dose or a verb as well. "w" is a function word ("given w/ water")
and "pr" a route ("Ibuprofen given PR."). A possessive stays with its word, in any case, and is
dropped to compare it ("Given pt's ibuprofen.", "GIVEN PT'S IBUPROFEN."). A dotted abbreviation
of single letters ("M.S.", "P.C.M.") that ends exactly where the dose's clause starts is its
word, unless it is plainly no medicine: a time ("a.m."), a frequency ("h.s.", "s.o.s.",
"a.s.a.p.", in any spelling) or, dotted only, "a.c.", "p.c.", "e.g.", "i.e." or "d.c." ("AC" is
activated charcoal); then the medicine after the dose is read. When
the word before a dose was read back past another number and a medicine word follows the dose,
that following word is the dose's own ("Paracetamol 500 mg p.o. 400 mg ibuprofen.": the 400 is
ibuprofen's).

Both reads stay inside their clause: it ends where `unit_check.CLAUSE_END` says, but not at a comma
or point inside a number ("Given 5,000 units enoxaparin SC." has the word "enoxaparin"). The
ends are read once per text (`clause_ends`) and passed down.

A verb of giving also says what became of the medicine: given, held, refused or not given
(`verb_statuses`). "Withheld" reads as held and "declined" as refused there. A "not", "no",
"never", "hindi", "di" or "n't" before the verb or before its medicine makes "given" read as not
given, and leaves "held" or "refused" unread; a verb after "to be", "may be" and the like says
nothing yet. A verb the code can't read (most Taglish ones) says nothing either.

A word is named by the quotes when a word of them has the same normal form, is linked to it by an
entry of the packaged glossary (the entry's term or a variant on one side, a word of one of its
meanings on the other), or is a close misspelling of it (trigram similarity of at least 0.6, as
Postgres `pg_trgm` computes it, and at most one edit apart: a letter changed, added or left out,
or two neighbouring letters swapped).

A dose's drug word is also the label the number of the dose is read under, and where it is
written ("MTX 2 tabs -> 1 tabs folic acid": the word right after the dose, "folic", is read too),
so the checks of a line can match a number with its own medicine (`dose_readings`). An "and" that
stands right before a medicine and its dose (`ends_between_medicines`), and a medicine word that
follows a position with only spaces between (`dose_after`), are where clauses and frequencies
split between two medicines.

What trails a dose that was changed or given is no medicine either ("heparin 1000 units ->
1200 units protocol"): protocol, coverage, replacement, relief, noted, titrated, titration, given,
started, ordered, increased, decreased, continued, running, infusing, effect, response, achieved,
maintained, sliding, scale. They are never the drug word and are read past before a dose or a
verb ("Heparin titration 1000 units/hr" gives heparin), and they end the reading of the word
after a dose, which is read no further than a function word ("1200 units per protocol" has
none).

Stop-list words, each plainly no medicine: food and fluids (water, juice, milk, ...), the words
for a fluid or diet order (IVF, PNSS, D5LR, ...), generic words (meds, drug, order, ...), care
given that is no medicine (bath, teaching, nebulization, ...), unit spellings, patient words,
verbs of giving, function words, staff words (MD, RN, ordered), time words (day, wk, hours),
number words (two, half) and the labels of a table of measures the caller passes in. How a dose
is given (bolus, drip, infusing) is read past, as a route is.
"""

import re
import unicodedata
from bisect import bisect_left, bisect_right
from collections import defaultdict
from collections.abc import Collection
from dataclasses import dataclass, replace
from functools import cache

from nursing_core.glossary.seed import load_glossary
from nursing_core.pipeline.unit_check import (
    CLAUSE_END,
    COUNT_UNITS,
    is_unit_spelling,
    numbers_in,
    written_unit,
)

SIMILAR_AT = 0.6


def _words(text: str) -> frozenset[str]:
    return frozenset(text.split())


# How the word lists below relate. Each list is the words of one kind; a word may be in several,
# and the reads (`_READ_PAST` before a dose, `_READ_PAST_AFTER_VERB`, `_READ_PAST_AFTER_DOSE`)
# are built from them:
# - `_JOINING` (what joins a dose to its medicine) and `_FUNCTION` (what ends a read) share "at",
#   "by" and "x" on purpose: before a dose they are read past, after a verb they end the object.
# - `_ROUTE` is where it is given (here "pr" is a route too; `unit_check._DOTTED_ROUTES` are the
#   dotted spellings whose stop is no clause end).
# - `_HOW_GIVEN` (bolus, drip) is read past after a dose; `_DOSE_TRAILING` is what trails a dose
#   that was changed or given ("protocol", "coverage") and is never the word after it.
# - `_PLAIN_COMPANION` is the words of `_GENERIC` and `_CARE` that are read past; "meds",
#   "medication" and "medicine" are left out, so they end the read.
_VERBS = frozenset(("given", "gave", "administered", "held", "refused"))
_ROUTE = _words(
    "po iv im sc sq sl pr ivp ivtt ivpb ngt gt via orem os mouth rectum orally intravenously "
    "rectally sublingually subcutaneously intramuscularly oral topical"
)
_SALT_OR_FORM = _words(
    "acid sulfate sulphate sodium chloride hydrochloride hcl phosphate acetate citrate tartrate "
    "succinate xr sr er cr la"
)
_JOINING = _words("given gave administered at is was x by mouth taken took received")
_FREQUENCY = _words(
    "od qd bid tid qid qod hs asap sos prn stat daily nightly weekly hourly once twice every"
)
# No medicine when written dotted ("a.c.", "p.c.", "e.g.", "i.e.", "d.c."), where a dotted run
# before a dose is read back across its own stop, as "M.S." is. Undotted they may be one: "AC"
# is activated charcoal.
_DOTTED_NOT_A_DRUG = _words("ac pc eg ie dc")
_FREQUENCY_FORM = re.compile(r"(?:q\d+(?:h|hr|hrs)?|x\d+)", re.IGNORECASE)
_DETERMINERS = _words("a an the")
_PATIENT = _words("pt patient him her them his their")
_FUNCTION = _words(
    "as per for to at by with due until because and or x through in on from if when after "
    "before since while but then not no over into within during upon under around throughout "
    "off up again already also too now earlier later well w"
)
_FOOD_AND_FLUID = _words(
    "water juice milk formula broth soup coffee tea ice chips fluids fluid diet food meal meals "
    "breakfast lunch dinner snack snacks sips feeding feeds ivf pnss d5lr d5w ns lr plr nss"
)
_GENERIC = _words(
    "meds med medication medications medicine medicines drug drugs dose doses order orders mar "
    "treatment therapy total additional another extra repeat initial remaining"
)
_CARE = _words(
    "bath sponge tsb teaching teachings instructions reassurance support comfort care massage "
    "nebulization neb nebs"
)
# Words that are no medicine and are read past, not stopped on, so the medicine next to them is
# still read: "Metformin dose held.", "Total of 1 g ceftriaxone given.". "medication", "meds" and
# "medicine" are not among them: they end the read ("Pain medication given.").
_PLAIN_COMPANION = _words(
    "dose doses therapy treatment neb nebs nebulization total "
    "additional another extra repeat initial remaining"
)
# A word before one of these makes "per" a route ("per orem"), else it is a function word.
_PER_ROUTE = _words("orem os mouth rectum ngt gt po iv im sc sq sl")
_NUMBER_WORD = _words(
    "zero one two three four five six seven eight nine ten half quarter twice thrice"
)
_HOW_GIVEN = _words(
    "bolus drip infusion infusing push loading maintenance continuous running started"
)
_STAFF = _words("md doctor dr rn nurse physician provider ordered needed")
# Plainly-not-medicine modifiers: "first dose", "pain medication", "physical therapy".
_MODIFIER = _words(
    "first second third last next final single full usual booster bedtime missed physical "
    "breathing respiratory sleeping pain"
)
# What is written after a dose that was changed or after a dose given: never a medicine ("heparin
# 1000 units/hr -> 1200 units/hr protocol", "insulin 4 units -> 6 units coverage").
_DOSE_TRAILING = _words(
    "protocol coverage replacement relief noted titrated titration given started ordered "
    "increased decreased continued running infusing effect response achieved maintained "
    "sliding scale"
)
_TIME = _words(
    "day days week weeks wk wks month months hour hours hr hrs min mins minute minutes shift "
    "morning night evening today tonight am pm"
)
_DOSE_UNITS = frozenset(("mg", "mcg", "g", "units", "iu", "meq", "mmol")) | COUNT_UNITS
_DOSE_RATES = frozenset(("hour", "minute", "day", "week", "month", "shift", "kg"))

# A word, a dotted run of single letters ("P.C.M."), or a word with its possessive ("pt's",
# "PT'S").
_WORD = re.compile(r"(?:[^\W\d_]\.){2,}(?![^\W_])|[^\W_]+(?:['\u2019][sS](?![^\W_]))?")
_DOTTED_RUN = re.compile(r"(?:[^\W\d_]\.){2,}")


STOP_WORDS = frozenset(
    _VERBS
    | _FOOD_AND_FLUID
    | _GENERIC
    | _CARE
    | _PATIENT
    | _FUNCTION
    | _STAFF
    | _MODIFIER
    | _TIME
    | _NUMBER_WORD
)
# Never the drug word, but not stop words: they are read past before a dose or a verb, so the
# medicine written before them is still read ("Heparin titration 1000 units/hr").
_NOT_A_DRUG = (
    STOP_WORDS | _DOSE_TRAILING | _DETERMINERS | _ROUTE | _SALT_OR_FORM | _FREQUENCY | {"of"}
)
# "am" and "pm" are time words, and read past too, so the medicine before them is still read
# ("Ibuprofen am dose given.", "Given at 8 AM 500 mg ibuprofen.").
_READ_PAST = frozenset(
    _ROUTE
    | _SALT_OR_FORM
    | _JOINING
    | _FREQUENCY
    | _DETERMINERS
    | _PATIENT
    | _HOW_GIVEN
    | _PLAIN_COMPANION
    | _MODIFIER
    | _DOSE_TRAILING
    | {"am", "pm"}
)
_READ_PAST_AFTER_VERB = frozenset(
    _FREQUENCY
    | _TIME
    | {"this", "that", "npo"}
    | _DETERMINERS
    | _PATIENT
    | _ROUTE
    | _NUMBER_WORD
    | _HOW_GIVEN
    | _PLAIN_COMPANION
    | _MODIFIER
    | _DOSE_TRAILING
    | {"of"}
)
_READ_PAST_AFTER_DOSE = frozenset(
    _DETERMINERS | _ROUTE | _HOW_GIVEN | _PLAIN_COMPANION | _MODIFIER | {"of", "x"}
)


def normal_form(word: str) -> str:
    """How a written word is compared: NFKC, case-folded, dots and trailing punctuation removed,
    so "P.C.M." is "pcm", and a possessive is its word ("pt's" is "pt").

    Not `domain.glossary.normal_form`, which only drops a trailing "." or ":" ("M.S." is "m.s"
    there): this one drops every dot, so "M.S." and "MS" are one word, and `_linked` reads the
    glossary's forms through it."""
    folded = unicodedata.normalize("NFKC", word).casefold().replace(".", "")
    folded = folded.removesuffix("'s").removesuffix("\u2019s")
    return folded.rstrip("!?:;,'\"()")


def stop_words_with(labels: Collection[str]) -> frozenset[str]:
    """The stop list plus a table of measures' labels ("hr", "heart rate": every word of one)."""
    return STOP_WORDS | frozenset(
        normal_form(word) for label in labels for word in _WORD.findall(label)
    )


@dataclass(frozen=True, slots=True)
class _Token:
    form: str  # the normal form
    start: int
    end: int
    is_word: bool  # has a letter and does not start with a digit: a number glued to a unit isn't
    dotted: bool = False  # a dotted abbreviation of single letters ("M.S.", "P.C.M.")


def _tokens(text: str) -> list[_Token]:
    return [
        _Token(
            form=normal_form(match.group()),
            start=match.start(),
            end=match.end(),
            is_word=any(c.isalpha() for c in match.group()) and not match.group()[0].isdigit(),
            dotted=_DOTTED_RUN.fullmatch(match.group()) is not None,
        )
        for match in _WORD.finditer(text)
    ]


def _with_per_routes_read_past(tokens: list[_Token]) -> list[_Token]:
    """ "per" right before a route word ("per orem") is part of the route: read past, as a number
    is. Anywhere else it is a function word ("per protocol")."""
    return [
        replace(token, is_word=False)
        if token.form == "per" and i + 1 < len(tokens) and tokens[i + 1].form in _PER_ROUTE
        else token
        for i, token in enumerate(tokens)
    ]


def _is_function(form: str) -> bool:
    """A function word, or an adverb in "-ly" that is no route ("temporarily")."""
    return form in _FUNCTION or (form.endswith("ly") and form not in _ROUTE)


def clause_ends(text: str) -> list[int]:
    """Where each clause of a text ends (the place of its stop), read once per text: a comma or
    point inside a number ("5,000", "2.5") is none."""
    spans = [span for _, span in numbers_in(text)]  # in order, apart from one another
    ends: list[int] = []
    for match in CLAUSE_END.finditer(text):
        # The last number that starts at or before the stop: the stop is inside it or after it.
        last = bisect_right(spans, match.start(), key=lambda span: span.start) - 1
        if last < 0 or match.start() >= spans[last].end:
            ends.append(match.start())
    return ends


def _clause(position: int, length: int, ends: list[int]) -> tuple[int, int]:
    """Where the clause around `position` starts and ends, in a text of `length` characters whose
    clause ends are `ends`."""
    before = bisect_right(ends, position - 1)
    start = 0 if before == 0 else ends[before - 1] + 1
    end = ends[before] if before < len(ends) else length
    return start, end


def _is_frequency(form: str) -> bool:
    return form in _FREQUENCY or _FREQUENCY_FORM.fullmatch(form) is not None


def _is_read_past(token: _Token) -> bool:
    form = token.form
    return (
        not token.is_word
        or form in _READ_PAST
        or form in _NUMBER_WORD
        or _is_frequency(form)
        or is_unit_spelling(form)
    )


def _drug_word_or_none(token: _Token, stop: frozenset[str]) -> _Token | None:
    """The word, unless it can't be a medicine."""
    form = token.form
    if form in stop or form in _NOT_A_DRUG or is_unit_spelling(form) or _is_frequency(form):
        return None
    if token.dotted and form in _DOTTED_NOT_A_DRUG:
        return None
    return token


def _word_before(
    tokens: list[_Token], limit: int, clause_start: int, stop: frozenset[str]
) -> tuple[bool, _Token | None]:
    """The word right before `limit` in its clause, read back past what is not a word of its
    own. Returns whether there was a word, and its token when it is a drug word."""
    for token in reversed(tokens):
        if token.end > limit:
            continue
        if token.start < clause_start:
            # "M.S. 2 mg": the stop that ends a dotted abbreviation ends no medicine's clause.
            if token.end == clause_start and token.dotted and _drug_word_or_none(token, stop):
                return True, token
            return False, None
        if _is_read_past(token):
            continue
        if token.form == "of" or _is_function(token.form):
            # "Tolerance of medication given": what stands before "of" is not the medicine.
            return False, None
        return True, _drug_word_or_none(token, stop)
    return False, None


def _word_after(
    tokens: list[_Token],
    limit: int,
    clause_end: int,
    read_past: frozenset[str],
    stop: frozenset[str],
    *,
    past_frequencies: bool = False,
) -> tuple[bool, _Token | None]:
    """The first word at or after `limit` in its clause, read past `read_past` and numbers, and
    past frequency forms ("q6h") when `past_frequencies`. Returns whether it is a word that can
    be an object (not a function word, not the clause's end), and its token when it is a drug
    word."""
    for token in tokens:
        if token.start < limit or token.start >= clause_end:
            continue
        if not token.is_word or token.form in read_past or is_unit_spelling(token.form):
            continue
        if past_frequencies and _is_frequency(token.form):
            continue
        if _is_function(token.form):
            return False, None
        return True, _drug_word_or_none(token, stop)
    return False, None


def _sodium_of_dose(
    tokens: list[_Token], dose: slice, clause: tuple[int, int], stop: frozenset[str]
) -> tuple[bool, _Token | None]:
    """The word "sodium" of a dose that no medicine word is written beside ("Sodium chloride
    20 mEq", "20 mEq sodium chloride"): there it is the medicine, not a salt to read past.
    Returns whether it is written before the dose, and its token when there is one."""
    if "sodium" in stop:
        return False, None
    clause_start, clause_end = clause
    for token in reversed(tokens):
        if token.end > dose.start:
            continue
        if token.start < clause_start or not _is_read_past(token):
            break
        if token.form == "sodium":
            return True, token
    past_salts = _READ_PAST_AFTER_DOSE | _SALT_OR_FORM
    if _word_after(tokens, dose.stop, clause_end, past_salts, stop)[1] is not None:
        return False, None  # "500 mg sodium valproate": a medicine is beside it
    for token in tokens:
        if token.start < dose.stop:
            continue
        if token.start >= clause_end:
            break
        if token.form == "sodium":
            return False, token
        if token.is_word and token.form not in _READ_PAST_AFTER_DOSE:
            break
    return False, None


@dataclass(frozen=True, slots=True)
class DoseReading:
    """What a dose's drug words are, and where, in a text."""

    start: int  # where the dose's number starts
    word: str | None  # the word the dose belongs to (a normal form)
    word_start: int  # where that word starts (-1 when there is none)
    before: bool  # whether that word is written before the number
    after_word: str | None  # the word written right after the dose and its unit, if one is


def _dose_readings(
    text: str, tokens: list[_Token], stop: frozenset[str], ends: list[int]
) -> list[DoseReading]:
    found: list[DoseReading] = []
    numbers = [span for _, span in numbers_in(text)]
    for span in numbers:
        unit = written_unit(text, span)
        if unit is None or unit.compared not in _DOSE_UNITS:
            continue
        if any(per not in _DOSE_RATES for per in unit.rate):
            continue
        clause_start, clause_end = _clause(span.start, len(text), ends)
        had_word, token = _word_before(tokens, span.start, clause_start, stop)
        _, after = _word_after(tokens, unit.end, clause_end, _READ_PAST_AFTER_DOSE, stop)
        if token is not None and after is not None:
            # "500 mg p.o. 400 mg ibuprofen": a medicine written right after a dose is that
            # dose's own when the word before it was read back past another number.
            first = bisect_left(numbers, token.end, key=lambda number: number.start)
            if first < len(numbers) and numbers[first].start < span.start:
                had_word, token = False, after
        if not had_word:
            token = after
        if token is None and after is None:
            had_word, token = _sodium_of_dose(
                tokens, slice(span.start, unit.end), (clause_start, clause_end), stop
            )
        if token is None and after is None:
            continue
        found.append(
            DoseReading(
                start=span.start,
                word=None if token is None else token.form,
                word_start=-1 if token is None else token.start,
                before=had_word and token is not None,
                after_word=None if after is None else after.form,
            )
        )
    return found


def _dose_words(
    text: str, tokens: list[_Token], stop: frozenset[str], ends: list[int]
) -> list[tuple[int, str]]:
    return [
        (reading.start, reading.word)
        for reading in _dose_readings(text, tokens, stop, ends)
        if reading.word is not None
    ]


def _object_words(
    text: str, tokens: list[_Token], stop: frozenset[str], ends: list[int]
) -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    for verb in tokens:
        if not verb.is_word or verb.form not in _VERBS:
            continue
        clause_start, clause_end = _clause(verb.start, len(text), ends)
        is_object, token = _word_after(
            tokens, verb.end, clause_end, _READ_PAST_AFTER_VERB, stop, past_frequencies=True
        )
        if not is_object:
            _, token = _word_before(tokens, verb.start, clause_start, stop)
        if token is not None:
            found.append((verb.start, token.form))
    return found


def drug_words(text: str, labels: Collection[str] = ()) -> list[str]:
    """The medicine words of a line, as normal forms, in the order of the dose or verb they belong
    to, each once. `labels` are a table of measures' labels, never medicines ("pulse")."""
    stop = stop_words_with(labels)
    tokens = _with_per_routes_read_past(_tokens(text))
    ends = clause_ends(text)
    found = sorted(_dose_words(text, tokens, stop, ends) + _object_words(text, tokens, stop, ends))
    return list(dict.fromkeys(word for _, word in found))


def dose_readings(
    text: str, labels: Collection[str] = (), ends: list[int] | None = None
) -> tuple[DoseReading, ...]:
    """Each dose of a text with the word it belongs to and the word right after it (see
    `DoseReading`), in the order of the doses. `labels` are as for `drug_words`; `ends` are the
    text's `clause_ends` when the caller has them. Nothing is kept between calls: the caller
    reads a text once and passes the readings down."""
    stop = stop_words_with(labels)
    tokens = _with_per_routes_read_past(_tokens(text))
    return tuple(_dose_readings(text, tokens, stop, clause_ends(text) if ends is None else ends))


_AND = re.compile(r"(?<![^\W_])and(?![^\W_])|&", re.IGNORECASE)
# What may stand between a position and the medicine written there: a route, "the", "also", how
# a dose is given.
_BETWEEN = _ROUTE | _DETERMINERS | _HOW_GIVEN | {"also"}


def _starts_the_medicine_after(
    text: str, position: int, reading: DoseReading, ends: list[int]
) -> bool:
    """Whether a dose's medicine, or the dose itself when it is written before its medicine,
    starts at `position` or after it with only spaces, route words, "the", "also" and how a dose
    is given between, and no clause end: the stop of a dotted route is none ("daily p.o. KCl
    20 mEq")."""
    start = reading.word_start if reading.before else reading.start
    if start < position:
        return False
    first = bisect_left(ends, position)
    if first < len(ends) and ends[first] < start:
        return False
    return all(normal_form(word) in _BETWEEN for word in _WORD.findall(text[position:start]))


def ends_between_medicines(
    text: str, readings: Collection[DoseReading], ends: list[int] | None = None
) -> list[tuple[int, int]]:
    """Where each "and" (or "&") that stands right before a medicine and its dose is, as
    (start, end): "paracetamol 15, 1x/d and heparin 2 units", also "and SC heparin 2 units" and
    "and 2 units heparin". It ends the clause before it. `ends` are the text's `clause_ends`
    when the caller has them."""
    stops = clause_ends(text) if ends is None else ends
    return [
        (match.start(), match.end())
        for match in _AND.finditer(text)
        if any(
            _starts_the_medicine_after(text, match.end(), reading, stops) for reading in readings
        )
    ]


def dose_after(
    text: str, position: int, readings: Collection[DoseReading], ends: list[int] | None = None
) -> int | None:
    """Where the number starts of a dose whose medicine is written at `position` or after it
    ("daily KCl 20 mEq" from the end of "daily", also "daily PO KCl 20 mEq" and "daily 20 mEq
    KCl"); None when no dose's medicine starts there. `ends` are the text's `clause_ends` when
    the caller has them."""
    stops = clause_ends(text) if ends is None else ends
    for reading in readings:
        if _starts_the_medicine_after(text, position, reading, stops):
            return reading.start
    return None


# The salts that make two products of one name, each by one spelling.
_SALTS = {
    **{
        salt: salt
        for salt in _words(
            "acetate bicarbonate chloride citrate gluconate hydrochloride phosphate succinate "
            "sulfate tartrate"
        )
    },
    "sulphate": "sulfate",
    "hcl": "hydrochloride",
}
# A short form that writes its salt: the medicine word it stands for, and the salt.
_WRITTEN_SHORT = {"kcl": ("potassium", "chloride"), "nacl": ("sodium", "chloride")}
_ONLY_SPACES = re.compile(r"[ \t-]+")


def salts_written(
    text: str, within: Collection[tuple[int, int]] | None = None
) -> list[tuple[str, str]]:
    """Each (medicine word, salt) a text writes side by side ("potassium chloride", "KCl"). With
    `within`, only those whose medicine word starts inside one of those stretches."""
    out: list[tuple[str, str]] = []
    tokens = _tokens(text)
    for index, token in enumerate(tokens):
        if within is not None and not any(start <= token.start < end for start, end in within):
            continue
        short = _WRITTEN_SHORT.get(token.form)
        if short is not None:
            out.append(short)
            continue
        if not token.is_word or token.form in STOP_WORDS or token.form in _SALTS:
            continue
        following = tokens[index + 1] if index + 1 < len(tokens) else None
        if following is None or following.form not in _SALTS:
            continue
        if _ONLY_SPACES.fullmatch(text, token.end, following.start):
            out.append((token.form, _SALTS[following.form]))
    return out


GIVEN, HELD, REFUSED, NOT_GIVEN = "given", "held", "refused", "not given"
_STATUS_OF = {
    "given": GIVEN,
    "gave": GIVEN,
    "administered": GIVEN,
    "held": HELD,
    "withheld": HELD,
    "refused": REFUSED,
    "declined": REFUSED,
}
_NEGATORS = _words("not no never hindi di")
# What may stand between a "not" and its verb, or before a verb and its medicine, and is never the
# medicine itself ("was not yet given", "di pa po given").
_BEFORE_A_VERB = _words("yet been being be was is are were pa po na so far also still")
_PARTICLES = _words("ang ng si na po pa")
# "to be given", "may be held": what is still to come has no status.
_STILL_TO_COME = _words("to will may might can could should must shall would")


@dataclass(frozen=True, slots=True)
class VerbStatus:
    """What one verb of giving says, and of which medicine (None when it names none)."""

    start: int
    medicine: str | None
    status: str


def _status_of_verb(
    text: str,
    clause_tokens: list[_Token],
    verb: _Token,
    stop: frozenset[str],
    clause: tuple[int, int],
) -> VerbStatus | None:
    """What `verb` says in its clause; None when it says nothing about a medicine's status."""
    clause_start, clause_end = clause
    before = [token for token in clause_tokens if token.end <= verb.start]
    negated, limit = False, verb.start
    while before:
        token = before[-1]
        short_not = token.form == "t" and text[: token.start].endswith(("'", "\u2019"))
        if not (short_not or token.form in _NEGATORS or token.form in _BEFORE_A_VERB):
            break
        if token.form == "be" and any(t.form in _STILL_TO_COME for t in before[-3:-1]):
            return None
        negated = negated or short_not or token.form in _NEGATORS
        limit = token.start
        before.pop()
        if short_not and before:
            limit = before.pop().start  # the "wasn" of "wasn't"
    # "Held, given low BP": the object of a verb is read no further than the next one.
    next_verb = min(
        (t.start for t in clause_tokens if t.start > verb.start and t.form in _STATUS_OF),
        default=clause_end,
    )
    found, medicine = _word_after(
        clause_tokens,
        verb.end,
        next_verb,
        _READ_PAST_AFTER_VERB | _PARTICLES,
        stop,
        past_frequencies=True,
    )
    if not found:
        found, medicine = _word_before(clause_tokens, limit, clause_start, stop)
        if medicine is not None:
            # "No paracetamol given": the "no" stands before the medicine.
            earlier = [t for t in clause_tokens if t.end <= medicine.start]
            while earlier and (_is_read_past(earlier[-1]) or earlier[-1].form in _BEFORE_A_VERB):
                earlier.pop()
            if earlier and earlier[-1].form in _NEGATORS:
                # "Bed no 4": a "no" right before a number is a number sign.
                numbered = text[earlier[-1].end : medicine.start].lstrip()[:1].isdigit()
                negated = negated or not numbered
    if found and medicine is None:
        return None  # "Refused breakfast": the verb's object is no medicine
    status = _STATUS_OF[verb.form]
    if negated:
        if status != GIVEN:
            return None  # "not held" says neither that it was given nor that it wasn't
        status = NOT_GIVEN
    return VerbStatus(verb.start, None if medicine is None else medicine.form, status)


def verb_statuses(
    text: str, labels: Collection[str] = (), within: Collection[tuple[int, int]] | None = None
) -> list[VerbStatus]:
    """What each verb of giving in a text says (see `VerbStatus`). With `within`, only the verbs
    that start inside one of those stretches are read; each is still read in its whole clause."""
    stop = stop_words_with(labels)
    tokens = _with_per_routes_read_past(_tokens(text))
    ends = clause_ends(text)
    out: list[VerbStatus] = []
    for verb in tokens:
        if verb.form not in _STATUS_OF:
            continue
        if within is not None and not any(start <= verb.start < end for start, end in within):
            continue
        clause = _clause(verb.start, len(text), ends)
        first = bisect_left(tokens, clause[0], key=lambda token: token.start)
        last = bisect_left(tokens, clause[1], key=lambda token: token.start)
        read = _status_of_verb(text, tokens[first:last], verb, stop, clause)
        if read is not None:
            out.append(read)
    return out


def _trigrams(word: str) -> frozenset[str]:
    padded = f"  {word.casefold()} "
    return frozenset(padded[i : i + 3] for i in range(len(padded) - 2))


def similarity(a: str, b: str) -> float:
    """Trigram similarity of two words as Postgres `pg_trgm` computes it: each lower-cased word
    padded with two spaces before and one after, shared trigrams over all trigrams."""
    first, second = _trigrams(a), _trigrams(b)
    return len(first & second) / len(first | second)


def within_one_edit(a: str, b: str) -> bool:
    """Whether two words differ by at most one edit: a letter changed, added or left out, or two
    neighbouring letters swapped (optimal string alignment distance of 1 or less). A close
    misspelling needs this as well as the trigram bar, so look-alike medicines ("prednisone",
    "prednisolone") stay two medicines."""
    if a == b:
        return True
    if abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        wrong = [i for i in range(len(a)) if a[i] != b[i]]
        if len(wrong) == 1:
            return True
        return (
            len(wrong) == 2
            and wrong[1] == wrong[0] + 1
            and a[wrong[0]] == b[wrong[1]]
            and a[wrong[1]] == b[wrong[0]]
        )
    short, long = (a, b) if len(a) < len(b) else (b, a)
    i = next((i for i in range(len(short)) if short[i] != long[i]), len(short))
    return short[i:] == long[i + 1 :]


@cache
def _linked() -> dict[str, frozenset[str]]:
    """Each form of a glossary entry and the words of its meanings, linked both ways."""
    links: defaultdict[str, set[str]] = defaultdict(set)
    for entry in load_glossary().terms:
        forms = {normal_form(form) for form in entry.forms}
        meant = {
            normal_form(word)
            for meaning in entry.meanings
            for word in _WORD.findall(meaning.text.split("(")[0])
            if len(word) >= 3 and not word.isdigit()
        }
        for form in forms:
            links[form] |= meant
        for word in meant:
            links[word] |= forms
    return {word: frozenset(linked) for word, linked in links.items()}


def names(word: str, quote_texts: list[str]) -> bool:
    """Whether a word of the quotes is the same word (by normal form), is linked to it by the
    glossary, or is a close misspelling of it."""
    linked = _linked().get(word, frozenset())
    for quoted in quote_texts:
        for token in _tokens(quoted):
            if not token.is_word:
                continue
            if token.form == word or token.form in linked:
                return True
            if similarity(word, token.form) >= SIMILAR_AT and within_one_edit(word, token.form):
                return True
    return False


def unnamed_drug_word(
    text: str, quote_texts: list[str], labels: Collection[str] = ()
) -> str | None:
    """The first medicine word of the line that no quote names, or None."""
    for word in drug_words(text, labels):
        if not names(word, quote_texts):
            return word
    return None
