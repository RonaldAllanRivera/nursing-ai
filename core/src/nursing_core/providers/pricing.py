"""What a model call costs, from its token counts. Exact decimals, never floats.

Prices are dollars per million tokens from Anthropic's price list, checked on `PRICES_CHECKED`.
A cache write is the 5-minute cache's (1.25 times the input price). The Message Batches API
halves every part.
"""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Final

_MILLION = Decimal(1_000_000)


@dataclass(frozen=True)
class _PerMillion:
    """Dollars per million tokens."""

    input: Decimal
    output: Decimal
    cache_write: Decimal
    cache_read: Decimal


PRICES_CHECKED: Final = date(2026, 11, 21)

_PRICES: dict[str, _PerMillion] = {
    "claude-opus-5-5": _PerMillion(
        input=Decimal("4.00"),
        output=Decimal("20.00"),
        cache_write=Decimal("5.00"),
        cache_read=Decimal("0.20"),
    ),
    "claude-sonnet-5-5": _PerMillion(
        input=Decimal("2.00"),
        output=Decimal("10.00"),
        cache_write=Decimal("2.50"),
        cache_read=Decimal("0.10"),
    ),
    # For prompts of up to 100K tokens; above that Haiku costs five times as much (see below).
    "claude-haiku-5-5": _PerMillion(
        input=Decimal("0.10"),
        output=Decimal("0.50"),
        cache_write=Decimal("0.125"),
        cache_read=Decimal("0.01"),
    ),
}
# Models whose price above a prompt size isn't in the table: a longer prompt raises.
_PRICED_UP_TO: dict[str, int] = {"claude-haiku-5-5": 100_000}


def _price_of(model: str) -> _PerMillion:
    try:
        return _PRICES[model]
    except KeyError:
        raise ValueError("no price is known for this model") from None


def cost_usd(
    model: str,
    input_tokens: int,
    output_tokens: int,
    cache_creation_tokens: int = 0,
    cache_read_tokens: int = 0,
    *,
    batch: bool = False,
) -> Decimal:
    """Raises ValueError for a model with no price, so a call is never silently free, and for a
    prompt longer than the table prices."""
    price = _price_of(model)
    prompt = input_tokens + cache_creation_tokens + cache_read_tokens
    if prompt > _PRICED_UP_TO.get(model, prompt):
        raise ValueError("a prompt over 100K tokens has a higher price than this table holds")
    total = (
        price.input * input_tokens
        + price.output * output_tokens
        + price.cache_write * cache_creation_tokens
        + price.cache_read * cache_read_tokens
    ) / _MILLION
    return total / 2 if batch else total
