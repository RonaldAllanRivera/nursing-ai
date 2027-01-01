"""Replace known identifiers with tokens before a note goes to the AI, and put them back after.

This is data minimisation: the names and identifiers the record holds, plus common identifier
patterns, never reach the model. The same rules run for every facility.

Identity strings are matched on a folded copy of the note (accents dropped, case ignored, one
code point at a time) and every match is mapped back to the exact characters the nurse typed.
Patterns run on the typed text. All hits then merge where they overlap, so a token always
covers whole characters and the mapping always holds the exact typed spelling.
"""

import re
import unicodedata
from dataclasses import dataclass
from datetime import date

from nursing_core.domain.errors import NoteUnsendable
from nursing_core.domain.notes import Span
from nursing_core.domain.patient import PatientIdentity
from nursing_core.pipeline.unit_check import written_unit

_MONTHS = [
    ("January", "Jan"),
    ("February", "Feb"),
    ("March", "Mar"),
    ("April", "Apr"),
    ("May", "May"),
    ("June", "Jun"),
    ("July", "Jul"),
    ("August", "Aug"),
    ("September", "Sep"),
    ("October", "Oct"),
    ("November", "Nov"),
    ("December", "Dec"),
]
_STATES = re.findall(
    r"[A-Z]{2}",
    "AL AK AZ AR CA CO CT DE DC FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ"
    " NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY",
)
# Codes that are also everyday clinical abbreviations: a number after them is not a ZIP.
_CLINICAL_CODES = set(re.findall(r"[A-Z]{2}", "CO CT ID IN LA MD ME MS NC OK OR PA SC"))
_ZIP_STATE_CODES = [s for s in _STATES if s not in _CLINICAL_CODES]
# Highest precedence first: ties between hits of equal width go to the earlier kind.
_KINDS = [
    "PATIENT",
    "NICKNAME",
    "RELATIVE",
    "RECORD_NO",
    "ADDRESS",
    "POSTAL_CODE",
    "BIRTH_DATE",
    "EMAIL",
    "URL",
    "IP",
    "SSN",
    "PHONE",
    "DATE",
    "ZIP",
]
_TOKEN_SHAPE = re.compile(r"\[(?:" + "|".join(_KINDS) + r")_\d+\]")
_ANY_TOKEN_SHAPE = re.compile(r"\[[A-Z_]+_\d+\]")
# "Not touching a letter" (digits and underscores do not protect a name).
_NOT_AFTER_LETTER = r"(?<![^\W\d_])"
_NOT_BEFORE_LETTER = r"(?![^\W\d_])"


@dataclass(frozen=True, slots=True)
class Redacted:
    text: str  # the note with tokens in place of identifiers
    mapping: dict[str, str]  # token -> the exact original spelling it replaced


@dataclass(frozen=True, slots=True)
class _Hit:
    start: int
    end: int
    kind: str


@dataclass(frozen=True, slots=True)
class _Folded:
    text: str  # case-folded, accents dropped
    origin: list[int]  # origin[i] = index in `raw` of the code point that produced text[i]
    raw: str


_APOSTROPHES = str.maketrans({0x2018: "'", 0x2019: "'"})


def _is_invisible(char: str) -> bool:
    """A combining mark or an invisible format character (soft hyphen, zero-width space)."""
    category = unicodedata.category(char)
    return category.startswith("M") or category == "Cf"


def _fold(raw: str, *, format_as_space: bool = False) -> _Folded:
    """Fold one code point at a time. Format characters vanish, or (format_as_space) separate."""
    chars: list[str] = []
    origin: list[int] = []
    for index, code_point in enumerate(raw):
        for part in unicodedata.normalize("NFKD", code_point):
            for char in unicodedata.normalize("NFKD", part.casefold()):
                if format_as_space and unicodedata.category(char) == "Cf":
                    char = " "
                elif _is_invisible(char):
                    continue
                chars.append(char.translate(_APOSTROPHES))
                origin.append(index)
    return _Folded("".join(chars), origin, raw)


