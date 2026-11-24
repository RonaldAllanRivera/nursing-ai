"""The one tokenizer: a note (or a glossary form) as tokens with offsets, and matching a form.

Tokens are runs of non-space characters, except that `#` and `@` are tokens of their own (so
"176#" is "176", "#"), a number glued to `%` ends there ("95%RA" is "95%", "RA"), and brackets,
commas, semicolons and parentheses are not part of a word. `c/o`, `U/O` and `SpO2` stay whole.
Redaction placeholders (`[PATIENT_1]`) are not tokens: they never match anything.

Words are compared with `normal_form` (case-folded, no trailing full stop or colon). A glossary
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

_TOKEN = re.compile(
    rf"(?P<placeholder>{PLACEHOLDER.pattern})"
    r"|(?P<symbol>[#@])"
    r"|(?P<percent>\d[\d.]*%)"
    r"|(?P<word>[^\s#@,;()\[\]]+)"
)
_TITLE = re.compile(r"Ms\.?")
_AFTER_TITLE = re.compile(rf"\s+(?:{PLACEHOLDER.pattern}|[^\W\d_a-z])")  # [^\W\d_a-z]: a capital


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
    return bool(_TITLE.fullmatch(token.text) and _AFTER_TITLE.match(text, token.end))


def find_form(text: str, tokens: Sequence[Token], form: str) -> list[tuple[int, int]]:
    """Where a glossary form (a term or variant) is written: the (start, end) of each match.

    `tokens` are `note_tokens(text)`. The form's tokens must follow one another with only
    whitespace between, so a placeholder or a comma in the way is not skipped. A match starting
    on a title ("Ms. Villareal") is not a hit.
    """
    wanted = [normal_form(t.text) for t in note_tokens(form)]
    if not wanted:
        return []
    spans: list[tuple[int, int]] = []
    for i in range(len(tokens) - len(wanted) + 1):
        run = tokens[i : i + len(wanted)]
        if [normal_form(t.text) for t in run] != wanted:
            continue
        if any(text[a.end : b.start].strip() for a, b in pairwise(run)):
            continue
        if is_title(text, run[0]):
            continue
        spans.append((run[0].start, run[-1].end))
    return spans
