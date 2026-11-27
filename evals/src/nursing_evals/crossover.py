"""Where a cached whole glossary stops being the cheaper way to give the model its glossary."""

from dataclasses import dataclass
from decimal import Decimal
from typing import Final

from nursing_core.providers.pricing import cost_usd


@dataclass(frozen=True)
class CachePrices:
    """Dollars per million tokens."""

    input: Decimal
    cache_write: Decimal
    cache_read: Decimal


DEFAULT_NOTES_PER_WRITE = 20
_MODEL: Final = "claude-haiku-5-5"


def haiku_prices() -> CachePrices:
    """Haiku's prices per million tokens, read through the public cost function."""
    tokens = 100_000  # the most a Haiku prompt may hold at this price
    scale = Decimal(1_000_000 // tokens)
    return CachePrices(
        input=cost_usd(_MODEL, tokens, 0) * scale,
        cache_write=cost_usd(_MODEL, 0, 0, cache_creation_tokens=tokens) * scale,
        cache_read=cost_usd(_MODEL, 0, 0, cache_read_tokens=tokens) * scale,
    )


def crossover_entries(
    entry_tokens: float,
    top_k: int,
    prices: CachePrices | None = None,
    notes_per_write: int = DEFAULT_NOTES_PER_WRITE,
) -> int:
    """The smallest glossary size N (in entries) where a cached whole glossary costs more per
    note than retrieving `top_k` entries.

    Whole: N * t * (cache_read + cache_write / notes_per_write). Retrieved: top_k * t * input.
    The entry size t cancels, so the answer holds for any size; it stays in the signature to
    make the comparison read as the two costs it is. `notes_per_write` is how many notes share
    one cache write: the cache lives five minutes, so 20 is a busy ward's stretch of notes.
    """
    if entry_tokens <= 0 or top_k < 1 or notes_per_write < 1:
        msg = "entry_tokens, top_k and notes_per_write must be positive"
        raise ValueError(msg)
    price = prices or haiku_prices()
    # N * (read + write / K) > top_k * input, multiplied through by K to stay in exact decimals.
    per_note_times_k = price.cache_read * notes_per_write + price.cache_write
    if per_note_times_k <= 0:
        msg = "a cached glossary that costs nothing is never more expensive"
        raise ValueError(msg)
    return int(top_k * price.input * notes_per_write // per_note_times_k) + 1
