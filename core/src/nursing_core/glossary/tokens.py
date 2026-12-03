"""The one tokenizer: a note (or a glossary form) as tokens with offsets, and matching a form.

Tokens are runs of non-space characters, except that `#` and `@` are tokens of their own (so
"176#" is "176", "#"), digits glued to letters split there ("600cc" is "600", "cc"; "95%RA" is
"95%", "RA"; "SpO2" and "POD2" stay whole), a full stop between words written together splits
them ("nagsuka.BP"), "(-)" and "(+)" are whole tokens, and brackets, commas, semicolons,
parentheses, quotes, `?` and `!` are not part of a word. `c/o`, `U/O` and `SpO2` stay whole.
Redaction placeholders (`[PATIENT_1]`) are not tokens: they never match anything.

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

# A full stop splits two words written together ("nagsuka.BP", "bedside.02"): it follows two or
# more letters and is followed by a letter or digit. "M.S.", "N.P.O.", "c.c." and "37.2" stay whole.
_SPLIT_STOP = r"(?<=[^\W\d_]{2})\.(?=[^\W_])"
_TOKEN = re.compile(
    rf"(?P<placeholder>{PLACEHOLDER.pattern})"
    r"|(?P<sign>\([-+]\))"  # "(-)" and "(+)" are whole, like "c/o"; a bare dash is no token
    r"|(?P<symbol>[#@])"
    r"|(?P<percent>\d[\d.]*%)"
    r"|(?P<unit>\d+(?=[^\W\d_]))"  # "300cc" is "300", "cc"; "SpO2" (letters first) is whole
    rf'|(?P<word>(?:(?!{_SPLIT_STOP})[^\s#@,;()\[\]?!"])+)'
)
_TITLE = re.compile(r"Ms\.?")
# After the title: a stop or space, then a placeholder or the first letter of a word.
_AFTER_TITLE = re.compile(rf"(?:\.\s*|\s+|(?<=\.)\s*)(?:{PLACEHOLDER.pattern}|(?P<first>\S))")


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

    A title is written with a capital M and a small s, and is followed by a capitalised word or
    a redaction placeholder: "Ms. Villareal", "Ms. [PATIENT_1]". "MS", "ms" and "Ms. given" are
    not titles.
    """
    if not _TITLE.fullmatch(token.text):
        return False
    after = _AFTER_TITLE.match(text, token.end)
    return after is not None and (after.group("first") is None or after.group("first").isupper())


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
    on a title ("Ms. Villareal") is not a hit. A form written in small letters (or with a first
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
        if is_title(text, run[0]):
            continue
        spans.append((run[0].start, run[-1].end))
    return spans
