"""One rule for text that would break out of the tags that frame it in a prompt.

Drafts and the chart tools both put a nurse's words between tags such as `<rough_note>` and
`<source>`. Text that holds one of those tags could end its own block and speak as the prompt, so
it is refused before anything is sent. A tag needs no closing bracket to count: the wrapper's own
closing tag comes right after the text, and its ">" would finish a half-typed one.
"""

import re
import unicodedata
from functools import cache


@cache
def _tag(names: frozenset[str]) -> re.Pattern[str]:
    words = "|".join(re.escape(name) for name in sorted(names))
    return re.compile(rf"<\s*/?\s*(?:{words})(?!\w)", re.IGNORECASE)


def holds_frame_tag(text: str, names: frozenset[str]) -> bool:
    """True when the text holds an opening or closing tag of one of `names`, whole or half-typed.

    Read after folding full-width characters to plain ones and dropping format characters (a
    zero-width space), in any case, with spaces allowed after the bracket."""
    folded = "".join(
        c for c in unicodedata.normalize("NFKC", text) if unicodedata.category(c) != "Cf"
    )
    return _tag(names).search(folded) is not None