def _raw_span(folded: _Folded, start: int, end: int) -> tuple[int, int]:
    """The typed characters behind folded[start:end], with any accent marks that follow."""
    raw_end = folded.origin[end - 1] + 1
    while raw_end < len(folded.raw) and _is_invisible(folded.raw[raw_end]):
        raw_end += 1
    return folded.origin[start], raw_end


def _words(term: str) -> list[str]:
    """Words of a name, whole and split on hyphens and apostrophes; at least 2 letters each."""
    parts = [*term.split(), *re.split(r"[\s'\u2010\u2011\u2019-]+", term)]
    return [w for w in parts if sum(c.isalpha() for c in w) >= 2]


def _birth_date_forms(d: date) -> list[str]:
    forms = [d.isoformat()]
    for sep in "/-":
        for a, b in ((d.month, d.day), (d.day, d.month)):
            forms.append(f"{a:02d}{sep}{b:02d}{sep}{d.year}")
            forms.append(f"{a}{sep}{b}{sep}{d.year}")
    full, abbr = _MONTHS[d.month - 1]
    for name in (full, abbr):
        forms.append(f"{name} {d.day}, {d.year}")
        forms.append(f"{d.day} {name} {d.year}")
    return forms


def _identity_strings(identity: PatientIdentity) -> list[tuple[str, str]]:
    """(kind, typed string) pairs from the record."""
    given, middle, family = identity.given_name, identity.middle_name, identity.family_name
    names = [f"{given} {family}"]
    if middle:
        names.append(f"{given} {middle} {family}")
    if identity.suffix:
        names += [f"{n} {identity.suffix}" for n in names]
    for part in (given, middle or "", family):
        names += _words(part)
    if len(given.split()) > 1:
        names.append(given)
    pairs = [("PATIENT", n) for n in names]
    for nick in identity.nicknames:
        pairs += [("NICKNAME", t) for t in (nick, *_words(nick))]
    for rel in identity.relatives:
        pairs += [("RELATIVE", t) for t in (rel.name, *_words(rel.name))]
    pairs.append(("RECORD_NO", identity.record_number))
    pairs += [("ADDRESS", identity.address)] if identity.address else []
    pairs += [("BIRTH_DATE", f) for f in _birth_date_forms(identity.birth_date)]
    return [(kind, term) for kind, term in pairs if term.strip()]


def _digit_postal_code(identity: PatientIdentity) -> str | None:
    """The folded postal code when it is made only of digits (it then needs address context)."""
    folded = _fold((identity.postal_code or "").strip()).text
    return folded if re.fullmatch(r"[0-9]+", folded) else None


def _identity_terms(identity: PatientIdentity) -> list[tuple[str, str]]:
    """Folded (term, kind) pairs, longest first; the best kind wins for a repeated term."""
    pairs = _identity_strings(identity)
    if identity.postal_code and _digit_postal_code(identity) is None:
        pairs.append(("POSTAL_CODE", identity.postal_code))
    best: dict[str, str] = {}
    for kind, term in sorted(pairs, key=lambda p: _KINDS.index(p[0])):
        key = " ".join(_fold(term).text.split())
        if any(c.isalnum() for c in key):
            best.setdefault(key, kind)
    return sorted(best.items(), key=lambda item: len(item[0]), reverse=True)


def _identity_regex(terms: list[tuple[str, str]]) -> re.Pattern[str]:
    """One regex, one capture group per term, so the group number says which term matched."""
    return re.compile("|".join(f"({_term_regex(term)})" for term, _ in terms))


def _term_regex(term: str) -> str:
    """A term's words joined by any whitespace; a letter edge never touches a letter and a
    digit edge never touches a digit."""
    body = r"\s+".join(re.escape(w) for w in term.split())
    return _edge(term[0], before=True) + body + _edge(term[-1], before=False)


def _edge(char: str, *, before: bool) -> str:
    if char.isalpha():
        return _NOT_AFTER_LETTER if before else _NOT_BEFORE_LETTER
    if char.isdigit():
        return r"(?<!\d)" if before else r"(?!\d)"
    return ""


