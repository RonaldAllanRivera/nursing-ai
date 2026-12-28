"""What the handoff command prints: errors in safe words and a run's summary."""

from collections import Counter
from decimal import Decimal
from pathlib import Path
from typing import Final

from nursing_core.domain.errors import AiBudgetReached
from pydantic import ValidationError

from nursing_evals.handoffs.results import HandoffResults
from nursing_evals.money import LiveRefused

# Errors whose own words are ours to print; any other is named by its type only.
_OUR_WORDS: Final = (AiBudgetReached, LiveRefused, ValueError, FileExistsError)
# A failure that starts like this holds only our words, so the whole of it is printed.
_OUR_FAILURES: Final = ("NotSent: ", "ReplayMissing: ", "RecordingNotSaved: ", "stopped")


def ours_to_print(err: Exception) -> bool:
    """A validation error quotes its input, so its words are not ours to print."""
    return isinstance(err, _OUR_WORDS) and not isinstance(err, ValidationError)


def what(err: Exception) -> str:
    """The error in words that are safe to print."""
    return f"{type(err).__name__}: {err}" if ours_to_print(err) else type(err).__name__


def plural(count: int, word: str) -> str:
    return f"{count} {word}" if count == 1 else f"{count} {word}s"


def summary(results: HandoffResults, path: Path, cost: Decimal) -> list[str]:
    failed = [r for r in results.records if r.failure is not None]
    kinds = Counter((r.failure or "").split(":")[0] for r in failed)
    lines = [
        f"handoffs: {len(results.records)}",
        f"failures: {len(failed)}"
        + (f" ({', '.join(f'{k} {n}' for k, n in sorted(kinds.items()))})" if kinds else ""),
    ]
    for record in failed:
        failure = record.failure or ""
        shown = failure if failure.startswith(_OUR_FAILURES) else failure.split(":")[0]
        lines.append(f"  {record.custom_id}: {shown}")
    return [*lines, f"cost: ${cost:.4f}", f"results: {path}"]
