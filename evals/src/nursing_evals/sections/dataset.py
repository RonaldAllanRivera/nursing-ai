"""The classifier's data: the gold phrases, each with its section, read through the cases module.

A phrase has no fact id or note index here: the Claude export is keyed by case id and quote.
"""

from pathlib import Path
from typing import Final

from nursing_evals.cases import CASES_DIR, LabelledPhrase, Section, labelled_phrases, load_cases

SEED: Final = 2026  # the one default seed everywhere
SECTIONS: Final[tuple[Section, ...]] = ("D", "A", "R")  # every table and matrix uses this order


def load_phrases(directory: Path = CASES_DIR) -> list[LabelledPhrase]:
    """Every gold phrase, in case id then fact order."""
    return labelled_phrases(load_cases(directory))