_ADDRESS_WORD = re.compile(r"[^\W\d_]{3,}")
_ZIP_WORDS = ["zipcode", "zip", "postcode", "postal"]
_GAP = r"(?:[ \t,:]|code)*\Z"
_STATE_BEFORE = re.compile(_NOT_AFTER_LETTER + r"([^\W\d_]{2})" + _GAP)


def _has_address_context(folded: _Folded, start: int, words: re.Pattern[str]) -> bool:
    """True when an address word, state code or "zip"/"postal" comes right before, same line."""
    line_start = max(folded.text.rfind("\n", 0, start), folded.text.rfind("\r", 0, start)) + 1
    before = folded.text[line_start:start]
    if words.search(before):
        return True
    state = _STATE_BEFORE.search(before)
    if state is None:
        return False
    first = line_start + state.start(1)
    typed = folded.raw[folded.origin[first] : folded.origin[first + 1] + 1]
    return typed in _ZIP_STATE_CODES


def _postal_hits(folded: _Folded, identity: PatientIdentity) -> list[_Hit]:
    """A record postal code made only of digits counts only after address context."""
    digits = _digit_postal_code(identity)
    if digits is None:
        return []
    address_words = set(_ADDRESS_WORD.findall(_fold(identity.address or "").text))
    words = "|".join(sorted([*_ZIP_WORDS, *address_words], key=len, reverse=True))
    context = re.compile(_NOT_AFTER_LETTER + "(?:" + words + ")" + _GAP)
    hits: list[_Hit] = []
    for m in re.finditer(rf"(?<!\d){re.escape(digits)}(?!\d)", folded.text):
        if _has_address_context(folded, m.start(), context):
            hits.append(_Hit(*_raw_span(folded, m.start(), m.end()), "POSTAL_CODE"))
    return hits


def _identity_hits(text: str, identity: PatientIdentity) -> list[_Hit]:
    """Where the record's identifiers are; text shaped like a token is never matched."""
    masked = _TOKEN_SHAPE.sub(lambda m: "\x00" * len(m.group()), text)
    terms = _identity_terms(identity)  # never empty: the birth date always yields terms
    regex = _identity_regex(terms)
    plain = _fold(masked)
    hits = _postal_hits(plain, identity)
    # Names joined by an invisible character ("Teodora<ZWSP>Ramil") only match when it counts as
    # a space; a name split by one ("Teo<SHY>dora") only matches when it counts as nothing.
    # Try both.
    for folded in (plain, _fold(masked, format_as_space=True)):
        for m in regex.finditer(folded.text):
            kind = terms[(m.lastindex or 1) - 1][1]
            hits.append(_Hit(*_raw_span(folded, m.start(), m.end()), kind))
    return hits


_DASHES = r"[-\u2010-\u2015]"


# What another typist may put between the parts of a record number: up to three spaces, line breaks
# or marks ("MRN: 00123", "SYN / PH / 0012"), or nothing.
_BETWEEN_PARTS = r"[\W_]{0,3}"
# Letters a nurse dashes before an amount or a time: "IVF-NS-1000", "pre-op-1400", "CXR-PA-1430".
_CLINICAL_LETTERS = re.compile(
    r"ivf|nss?|p?lr|pnss|iv|im|sc|sq|po|pr|pre|post|intra|peri|op|cxr|pa|ap|e[ck]g|st|ct|mri|us"
    r"|wbc|rbc|plt|hgb|cbg|bp|hr|rr|uo|npo|or|er|icu"
)
# The units a number of four digits or more is written with.
_AMOUNT_UNITS = frozenset(("ml", "mg", "mcg", "units", "iu", "meq"))


