"""Reciprocal rank fusion: merge several ranked lists into one by rank alone.

An entry's score is the sum over the lists that hold it of 1 / (k + rank), rank starting at 1.
Only ranks matter, so lists scored on different scales (a hit count, a trigram similarity, a
cosine distance) can be merged without making their scores comparable.
"""

import math
from collections import defaultdict
from collections.abc import Mapping, Sequence


def fuse(rankings: Mapping[str, Sequence[str]], k: int = 60) -> list[tuple[str, float]]:
    """(entry id, fused score) for every id in any list, best first, ties by id.

    `rankings` maps a leg's name to its entry ids, best first (each id once per leg). The names
    are labels only: the result does not depend on them or on the order of the legs.
    """
    parts: defaultdict[str, list[float]] = defaultdict(list)
    for ids in rankings.values():
        for rank, entry_id in enumerate(ids, start=1):
            parts[entry_id].append(1.0 / (k + rank))
    # `fsum` is exactly rounded, so the order the legs are added in cannot change a score.
    scores = {entry_id: math.fsum(terms) for entry_id, terms in parts.items()}
    return sorted(scores.items(), key=lambda item: (-item[1], item[0]))
