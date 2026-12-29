"""How the eval pages write their tables and numbers, so every page shows them alike."""

from collections.abc import Sequence
from decimal import ROUND_HALF_EVEN, Decimal, localcontext
from typing import Final

DASH: Final = "—"
# Every average of money is a repeating decimal, so it is written to a declared scale instead of
# to whatever the thread's Decimal context happens to hold.
AVERAGE_QUANTUM: Final = Decimal("1E-10")


def count(value: float) -> str:
    text = f"{value:.2f}".rstrip("0").rstrip(".")
    return text or "0"


def with_spread(value: float | None, spread: float | None, repeats: int, digits: int = 3) -> str:
    """A rate, with its spread when the run was repeated."""
    if value is None:
        return DASH
    if repeats > 1 and spread is not None:
        return f"{value:.{digits}f} ± {spread:.{digits}f}"
    return f"{value:.{digits}f}"


def money(value: Decimal | None) -> str:
    if value is None:
        return DASH
    return "$0" if value == 0 else f"${value:.4f}"


def seconds(ms: float | None) -> str:
    return DASH if ms is None else f"{ms / 1000:.1f}"


def average(value: Decimal) -> Decimal:
    """An average of money at the declared scale, whatever the global Decimal context."""
    with localcontext() as context:
        context.prec = 50
        return value.quantize(AVERAGE_QUANTUM, rounding=ROUND_HALF_EVEN)


def row(cells: Sequence[str]) -> str:
    return "| " + " | ".join(cells) + " |"


def table(header: Sequence[str], rows: Sequence[Sequence[str]]) -> list[str]:
    return [row(header), row(["---"] * len(header)), *(row(r) for r in rows)]