def _record_number_shape(
    record_number: str,
) -> tuple[re.Pattern[str], re.Pattern[str]] | None:
    """Any number written like this patient's own ("SYN-PH-0012" has the shape of every
    "ABC-DE-1234"), so another patient's record number typed into a note is replaced too. The
    facility's own format is the model: none is written here.

    Two patterns. With the same letters as this patient's, anything or nothing may stand between
    the parts ("SYN PH 0007", "SYNPH0007", "SYN/PH/ 0007"), and a space inside the digits. With any
    letters it is a dash or an underscore only, or "had IV 1000" would be a record number, and what
    this second pattern finds may still be an amount or a time (`_is_an_amount`).

    None when the shape doesn't tell a record number from a reading or a dose: it needs a letter,
    four digits and eight letters and digits in all. A number of digits alone replaces only
    itself.
    """
    folded = _fold(record_number.strip()).text
    letters = sum(c.isalpha() for c in folded)
    digits = sum(c.isdigit() for c in folded)
    if letters < 1 or digits < 4 or letters + digits < 8:
        return None
    dashed: list[str] = []
    loose: list[str] = []
    for index, char in enumerate(folded):
        before = folded[index - 1] if index else ""
        if char.isalnum():
            dashed.append(r"\d" if char.isdigit() else r"[^\W\d_]")
            if before.isdigit() and char.isdigit() and letters > 1:
                loose.append(" ?")
            elif before.isalnum() and before.isdigit() != char.isdigit():
                loose.append(_BETWEEN_PARTS)
            loose.append(r"\d" if char.isdigit() else char)
        else:
            dash = re.fullmatch(_DASHES, char) is not None
            dashed.append(rf"(?:{_DASHES}|_)" if dash else re.escape(char))
            if before.isalnum():
                loose.append(_BETWEEN_PARTS)
    whole = (r"(?<![^\W_])", r"(?![^\W_])")
    return re.compile("".join(loose).join(whole)), re.compile("".join(dashed).join(whole))


def _record_number_hits(text: str, identity: PatientIdentity) -> list[_Hit]:
    shapes = _record_number_shape(identity.record_number)
    if shapes is None:
        return []
    same_letters, any_letters = shapes
    folded = _fold(text)
    first_letters = re.search(r"[^\W\d_]+", _fold(identity.record_number).text)
    found = [m.span() for m in same_letters.finditer(folded.text)]
    found += [
        m.span()
        for m in any_letters.finditer(folded.text)
        if not _is_an_amount(m, "" if first_letters is None else first_letters.group())
    ]
    return [_Hit(*_raw_span(folded, start, end), "RECORD_NO") for start, end in found]


def _is_an_amount(found: re.Match[str], ours: str) -> bool:
    """Whether what looks like a record number with other letters is a volume, a dose or a time:
    its letters are all clinical ones, or a unit follows it. A number that starts as this patient's
    does (`ours`), or with a zero, is never one before a unit."""
    letters = re.findall(r"[^\W\d_]+", found.group())
    if all(_CLINICAL_LETTERS.fullmatch(word) for word in letters):
        return True
    digits = re.search(r"\d+$", found.group())
    if letters[:1] == [ours] or digits is None or digits.group().startswith("0"):
        return False
    unit = written_unit(found.string, Span(start=found.end() - 1, end=found.end()))
    return unit is not None and unit.compared in _AMOUNT_UNITS


def mentions_identity(text: str, identity: PatientIdentity) -> bool:
    """True when the text holds any identity string the record knows."""
    return bool(_identity_hits(text, identity))


def _month_names(names: list[str]) -> str:
    return "|".join(n for name in names for n in (name, name.upper()))


