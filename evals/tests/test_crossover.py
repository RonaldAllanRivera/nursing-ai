"""Where a cached whole glossary starts to cost more per note than retrieval."""

from decimal import Decimal

from nursing_evals.crossover import (
    DEFAULT_NOTES_PER_WRITE,
    CachePrices,
    crossover_entries,
    haiku_prices,
)

HAIKU = CachePrices(input=Decimal("0.10"), cache_write=Decimal("0.125"), cache_read=Decimal("0.01"))


def test_haiku_prices_come_from_the_price_table() -> None:
    assert haiku_prices() == HAIKU


def test_crossover_for_known_numbers() -> None:
    # Per note, a cached whole glossary of N entries of t tokens costs
    #   N * t * (cache_read + cache_write / notes_per_write)
    #   = N * t * (0.01 + 0.125 / 20) = N * t * 0.01625   (dollars per million tokens)
    # and retrieving top_k = 8 entries costs 8 * t * input = 8 * t * 0.10 = t * 0.8.
    # The whole glossary costs more when N * 0.01625 > 0.8, that is N > 49.23, so the smallest
    # whole number is 50 (49 * 0.01625 = 0.796 is still cheaper; 50 * 0.01625 = 0.8125 is not).
    assert DEFAULT_NOTES_PER_WRITE == 20
    assert crossover_entries(40.0, 8, HAIKU) == 50
    assert crossover_entries(40.0, 8) == 50  # Haiku's prices by default


def test_crossover_does_not_depend_on_entry_size() -> None:
    assert crossover_entries(1.0, 8, HAIKU) == crossover_entries(900.0, 8, HAIKU) == 50


def test_more_notes_per_cache_write_move_the_crossover_up() -> None:
    # 200 notes per write: 0.01 + 0.125 / 200 = 0.010625; 0.8 / 0.010625 = 75.29 -> 76
    assert crossover_entries(40.0, 8, HAIKU, notes_per_write=200) == 76
