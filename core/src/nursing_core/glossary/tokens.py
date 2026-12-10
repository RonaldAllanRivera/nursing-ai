"""The one tokenizer: a note (or a glossary form) as tokens with offsets, and matching a form.

Tokens are runs of non-space characters, except that `#` and `@` are tokens of their own (so
"176#" is "176", "#"), a reading glued to the word after it splits there ("600cc" is "600", "cc";
"120/80HR" is "120/80", "HR"; "8/10.MS" is "8/10", "MS"; "95%RA" is "95%", "RA"; "SpO2", "D5W"
and "POD2", which start with letters, stay whole), a full stop between words written together
splits them ("nagsuka.BP"), a colon before a word splits there ("Meds:MS"; "BP:120/80" stays
whole), "(-)" and "(+)" are whole tokens, and brackets, commas, semicolons, parentheses, quotes,
`?` and `!` are not part of a word. `c/o`, `U/O` and `SpO2` stay whole.
Redaction placeholders (`[PATIENT_1]`) are not tokens: they never match anything, and a letter
with a full stop right before a name placeholder is a middle initial, never a glossary word.

Words are compared with `normal_form` (case-folded, no trailing full stop or colon), with one
exception: a form written as a plain word (small letters, or a first capital: "pt", "Pt") does
not match a written word of two or more letters in capitals only ("PT" for physical therapy is
not `pt`, "PA" is not Taglish `pa`). A form in capitals ("PT", "TMAX") matches any case, so the
glossary lists a capitals form as a variant where the capitals mean the same thing. A glossary
form (term or variant) is tokenized the same way and matched as a run of tokens, so "IVF #2",
"O2 sat" and "U/O" are found. The retrieval search and the drafting pipeline both use this.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from itertools import pairwise

from nursing_core.domain.glossary import normal_form

# Shaped like `nursing_core.pipeline.redact` makes them; a test pins the two together.
PLACEHOLDER = re.compile(r"\[[A-Z_]+_\d+\]")

# Where two words written together split, the full stop or colon dropped: a full stop after two or
# more letters and before a letter or digit ("nagsuka.BP", "bedside.02"), a full stop after a
# digit and before a letter ("8/10.MS"), and a colon before a letter ("Meds:MS", "D:pt").
# "M.S.", "N.P.O.", "c.c.", "37.2" and "BP:120/80" stay whole.
_SPLIT = r"(?<=[^\W\d_]{2})\.(?=[^\W_])|(?<=\d)\.(?=[^\W\d_])|:(?=[^\W\d_])"
_TOKEN = re.compile(
    rf"(?P<placeholder>{PLACEHOLDER.pattern})"
    r"|(?P<sign>\([-+]\))"  # "(-)" and "(+)" are whole, like "c/o"; a bare dash is no token
    r"|(?P<symbol>[#@])"
    r"|(?P<percent>\d[\d.]*%)"
    # A reading glued to the word after it splits there: "300cc" is "300", "cc"; "120/80HR",
    # "12:30PM", "0.5mg", "4-6hrs" and "8/10.MS" likewise. A token that starts with letters
    # ("SpO2", "D5W", "q4h") is whole.
    r"|(?P<unit>\d(?:[\d/.:-]*\d)?(?=[.:]?[^\W\d_]))"
    rf'|(?P<word>(?:(?!{_SPLIT})[^\s#@,;()\[\]?!"])+)'
)
_TITLE = re.compile(r"Ms\.?")
_INITIAL = re.compile(r"[^\W\d_]\.")  # one letter and a full stop: "T."
# Right after a token: the placeholder redaction puts for a person's name.
_BEFORE_NAME = re.compile(r"\s*\[(?:PATIENT|NICKNAME|RELATIVE)_\d+\]")
# After the title: a stop or space, then the placeholder redaction writes for a name.
_AFTER_TITLE = re.compile(rf"(?:\.\s*|\s+|(?<=\.)\s*)(?:{PLACEHOLDER.pattern})")


@dataclass(frozen=True)
class Token:
    text: str
    start: int  # code-point offsets into the text the token came from
    end: int


def note_tokens(redacted_text: str) -> list[Token]:
    """The tokens of a note, placeholders left out."""
    return [
        Token(m.group(), m.start(), m.end())
        for m in _TOKEN.finditer(redacted_text)
        if m.lastgroup != "placeholder"
    ]


def is_title(text: str, token: Token) -> bool:
    """Is this token the title "Ms"/"Ms." rather than the abbreviation MS?

    A title only when the next token is a name placeholder ("Ms. [PATIENT_1]"), the form redaction
    writes. Anything else is MS, however it is written: "Ms. Received 2mg", "Ms Inj 2mg IVTT",
    "Ms. Villareal". Reading a morphine order as a title is the one mistake the search must not
    make, so a name is known only from its placeholder here, and on the typed note from the
    patient's own names (`glossary_flags._title_before_name`).
    """
    return bool(_TITLE.fullmatch(token.text)) and _AFTER_TITLE.match(text, token.end) is not None


def is_initial(text: str, token: Token) -> bool:
    """Is this token a middle initial: one letter and a full stop directly before a name
    placeholder? "[PATIENT_1] T. [PATIENT_1]" and "T. [PATIENT_1]" are a name; "T. 37.8" and
    "T 37.4" are the vital sign."""
    return bool(_INITIAL.fullmatch(token.text)) and _BEFORE_NAME.match(text, token.end) is not None


def _letters(word: str) -> str:
    return "".join(ch for ch in word if ch.isalpha())


def _written_as_plain_word(word: str) -> bool:
    """A form written in small letters ("pt") or with only a first capital ("Pt"), the ways a
    plain word is written; "PT", "SpO2" and "c/O" are not."""
    letters = _letters(word)
    return (
        bool(letters)
        and letters != letters.upper()
        and letters
        in (
            letters.lower(),
            letters.capitalize(),
        )
    )


def _all_capitals(word: str) -> bool:
    """Two or more letters, all capitals ("PT", "C/O"); symbols and digits are not letters."""
    letters = _letters(word)
    return len(letters) >= 2 and letters == letters.upper() and letters != letters.lower()


def find_form(text: str, tokens: Sequence[Token], form: str) -> list[tuple[int, int]]:
    """Where a glossary form (a term or variant) is written: the (start, end) of each match.

    `tokens` are `note_tokens(text)`. The form's tokens must follow one another with only
    whitespace between, so a placeholder or a comma in the way is not skipped. A match starting
    on a title ("Ms. Villareal") or on a middle initial ("[PATIENT_1] T. [PATIENT_1]") is not a
    hit. A form written in small letters (or with a first
    capital: "pt", "Pt") does not match a word of two or more letters written in capitals only
    ("PT" is not `pt`, "PA" is not Taglish `pa`) unless the glossary lists that capitals form.
    """
    form_tokens = note_tokens(form)
    wanted = [normal_form(t.text) for t in form_tokens]
    if not wanted:
        return []
    lowercase = [_written_as_plain_word(t.text) for t in form_tokens]
    spans: list[tuple[int, int]] = []
    for i in range(len(tokens) - len(wanted) + 1):
        run = tokens[i : i + len(wanted)]
        if [normal_form(t.text) for t in run] != wanted:
            continue
        if any(low and _all_capitals(t.text) for low, t in zip(lowercase, run, strict=True)):
            continue
        if any(text[a.end : b.start].strip() for a, b in pairwise(run)):
            continue
        if is_title(text, run[0]) or is_initial(text, run[0]):
            continue
        spans.append((run[0].start, run[-1].end))
    return spans