_FULL_MONTHS = _month_names([full for full, _ in _MONTHS if full != "May"])
_TITLE_ABBREVIATIONS = "|".join(abbr for full, abbr in _MONTHS if full != "May") + "|Sept"
_UPPER_ABBREVIATIONS = _TITLE_ABBREVIATIONS.upper()
# Month names count only in Title or UPPER case. Upper-case abbreviations and "May" are also
# everyday words ("DEC 30" for decreased, "may need"), so they count only when a year follows.
_ANY_YEAR_MONTH = f"{_FULL_MONTHS}|{_TITLE_ABBREVIATIONS}"
_WITH_YEAR_MONTH = f"{_UPPER_ABBREVIATIONS}|May|MAY"
_DAY = r"(?<![\w/])(?<!\d\.)(?:3[01]|[12]\d|0?[1-9])(?:st|nd|rd|th)?(?![\w/])(?!\.\d)"
# A year counts after a comma, or when only punctuation, a line break or the end follows it.
_YEAR_NUMBER = r"(?:19|20)\d{2}(?!\d)"
_ANY_YEAR = rf"(?:,\s+|\s+){_YEAR_NUMBER}"  # the forms that need a year keep it, whatever follows
_YEAR = rf"(?:,\s+{_YEAR_NUMBER}|\s+{_YEAR_NUMBER}(?=[^\w\s]|[ \t]*(?:[\r\n]|\Z)))"
_OCTET = r"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)"
_PHONE = "|".join(
    [
        r"\+\d{1,3}[ .-]?\(?\d{2,4}\)?[ .-]?\d{3,4}[ .-]?\d{3,4}",
        r"\(\d{2,4}\)\s?\d{3,4}[ .-]\d{4}",
        r"\d{3}[.-]\d{3}[.-]\d{4}",
        r"09\d{2}[ .-]\d{3}[ .-]\d{4}",
        r"09\d{9}",
        r"0\d-\d{4}-\d{4}",
    ]
)
_PHONE_CUE_WORD = r"(?<![A-Za-z])(?:tel|phone|ph|mobile|cell|contact|call|number)(?![A-Za-z])"
_PHONE_CUE = re.compile(_PHONE_CUE_WORD, re.IGNORECASE)
# A cue right before the number, with its "no.", "number" or "#": "Tel. no.", "phone: no.".
_PHONE_CUE_BEFORE = rf"{_PHONE_CUE_WORD}[.:]?(?:\s*(?:no\b\.?|number|#))?[.:]?\s*"
# Digits in groups of 3-3-4 separated by spaces are also doses and volumes: a phone cue must come
# earlier on the same line (see _spaced_phone_hits).
_SPACED_PHONE = re.compile(r"(?<!\d)\d{3} \d{3} \d{4}(?!\d)")
_DATE = "|".join(
    [
        r"(?<!\d)\d{4}-\d{2}-\d{2}(?!\d)",
        r"(?<![\d/-])\d{1,2}([/-])\d{1,2}\1(?:\d{4}|\d{2})(?![\d/-])",
        rf"{_DAY}\s+(?:of\s+)?(?:{_ANY_YEAR_MONTH})(?!\w)(?:{_YEAR})?",
        rf"{_DAY}\s+(?:of\s+)?(?:{_WITH_YEAR_MONTH})(?!\w){_ANY_YEAR}",
        rf"(?<!\w)(?:{_ANY_YEAR_MONTH})\s+{_DAY}(?:{_YEAR})?",
        rf"(?<!\w)(?:{_WITH_YEAR_MONTH})\s+{_DAY}{_ANY_YEAR}",
        # "11.12.2026" (a full year, so "1.5.10" stays a number) and "2026/11/12"
        r"(?<![\d.])\d{1,2}\.\d{1,2}\.(?:19|20)\d{2}(?!\d)(?!\.\d)",
        r"(?<![\d/])(?:19|20)\d{2}/(?:1[0-2]|0?[1-9])/(?:3[01]|[12]\d|0?[1-9])(?![\d/])",
    ]
)
_ZIP_STATES = "|".join(_ZIP_STATE_CODES)
# (kind, pattern, group holding the match).
_PATTERNS: list[tuple[str, re.Pattern[str], int]] = [
    (
        "EMAIL",
        re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}"),
        0,
    ),
    ("URL", re.compile(r"(?<!\w)(?:https?://|www\.)\S*[^\s.,;:)]", re.IGNORECASE), 0),
    ("IP", re.compile(rf"(?<![\d.])(?:{_OCTET}\.){{3}}{_OCTET}(?!\d)(?!\.\d)"), 0),
    ("SSN", re.compile(r"(?<![\d-])\d{3}-\d{2}-\d{4}(?!\d)(?!-\d)"), 0),
    # Nine digits with no dashes are an SSN only right after "SSN".
    ("SSN", re.compile(r"(?<![A-Za-z])SSN\s*(?:#|no\.?)?[.:]?\s*(\d{9})(?!\d)", re.I), 1),
    ("PHONE", re.compile(rf"(?<![\w+])(?:{_PHONE})(?!\d)"), 0),
    # A 4-4 landline ("8555 0134") looks like two clock times, so its cue must come right before.
    ("PHONE", re.compile(rf"{_PHONE_CUE_BEFORE}(\d{{4}} \d{{4}})(?!\d)", re.I), 1),
    ("DATE", re.compile(_DATE), 0),
    ("ZIP", re.compile(rf"(?<![A-Za-z])(?:{_ZIP_STATES}),?\s+(\d{{5}}(?:-\d{{4}})?)(?!\d)"), 1),
]
_AGE_UNIT = r"(?:y/o|y\.o\.?|yo|years?|yrs?)(?!\w)"
# "PIV age: 96 hrs" is how long a line has been in, not a person's age. A one-letter "h" or "d"
# followed by "/" or by "." and a letter is shorthand instead ("91 h/o", "91 d/c", "91 h.o.").
_NOT_A_DURATION = (
    r"(?!\s*(?:(?:hrs?|hours?|days?|mins?|minutes?|weeks?|wks?|months?|mos?)(?!\w)"
    r"|[hd](?![\w/])(?!\.\w)))"
)
_AGE = re.compile(
    rf"(?<![\d.])(\d{{2,3}})(?=\s*-?\s*{_AGE_UNIT})|(?<!\w)aged?\s*:?\s*(\d{{2,3}})(?!\d){_NOT_A_DURATION}",
    re.IGNORECASE,
)


