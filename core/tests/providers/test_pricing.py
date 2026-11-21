"""What a call costs: exact decimals, and no silent zero for a model without a price."""

from datetime import date
from decimal import Decimal

import pytest
from nursing_core.providers.pricing import PRICES_CHECKED, cost_usd


def test_cost_for_opus_5_5() -> None:
    assert cost_usd("claude-opus-5-5", 1_000_000, 0) == Decimal("4.00")
    assert cost_usd("claude-opus-5-5", 0, 1_000_000) == Decimal("20.00")
    assert cost_usd("claude-opus-5-5", 0, 0, cache_creation_tokens=1_000_000) == Decimal("5.00")
    assert cost_usd("claude-opus-5-5", 0, 0, cache_read_tokens=1_000_000) == Decimal("0.20")
    # 1,200 input + 800 output + 1,000 cache write + 5,000 cache read
    assert cost_usd("claude-opus-5-5", 1200, 800, 1000, 5000) == Decimal("0.0268")


def test_unknown_model_has_no_price() -> None:
    with pytest.raises(ValueError, match="no price"):
        cost_usd("claude-made-up", 1, 1)


@pytest.mark.parametrize(
    ("model", "per_million"),
    [
        ("claude-opus-5-5", ("4.00", "20.00", "5.00", "0.20")),
        ("claude-sonnet-5-5", ("2.00", "10.00", "2.50", "0.10")),
        ("claude-haiku-5-5", ("0.10", "0.50", "0.125", "0.01")),
    ],
)
def test_cost_for_each_model_with_and_without_batch(
    model: str, per_million: tuple[str, str, str, str]
) -> None:
    tenth = 100_000  # a tenth of a million: Haiku's table stops at a 100K-token prompt
    expected = [Decimal(p) / 10 for p in per_million]
    found = [
        cost_usd(model, tenth, 0),
        cost_usd(model, 0, tenth),
        cost_usd(model, 0, 0, cache_creation_tokens=tenth),
        cost_usd(model, 0, 0, cache_read_tokens=tenth),
    ]
    assert found == expected
    # The Message Batches API halves every part of the price.
    full = cost_usd(model, 20_000, tenth, 30_000, 50_000)
    assert full == expected[0] / 5 + expected[1] + expected[2] * 3 / 10 + expected[3] / 2
    assert cost_usd(model, 20_000, tenth, 30_000, 50_000, batch=True) == full / 2


def test_model_without_a_price_still_raises() -> None:
    with pytest.raises(ValueError, match="no price"):
        cost_usd("claude-made-up", 1, 1, batch=True)


def test_haiku_prompt_over_100k_tokens_raises() -> None:
    # Above 100K prompt tokens Haiku costs five times as much; nothing here sends one that long,
    # so a price that would be wrong is refused instead of guessed.
    assert cost_usd("claude-haiku-5-5", 60_000, 0, 20_000, 20_000) > 0
    with pytest.raises(ValueError, match="100K"):
        cost_usd("claude-haiku-5-5", 60_000, 0, 20_000, 20_001)


def test_prices_say_when_they_were_checked() -> None:
    assert date(2026, 11, 21) <= PRICES_CHECKED