def _pattern_hits(text: str) -> list[_Hit]:
    hits = [
        _Hit(m.start(group), m.end(group), kind)
        for kind, pattern, group in _PATTERNS
        for m in pattern.finditer(text)
    ]
    return [*hits, *_spaced_phone_hits(text)]


def _spaced_phone_hits(text: str) -> list[_Hit]:
    """Spaced 3-3-4 digit groups with a phone cue anywhere earlier on the same line."""
    hits: list[_Hit] = []
    for m in _SPACED_PHONE.finditer(text):
        line_start = max(text.rfind("\n", 0, m.start()), text.rfind("\r", 0, m.start())) + 1
        if _PHONE_CUE.search(text, line_start, m.start()):
            hits.append(_Hit(m.start(), m.end(), "PHONE"))
    return hits


def _cover(group: list[_Hit]) -> _Hit:
    widest = min(group, key=lambda h: (h.start - h.end, _KINDS.index(h.kind)))
    return _Hit(min(h.start for h in group), max(h.end for h in group), widest.kind)


def _merge(hits: list[_Hit]) -> list[_Hit]:
    """Overlapping hits become one span with the widest member's kind (ties: earlier kind)."""
    merged: list[_Hit] = []
    group: list[_Hit] = []
    group_end = 0
    for hit in sorted(hits, key=lambda h: (h.start, h.end)):
        if group and hit.start >= group_end:
            merged.append(_cover(group))
            group = []
        group.append(hit)
        group_end = max(group_end, hit.end)
    return [*merged, _cover(group)] if group else merged


def _age_spans(text: str, taken: list[_Hit]) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    for m in _AGE.finditer(text):
        group = 1 if m.group(1) else 2
        start, end = m.start(group), m.end(group)
        if int(m.group(group)) >= 90 and not any(start < t.end and t.start < end for t in taken):
            spans.append((start, end))
    return spans


class _TokenBook:
    """Hands out one token per distinct spelling and remembers what each one replaced."""

    def __init__(self) -> None:
        self.mapping: dict[str, str] = {}
        self._typed: set[str] = set()
        self._by_spelling: dict[tuple[str, str], str] = {}
        self._counters: dict[str, int] = {}

    def open(self, original: str) -> None:
        """Notes the tokens a text already holds, typed by hand, before any is handed out for it.
        Raises NoteUnsendable if one of them already stands for an identifier."""
        typed = set(_ANY_TOKEN_SHAPE.findall(original))
        if not typed.isdisjoint(self.mapping):
            raise NoteUnsendable("a text can't contain a token that stands for an identifier")
        self._typed |= typed

    def token(self, kind: str, spelling: str, taken_in: str) -> str:
        known = self._by_spelling.get((kind, spelling))
        if known is not None:
            return known
        n = self._counters.get(kind, 0) + 1
        while f"[{kind}_{n}]" in taken_in or f"[{kind}_{n}]" in self._typed:
            # never reuse a token the nurse typed herself, in this text or an earlier one
            n += 1
        self._counters[kind] = n
        token = f"[{kind}_{n}]"
        self._by_spelling[(kind, spelling)] = token
        self.mapping[token] = spelling
        return token


def _substitute(text: str, hits: list[_Hit], ages: list[tuple[int, int]], book: _TokenBook) -> str:
    # Ages are replaced one way: the literal "90+", no token and no mapping entry.
    replacements = [(start, end, "90+") for start, end in ages]
    replacements += [
        (h.start, h.end, book.token(h.kind, text[h.start : h.end], text)) for h in hits
    ]
    out: list[str] = []
    pos = 0
    for start, end, replacement in sorted(replacements):
        out += [text[pos:start], replacement]
        pos = end
    out.append(text[pos:])
    return "".join(out)


def _find_hits(text: str, identity: PatientIdentity, *, skip_tokens: bool) -> list[_Hit]:
    """Identifiers and patterns, merged; on a repeat pass, never anything overlapping a token."""
    hits = [
        *_identity_hits(text, identity),
        *_record_number_hits(text, identity),
        *_pattern_hits(text),
    ]
    if skip_tokens:
        tokens = [m.span() for m in _TOKEN_SHAPE.finditer(text)]
        hits = [h for h in hits if not any(h.start < e and s < h.end for s, e in tokens)]
    return _merge(hits)


class RedactionSession:
    """One patient's identifiers out of, and back into, every text of one run.

    The run's texts (several notes, the chart's answers) share one book of tokens, so a spelling
    has the same token in all of them, and a line written from several restores the right names.
    """

    def __init__(self, identity: PatientIdentity) -> None:
        self._identity = identity
        self._book = _TokenBook()

    @property
    def mapping(self) -> dict[str, str]:
        """Each token handed out so far and the exact original spelling it replaced."""
        return dict(self._book.mapping)

    def redact(self, text: str) -> str:
        """Replace identifiers with `[KIND_n]` tokens; each distinct spelling gets its own token.

        The text is then searched again until nothing is found, because replacing one identifier
        can leave another that was glued to it standing on its own. That always ends: a repeat
        pass only replaces text outside every token with a token, and tokens can't overlap, so
        each pass leaves less text outside a token than the one before.

        Raises NoteUnsendable for a text that already holds one of the run's tokens: typed by
        hand, it would come back as somebody's name.
        """
        self._book.open(text)
        hits = _find_hits(text, self._identity, skip_tokens=False)
        current = _substitute(text, hits, _age_spans(text, hits), self._book)
        while again := _find_hits(current, self._identity, skip_tokens=True):
            current = _substitute(current, again, [], self._book)
        return current

    def restore(self, text: str) -> str:
        """Put the original spelling back for every token of the run."""
        return restore(text, self._book.mapping)


def redact(text: str, identity: PatientIdentity) -> Redacted:
    """One text on its own: a run of one (see `RedactionSession.redact`)."""
    session = RedactionSession(identity)
    return Redacted(session.redact(text), session.mapping)


def restore(text: str, mapping: dict[str, str]) -> str:
    """Put the exact original text back for every known token, in one pass."""
    return _ANY_TOKEN_SHAPE.sub(lambda m: mapping.get(m.group(), m.group()), text)
