"""Finding numbers in a line and reading the unit written right after one."""

import inspect
import re

import pytest
from hypothesis import given
from hypothesis import strategies as st
from nursing_core.domain.notes import Span
from nursing_core.domain.units import Ucum
from nursing_core.pipeline.unit_check import (
    CLAUSE_END,
    WrittenUnit,
    _meaning,  # pyright: ignore[reportPrivateUsage]
    bare_rate_end_after,
    frequencies_in,
    number_value,
    numbers_in,
    time_after,
    unit_after,
    unit_end_after,
    words_with_numbers,
    written_unit,
)


def _unit(text: str, number: str) -> Ucum | None:
    start = text.index(number)
    return unit_after(text, Span(start=start, end=start + len(number)))


def test_hash_after_a_number_is_pounds_but_ivf_hash_3_is_not() -> None:
    assert _unit("wt 176# today", "176") is Ucum.LB
    assert _unit("wt 176 # today", "176") is None
    assert _unit("IVF #3 running", "3") is None


def test_numbers_in_finds_decimals_and_numbers_inside_words() -> None:
    assert numbers_in("D5LR x4, SpO2 95%, BP 90/60, T 37.9") == [
        ("4", Span(start=6, end=7)),
        ("95", Span(start=14, end=16)),
        ("90/60", Span(start=22, end=27)),
        ("37.9", Span(start=31, end=35)),
    ]


def test_unit_after_reads_the_alias_table_with_or_without_a_space() -> None:
    cases = {
        "T 100.2F": ("100.2", Ucum.DEG_F),
        "T 100.2 °F": ("100.2", Ucum.DEG_F),
        "T 100.2 degF": ("100.2", Ucum.DEG_F),
        "T 37.4C": ("37.4", Ucum.CEL),
        "T 37.4\t°C.": ("37.4", Ucum.CEL),
        "600cc": ("600", Ucum.ML),
        "600 mL": ("600", Ucum.ML),
        "600 ml,": ("600", Ucum.ML),
        "176lb": ("176", Ucum.LB),
        "176 lbs": ("176", Ucum.LB),
        "80 kg": ("80", Ucum.KG),
    }
    for text, (number, unit) in cases.items():
        assert _unit(text, number) is unit, text


def test_c_slash_o_is_shorthand_and_not_a_unit() -> None:
    assert _unit("BP 90/60 c/o dizzy", "60") is None
    assert _unit("BP 90/60 C/o dizzy", "60") is None
    assert _unit("2 Foley", "2") is None
    assert _unit("T 38 c/o chills", "38") is None
    assert _unit("2 f/u", "2") is None
    assert _unit("5 u/a", "5") is None
    assert _unit("1 c/w", "1") is None
    assert _unit("3 cc2", "3") is None
    assert _unit("5\nF", "5") is None


def test_units_outside_the_table_are_none() -> None:
    for text, number in [
        ("BP 90/60 mmHg", "60"),
        ("HR 96 bpm", "96"),
        ("SpO2 95%", "95"),
        ("30 gtts/min", "30"),
        ("500 mg", "500"),
        ("2 L nasal", "2"),
        ("37.4 f", "37.4"),
        ("37.4", "37.4"),
    ]:
        assert _unit(text, number) is None, text


def _tokens(text: str) -> list[str]:
    return [token for token, _ in numbers_in(text)]


def test_leading_dot_decimal_is_one_number() -> None:
    assert numbers_in("lorazepam .5 mg") == [(".5", Span(start=10, end=12))]
    assert numbers_in("x.5") == [(".5", Span(start=1, end=3))]
    assert _tokens("37.5") == ["37.5"]
    assert number_value(".5") == number_value("0.5")


def test_numbers_joined_by_a_slash_are_one_group() -> None:
    assert _tokens("gave 1/2 tab, pain 2-3/10, BP 90/60/70") == ["1/2", "2", "3/10", "90/60/70"]
    assert number_value("90/60") != number_value("90")
    assert number_value("90/60") == number_value("90.0/060")


def test_vulgar_fraction_is_one_group_equal_to_its_slash_form() -> None:
    assert numbers_in("took ½ tab") == [("½", Span(start=5, end=6))]
    assert _tokens("¼ and ⅜ and ⅒") == ["¼", "⅜", "⅒"]
    assert number_value("½") == number_value("1/2")
    assert number_value("¾") == number_value("3/4")


def test_superscript_and_subscript_digits_are_not_numbers() -> None:
    assert _tokens("10³ and H₂O and 2²") == ["10", "2"]


def test_digits_with_letters_on_both_sides_are_part_of_a_word() -> None:
    assert _tokens("D5LR, D5W, q4h") == []
    assert _tokens("D5.5LR 7") == ["5.5", "7"]


def test_digits_at_the_end_of_a_word_stay_numbers() -> None:
    assert _tokens("HR120 BT37.4 SpO2 x4 5HR") == ["120", "37.4", "4", "5"]


def _unit_end(text: str, number: str) -> tuple[Ucum, int] | None:
    start = text.index(number)
    return unit_end_after(text, Span(start=start, end=start + len(number)))


def test_unit_spellings_are_folded_and_ends_stay_in_the_typed_text() -> None:
    assert _unit_end("T 37.4 \u2109 x", "37.4") == (Ucum.DEG_F, 8)
    assert _unit_end("T 37.4\u2103.", "37.4") == (Ucum.CEL, 7)
    assert _unit_end("T 37.4\u00a0\u00b0F", "37.4") == (Ucum.DEG_F, 9)
    assert _unit_end("T 37.4\u00baF", "37.4") == (Ucum.DEG_F, 8)
    assert _unit_end("T 37.4\u02daC", "37.4") == (Ucum.CEL, 8)
    assert _unit_end("T 37.4\u00b0 F", "37.4") == (Ucum.DEG_F, 9)
    assert _unit_end("T 37.4 \u00b0", "37.4") is None
    assert _unit_end("T 37.4 \u00b0 mL", "37.4") is None
    assert _unit_end("T 37.4 \u2109ahrenheit", "37.4") is None


def test_hash_must_not_be_followed_by_a_letter_digit_or_slash() -> None:
    assert _unit("wt 176#3", "176") is None
    assert _unit("wt 176#a", "176") is None
    assert _unit("wt 176#/", "176") is None
    assert _unit("wt 176#", "176") is Ucum.LB
    assert _unit("wt 176# today", "176") is Ucum.LB


def test_digits_between_a_label_and_a_unit_are_a_number() -> None:
    assert _tokens("BT37.9C HR121bpm BP120/80mmHg Wt80lb RR20cpm B12mg") == [
        "37.9",
        "121",
        "120/80",
        "80",
        "20",
        "12",
    ]
    assert _tokens("SpO2 HR120 x4 W80KG") == ["120", "4", "80"]


def test_whole_digits_with_letters_that_are_not_a_unit_are_a_word() -> None:
    assert _tokens("D5LR D5W q4h D5NS") == []


def test_a_whole_number_with_a_fraction_is_one_mixed_number() -> None:
    assert numbers_in("gave 1½ tab") == [("1½", Span(start=5, end=7))]
    assert numbers_in("gave 1 1/2 tab") == [("1 1/2", Span(start=5, end=10))]
    assert _tokens("2 3/2 x, 1-1/2") == ["2", "3/2", "1", "1/2"]
    assert _tokens("gave 1  1/2") == ["1  1/2"]


def test_a_mixed_number_equals_its_other_spelling_but_nothing_else() -> None:
    assert number_value("1½") == number_value("1 1/2")
    assert number_value("1½") != number_value("1.5")
    assert number_value("1½") != number_value("1/2")
    assert number_value("1½") != number_value("1")
    assert number_value("1 1/2") != number_value("2 1/2")


def test_the_fraction_slash_and_the_full_width_slash_join_a_group() -> None:
    assert _tokens("1\u20442 and 1\uff0f2 and 90\uff0f60") == ["1\u20442", "1\uff0f2", "90\uff0f60"]
    assert number_value("1\u20442") == number_value("1/2") == number_value("1\uff0f2")
    assert number_value("1\u20442") == number_value("\u00bd")


def test_superscript_zero_is_read_as_a_degree_sign() -> None:
    assert _unit_end("T 37.4\u2070F", "37.4") == (Ucum.DEG_F, 8)
    assert _unit_end("T 37.4\u2070 C", "37.4") == (Ucum.CEL, 9)


def test_a_spaced_or_worded_fraction_after_a_whole_number_is_a_mixed_number() -> None:
    for written in ("1 \u00bd", "1\u00a0\u00bd", "1 and 1/2", "1 and \u00bd"):
        text = f"gave {written} tab"
        assert numbers_in(text) == [(written, Span(start=5, end=5 + len(written)))], written
        assert number_value(written) == number_value("1\u00bd"), written
    assert number_value("1 and 1/2") != number_value("1 and 2/3")
    assert _tokens("1 and 3/2") == ["1", "3/2"]


def test_a_degree_lookalike_is_not_a_letter_after_digits() -> None:
    assert _tokens("T38\u00baC. T38\u02daC T38\u2070C") == ["38", "38", "38"]
    assert _tokens("Wt81kgs") == ["81"]


def test_a_number_with_thousands_separators_is_one_number() -> None:
    assert numbers_in("heparin 5,000 units") == [("5,000", Span(start=8, end=13))]
    assert _tokens("WBC 12,500 and 5,000,000 and 1,000.5") == ["12,500", "5,000,000", "1,000.5"]
    assert number_value("5,000") == number_value("5000")
    assert number_value("5,000,000") == number_value("5000000")
    assert number_value("1,000.5") == number_value("1000.5")
    assert number_value("12,500") != number_value("12")


def test_a_comma_that_is_not_a_thousands_separator_splits_numbers() -> None:
    assert _tokens("5,0001 and 37,5 and 12,34") == ["5", "0001", "37", "5", "12", "34"]


def test_more_spacings_and_an_ampersand_join_a_mixed_number() -> None:
    for written in ("1 AND 1/2", "1 & 1/2", "1  \u00bd", "1\t\u00bd", "1 and\u00a01/2", "1  1/2"):
        text = f"GAVE {written} TAB"
        assert numbers_in(text) == [(written, Span(start=5, end=5 + len(written)))], written
        assert number_value(written) == number_value("1\u00bd"), written


def test_more_spellings_of_weight_and_temperature_units_are_read() -> None:
    cases = {
        "wt 80 kgs": Ucum.KG,
        "wt 80 kilogram": Ucum.KG,
        "wt 80 Kilograms": Ucum.KG,
        "wt 80 pound": Ucum.LB,
        "wt 80 POUNDS": Ucum.LB,
        "wt 80 Fahrenheit": Ucum.DEG_F,
        "wt 80 deg F": Ucum.DEG_F,
        "wt 80 degF": Ucum.DEG_F,
        "wt 80 degrees F": Ucum.DEG_F,
        "wt 80 degrees Fahrenheit": Ucum.DEG_F,
        "wt 80 Celsius": Ucum.CEL,
        "wt 80 deg C": Ucum.CEL,
        "wt 80 degrees c": Ucum.CEL,
        "wt 80 DEGREES CELSIUS": Ucum.CEL,
    }
    for text, unit in cases.items():
        assert _unit(text, "80") is unit, text
    for text in ("wt 80 pounded", "wt 80 deg Fx", "wt 80 degrees", "wt 80 f", "wt 80 kgsx"):
        assert _unit(text, "80") is None, text


@given(st.text())
def test_numbers_and_their_values_never_raise_on_arbitrary_text(text: str) -> None:
    for token, span in numbers_in(text):
        assert text[span.start : span.end] == token
        number_value(token)
        unit_end_after(text, span)


def _written(text: str, number: str) -> WrittenUnit | None:
    start = text.index(number)
    return written_unit(text, Span(start=start, end=start + len(number)))


def test_a_unit_followed_by_a_slash_and_letters_is_a_rate() -> None:
    assert _unit("100 mL/hr", "100") is Ucum.ML
    rate = _written("heparin 1000 units/hr.", "1000")
    assert rate is not None
    assert (rate.compared, rate.rate, rate.end) == ("units", ("hour",), 21)
    per_kg = _written("dopamine 5 mcg/kg/min", "5")
    assert per_kg is not None
    assert (per_kg.compared, per_kg.rate, per_kg.end) == ("mcg", ("kg", "minute"), 21)


def test_rate_denominators_are_read_by_meaning() -> None:
    for text, number, rate in [
        ("100 mL/h", "100", ("hour",)),
        ("100 mL/hrs", "100", ("hour",)),
        ("100 mL/Hour", "100", ("hour",)),
        ("5 mcg/mins", "5", ("minute",)),
        ("1 g/d", "1", ("day",)),
        ("1 L/h", "1", ("hour",)),
        ("1000 u/h", "1000", ("hour",)),
        ("5 mg/kgs/day", "5", ("kg", "day")),
        ("5 mg/cc", "5", ("ml",)),
        ("5 mg/dL", "5", ("dl",)),
        ("12 g/L", "12", ("l",)),
        ("12 g/dL", "12", ("dl",)),
        ("4 mEq/L", "4", ("l",)),
        ("5 units / HR 88", "5", ("?",)),
        ("5 units / HR 88 L radial", "5", ("?",)),
        ("5 units / HR 88 drops", "5", ("?",)),
        ("5 units / HR 88 u/a", "5", ("?",)),
        ("5 units / HR 88/minute", "5", ("?",)),
        ("5 units/hr = 10 mL/hr", "5", ("hour",)),
        ("5 units/hr 0800", "5", ("hour",)),
        ("5 units/h 88", "5", ("hour",)),
        ("5 units/hr\n88", "5", ("hour",)),
        ("5 units / hr", "5", ("hour",)),
        ("5 units per HR 88", "5", ("hour",)),
        ("5 mg/\nhr", "5", ("hour",)),
        ("5 mg per\r\nhour", "5", ("hour",)),
        ("5 mg/kilogram/min", "5", ("kg", "minute")),
        ("5 mg/liter", "5", ("l",)),
        ("2 lpm", "2", ("minute",)),
        ("500 mg/tab", "500", ()),
        ("1000 units", "1000", ()),
    ]:
        written = _written(text, number)
        assert written is not None, text
        assert written.rate == rate, text


def test_every_ounce_spelling_is_the_compared_unit_oz() -> None:
    for text in (
        "8 oz",
        "8 OZ",
        "8 ozs",
        "8 ounce",
        "8 ounces",
        "8 fl oz",
        "8 fl. oz",
        "8 FL.OZ",
        "8oz",
        "8 fl ozs",
        "8 fl ounce",
        "8 fl ounces",
        "8 fluid oz",
        "8 fluid ounces",
        "8 FLUID OUNCES",
        "8 fl\noz",
        "8 fluid\nounces",
    ):
        written = _written(text, "8")
        assert written is not None, text
        assert (written.compared, written.rate, written.end) == ("oz", (), len(text)), text
    rate = _written("8 oz/hr", "8")
    assert rate is not None
    assert (rate.compared, rate.rate) == ("oz", ("hour",))
    for text in ("8 fl", "8 fl ozone", "8 fluid", "8 fluids", "8 fluid intake", "8 fluid ozone"):
        assert _written(text, "8") is None, text


def test_a_slash_then_a_digit_ends_the_unit() -> None:
    written = _written("D5LR 1L/8hrs", "1")
    assert written is not None
    assert (written.compared, written.rate, written.end) == ("l", (), 7)
    assert [token for token, _ in numbers_in("D5LR 1L/8hrs")] == ["1", "8"]
    spaced = _written("1 L / 8 hrs", "1")
    assert spaced is not None
    assert spaced.rate == ()


def test_one_letter_shorthand_has_no_unit_at_all() -> None:
    for text, number in [("T 38 c/o chills", "38"), ("2 f/u", "2"), ("5 u/a", "5"), ("1 c/w", "1")]:
        assert _written(text, number) is None, text
    assert _written("1 U/A.", "1") is None
    assert _written("38 c/d", "38") is None
    assert _written("2 l/a", "2") is None
    assert _written("1 g/a", "1") is None
    assert _written("1 f/h", "1") is None


def test_spaces_around_a_slash_and_per_make_a_rate_only_for_known_denominators() -> None:
    for text, number, rate in [
        ("5 mcg / kg / min", "5", ("kg", "minute")),
        ("5 mcg/ kg/ min", "5", ("kg", "minute")),
        ("1000 units /hr", "1000", ("hour",)),
        ("1000 units per hour", "1000", ("hour",)),
        ("5 mcg PER kg per min", "5", ("kg", "minute")),
        ("2 L/m", "2", ("minute",)),
        ("5 mg per NGT", "5", ()),
        ("1 L / 8 hrs", "1", ()),
        ("1L/D5LR", "1", ()),
        ("5 mg/dose", "5", ()),
    ]:
        written = _written(text, number)
        assert written is not None, text
        assert written.rate == rate, text


def test_only_dose_and_volume_units_take_a_rate_in_the_reader() -> None:
    for text, number in [
        ("T 37.8C/HR 110", "37.8"),
        ("BP 120/80 mmHg/HR 80", "80"),
        ("80 kg/m", "80"),
    ]:
        written = _written(text, number)
        assert written is not None, text
        assert written.rate == (), text


def test_week_month_and_shift_are_denominators_and_long_rates_are_read_whole() -> None:
    for text, number, rate in [
        ("15 mg/week", "15", ("week",)),
        ("15 mg / wk", "15", ("week",)),
        ("15 mg per weeks", "15", ("week",)),
        ("15 mg/month", "15", ("month",)),
        ("15 mg/mo", "15", ("month",)),
        ("15 mg per months", "15", ("month",)),
        ("15 mg/shift", "15", ("shift",)),
        ("5 mcg per kilograms per minute", "5", ("kg", "minute")),
        ("5 micrograms per kilograms per minutes", "5", ("kg", "minute")),
        ("5 mcg per    kilograms   per        minute", "5", ("kg", "minute")),
    ]:
        written = _written(text, number)
        assert written is not None, text
        assert written.rate == rate, text
    whole = _written("5 mcg per kilograms per minute", "5")
    assert whole is not None
    assert whole.end == len("5 mcg per kilograms per minute")


def test_a_denominator_cut_by_the_end_of_the_read_is_finished_not_lost() -> None:
    cut = _written("5 mcg/" + " " * 59 + "kilograms", "5")
    assert cut is not None
    assert cut.rate == ("kg",)
    assert bare_rate_end_after("1000" + " " * 58 + "/minute", Span(start=0, end=4)) == (
        ("minute",),
        69,
    )
    whole = _written("5 mcg" + " " * 60 + "/kg/min", "5")
    assert whole is not None
    assert whole.rate == ("kg", "minute")


def test_the_read_after_a_number_stays_short_on_a_long_unpunctuated_note() -> None:
    from nursing_core.pipeline.unit_check import _fold_after  # pyright: ignore[reportPrivateUsage]

    text = "HR 88 " + "word " * 800
    folded, origin = _fold_after(text, 5)
    assert len(folded) == len(origin) <= 64 + len("word")
    assert written_unit("5 micrograms" + " " * 70 + "/kg/min", Span(start=0, end=1)) is not None
    far = _written("5 micrograms" + " " * 70 + "/kg/min", "5")
    assert far is not None
    assert far.rate == ()


def _time(text: str, number: str) -> tuple[str, int] | None:
    start = text.index(number)
    return time_after(text, Span(start=start, end=start + len(number)))


def test_a_time_word_after_a_number_is_read_by_meaning_with_where_it_ends() -> None:
    for text, meaning in [
        ("x 8 h.", "hour"),
        ("x 8 hr", "hour"),
        ("x 8 HRS,", "hour"),
        ("x 8hour", "hour"),
        ("x 8 hours", "hour"),
        ("x 8\tmin", "minute"),
        ("x 8 mins", "minute"),
        ("x 8 minute", "minute"),
        ("x 8 Minutes", "minute"),
        ("x 8 day", "day"),
        ("x 8 days", "day"),
        ("x 8 wk", "week"),
        ("x 8 wks", "week"),
        ("x 8 week", "week"),
        ("x 8 weeks", "week"),
    ]:
        found = _time(text, "8")
        assert found is not None, text
        assert found[0] == meaning, text
        assert text[: found[1]].rstrip(".,") == text.rstrip(".,"), text


def test_only_a_whole_time_word_right_after_the_number_is_read() -> None:
    for text in (
        "x 8 h2",
        "x 8 hrly",
        "x 8 hourly",
        "x 8 m",
        "x 8 d",
        "Hgb 8 d/t bleeding",
        "x 8 mo",
        "x 8 shifts",
        "x 8 then hours",
        "x 8/hr",
        "x 8\nhours",
    ):
        assert _time(text, "8") is None, text


def test_frequency_words_are_no_longer_words_with_a_number_in_them() -> None:
    found = words_with_numbers("MTX 15 mg weekly, then PRN; twice BID.")
    assert [word for word, _ in found] == ["twice"]


def _meanings(text: str) -> list[tuple[str, tuple[int, int], object]]:
    return [
        (f.text, (f.span.start, f.span.end), f.meaning)
        for f in frequencies_in(text, after_a_unit=True)
    ]


def test_frequencies_are_read_with_their_span_and_meaning() -> None:
    assert _meanings("MTX 15 mg every day.") == [("every day", (10, 19), (1, "day"))]
    assert _meanings("Given Once-A-Day") == [("Once-A-Day", (6, 16), (1, "day"))]
    assert _meanings("x\nweekly") == [("weekly", (2, 8), (1, "week"))]
    assert _meanings("PRN and BID") == [
        ("PRN", (0, 3), ("abbreviation", "prn")),
        ("BID", (8, 11), ("abbreviation", "bid")),
    ]


def test_the_longest_reading_wins_left_to_right() -> None:
    assert [f.text for f in frequencies_in("once daily", after_a_unit=True)] == ["once daily"]
    assert [f.text for f in frequencies_in("every other day", after_a_unit=True)] == [
        "every other day"
    ]
    assert [f.text for f in frequencies_in("3 times a day, then daily", after_a_unit=True)] == [
        "3 times a day",
        "daily",
    ]


def test_synonyms_have_equal_meanings() -> None:
    def one(text: str) -> object:
        [found] = frequencies_in(text, after_a_unit=True)
        return found.meaning

    assert len({one(t) for t in ("daily", "every day", "everyday", "each day", "once a day")}) == 1
    assert len({one(t) for t in ("twice daily", "twice a day", "twice per day")}) == 1
    threes = ("3 times a day", "3.0x daily", "3 x a day", "three times daily")
    assert len({one(t) for t in threes}) == 1
    assert one("2 times a day") == one("twice daily")
    assert one("every other day") != one("every day")
    assert one("OD") != one("daily")
    assert one("3 times a week") != one("3 times a day")


def test_a_frequency_needs_whole_words_and_a_count_or_period() -> None:
    for text in ("dailies", "weekday", "everything", "vomited once", "15 mg per day", "15 mg/day"):
        assert frequencies_in(text, after_a_unit=True) == [], text


def test_a_count_before_every_or_each_is_read_as_a_count() -> None:
    assert _meanings("2 times every day") == [("2 times every day", (0, 17), (2, "day"))]
    assert _meanings("twice each week") == [("twice each week", (0, 15), (2, "week"))]
    assert _meanings("3x each month") == [("3x each month", (0, 13), (3, "month"))]


def test_a_count_before_every_each_or_every_other_takes_the_same_periods_as_without() -> None:
    assert _meanings("2 times every night") == [("2 times every night", (0, 19), (2, "night"))]
    assert _meanings("twice each shift") == [("twice each shift", (0, 16), (2, "shift"))]
    assert _meanings("2 times every other day") == [
        ("2 times every other day", (0, 23), (2, "other day"))
    ]
    assert _meanings("twice every other week") == [
        ("twice every other week", (0, 22), (2, "other week"))
    ]
    assert _meanings("every other day") == [("every other day", (0, 15), (1, "other day"))]
    [counted] = frequencies_in("2 times every other day", after_a_unit=True)
    [plain] = frequencies_in("every other day", after_a_unit=True)
    [every] = frequencies_in("2 times every day", after_a_unit=True)
    assert len({counted.meaning, plain.meaning, every.meaning}) == 3


def test_every_connector_takes_every_period_with_and_without_a_count() -> None:
    for period in ("day", "week", "month", "hour", "night", "shift", "morning", "evening"):
        for connector in ("every", "each"):
            assert _only_meaning(f"{connector} {period}") == (1, period)
            assert _only_meaning(f"twice {connector} {period}") == (2, period)
        for connector in ("a", "an", "per"):
            assert _only_meaning(f"2 times {connector} {period}") == (2, period)
            assert _only_meaning(f"once {connector} {period}") == (1, period)
            assert frequencies_in(f"{connector} {period}", after_a_unit=True) == [], (
                connector,
                period,
            )
        assert _only_meaning(f"every other {period}") == (1, f"other {period}")
        assert _only_meaning(f"3x every other {period}") == (3, f"other {period}")
    assert _only_meaning("2 times everyday") == (2, "day")
    assert _only_meaning("2x everyday") == (2, "day")
    assert _only_meaning("everyday") == (1, "day")
    assert _only_meaning("every other night") != _only_meaning("nightly")


def _only_meaning(text: str) -> object:
    [found] = frequencies_in(text, after_a_unit=True)
    assert found.text == text
    return found.meaning


def test_a_or_an_and_a_period_right_after_a_dose_is_one_per_period() -> None:
    for period in ("day", "week", "month", "night", "shift"):
        text = f"MTX 15 mg a {period}"
        assert _meanings(text) == [(f"a {period}", (10, len(text)), (1, period))], text
    assert _meanings("IVF 1 L a shift, 2 gtts a day, 8 oz A-DAY") == [
        ("a shift", (8, 15), (1, "shift")),
        ("a day", (24, 29), (1, "day")),
        ("A-DAY", (36, 41), (1, "day")),
    ]
    assert _only_meaning("daily") == _meanings("15 mg a day")[0][2]
    # "once a day" and "twice a day" after a dose are still read whole.
    assert _meanings("15 mg once a day") == [("once a day", (6, 16), (1, "day"))]
    assert _meanings("15 mg twice a day") == [("twice a day", (6, 17), (2, "day"))]


def test_a_or_an_and_a_period_is_no_frequency_after_anything_but_a_dose_with_no_rate() -> None:
    for text in (
        "fever for a day",
        "HR 88 a day",
        "15 a day",
        "1000 units an hour",
        "1 mg a minute",
        "15 mg/kg a day",
        "15 mg a days",
        "15 mg per day",
    ):
        assert frequencies_in(text, after_a_unit=True) == [], text
    assert [f.meaning for f in frequencies_in("6 tabs a day", after_a_unit=True)] == [(1, "day")]
    rate = _written("15 mg per day", "15")
    assert rate is not None
    assert rate.rate == ("day",)


def test_a_or_an_and_a_period_before_a_time_word_says_when_not_how_often() -> None:
    for text in (
        "15 mg a day ago",
        "500 mg a week ago",
        "15 mg a day early",
        "1 L a night before",
        "15 mg a day prior",
        "15 mg a day earlier",
        "15 mg a month later",
        "15 mg a shift late",
        "15 mg a day\nAGO",
        "15 mg an day   Before",
    ):
        assert frequencies_in(text, after_a_unit=True) == [], text
    # Only a whole time word right after the period, past spaces or a line break, stops it.
    for text in (
        "15 mg a day.",
        "15 mg a day, then",
        "15 mg a day for 3 days",
        "15 mg a day, ago",
        "15 mg a day lately",
        "15 mg a day-ago",
    ):
        assert [f.meaning for f in frequencies_in(text, after_a_unit=True)] == [(1, "day")], text


def test_a_quote_is_read_without_a_or_an_and_a_period_after_a_unit() -> None:
    text = "15 mg a day, 15 mg daily, 15 mg once a day, 15 mg 2x/day, 15 mg every day, 1 L a shift"
    assert [f.text for f in frequencies_in(text, after_a_unit=False)] == [
        "daily",
        "once a day",
        "2x/day",
        "every day",
    ]
    assert [f.text for f in frequencies_in(text, after_a_unit=True)] == [
        "a day",
        "daily",
        "once a day",
        "2x/day",
        "every day",
        "a shift",
    ]


def test_a_count_then_a_slash_and_a_period_is_a_counted_frequency() -> None:
    assert _meanings("2x/day") == [("2x/day", (0, 6), (2, "day"))]
    assert _meanings("give 2 times / week") == [("2 times / week", (5, 19), (2, "week"))]
    for period in ("day", "week", "month", "hour", "night", "shift", "morning", "evening"):
        assert _only_meaning(f"2x/{period}") == (2, period)
        assert _only_meaning(f"3 times/{period}") == (3, period)
        assert _only_meaning(f"twice/{period}") == (2, period)
    assert _only_meaning("2x/day") == _only_meaning("2 times/day") == _only_meaning("twice a day")
    # With no count before it, "/" and a period is a rate, not a frequency.
    assert frequencies_in("15 mg/day", after_a_unit=True) == []
    rate = _written("15 mg/day", "15")
    assert rate is not None
    assert rate.rate == ("day",)


def test_each_adverb_is_read_alone_and_after_once_or_twice() -> None:
    for adverb, period in (
        ("daily", "day"),
        ("weekly", "week"),
        ("monthly", "month"),
        ("hourly", "hour"),
        ("nightly", "night"),
    ):
        assert _only_meaning(adverb) == (1, period)
        assert _only_meaning(adverb.upper()) == (1, period)
        assert _only_meaning(f"once {adverb}") == (1, period)
        assert _only_meaning(f"twice {adverb}") == (2, period)


def test_a_or_an_and_a_period_reads_only_the_unit_of_the_number_right_before_it() -> None:
    text = ", ".join(f"{i} mg" for i in range(200)) + " a day, 3 pts a week, 1 L a shift"
    calls = 0

    def counting(raw: str, span: Span) -> WrittenUnit | None:
        nonlocal calls
        calls += 1
        return written_unit(raw, span)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("nursing_core.pipeline.unit_check.written_unit", counting)
        found = frequencies_in(text, after_a_unit=True)
    assert [(f.text, f.meaning) for f in found] == [
        ("a day", (1, "day")),
        ("a shift", (1, "shift")),
    ]
    assert calls == 3


def test_count_units_are_compared_units() -> None:
    tabs = _written("2 tabs", "2")
    assert tabs is not None
    assert tabs.compared == "tab"
    amp = _written("1 amp", "1")
    assert amp is not None
    assert amp.compared == "amp"
    assert _written("HR 88 drops to 60", "88") is None


def test_a_count_unit_glued_to_a_letter_and_digits_is_a_word() -> None:
    assert numbers_in("x2tabs") == []
    assert [word for word, _ in words_with_numbers("x2tabs")] == ["x2tabs"]
    glued = _written("2tabs", "2")
    assert glued is not None
    assert glued.compared == "tab"


def test_a_gas_names_digit_belongs_to_the_word() -> None:
    assert numbers_in("SpO2 95%") == [("95", Span(start=5, end=7))]
    assert words_with_numbers("SpO2 95%") == [("SpO2", Span(start=0, end=4))]
    assert numbers_in("PaO2/FiO2 300") == [("300", Span(start=10, end=13))]
    assert numbers_in("RR20") == [("20", Span(start=2, end=4))]
    assert numbers_in("O2 2L") == [("2", Span(start=3, end=4))]
    assert _tokens("O2 1/2 L, CO2 45, etCO2 38, SaO2 98") == ["1/2", "45", "38", "98"]
    assert _tokens("O2sat 95, xO2 3, O22 4, O2. 5") == ["95", "2", "3", "22", "4", "5"]
    assert words_with_numbers("D5W O2sat") == [
        ("D5W", Span(start=0, end=3)),
        ("O2sat", Span(start=4, end=9)),
    ]


def test_a_decimal_after_a_gas_name_digit_is_a_number() -> None:
    assert numbers_in("O2.5L") == [(".5", Span(start=2, end=4))]
    assert number_value(".5") == number_value("0.5")
    assert numbers_in("pO2 95") == [("95", Span(start=4, end=6))]


def test_unknown_period_never_defaults_to_daily() -> None:
    with pytest.raises(ValueError, match="without a reading"):
        _meaning(re.match("q", "q"))  # pyright: ignore[reportArgumentType]
    for written in (
        "every other night",
        "every shift",
        "hourly",
        "nightly",
        "twice a week",
        "once a month",
    ):
        found = frequencies_in(written, after_a_unit=True)
        assert found, written
        assert all(f.meaning[1] != "day" for f in found), written


def test_more_frequency_forms() -> None:
    for text, meaning in (
        ("2x/d", (2, "day")),
        ("2x/wk", (2, "week")),
        ("2x/wks", (2, "week")),
        ("2x/mo", (2, "month")),
        ("2x/hr", (2, "hour")),
        ("2x/h", (2, "hour")),
        ("twice/wk", (2, "week")),
        ("once/day", (1, "day")),
        ("once / d", (1, "day")),
        ("q day", (1, "day")),
        ("qday", (1, "day")),
        ("q week", (1, "week")),
        ("q night", (1, "night")),
        ("q shift", (1, "shift")),
        ("x2 daily", (2, "day")),
        ("x 2 daily", (2, "day")),
        ("x2/day", (2, "day")),
        ("x2 a day", (2, "day")),
        ("every morning", (1, "morning")),
        ("each morning", (1, "morning")),
        ("every evening", (1, "evening")),
        ("each evening", (1, "evening")),
        ("QD", ("abbreviation", "qd")),
    ):
        assert _only_meaning(text) == meaning, text
    assert _only_meaning("every second day") == _only_meaning("every other day")
    assert _only_meaning("every second night") == _only_meaning("every other night")
    for text in ("ambulated x2", "x2tabs", "x2 tabs", "15 mg/d", "15 mg/day", "15 mg/wk"):
        assert frequencies_in(text, after_a_unit=True) == [], text
    assert _only_meaning("every morning") != _only_meaning("every day")


def test_an_hours_interval_is_a_frequency() -> None:
    every_4_hours = _only_meaning("q4h")
    assert every_4_hours == (4, "hours")
    for text in (
        "Q4H",
        "q4hr",
        "q4hrs",
        "q 4 h",
        "q 4 hrs",
        "q4 hours",
        "every 4 hours",
        "every 4 hrs",
        "every 4h",
        "each 4 hours",
        "q04h",
    ):
        assert _only_meaning(text) == every_4_hours, text
    assert _only_meaning("q6h") != every_4_hours
    assert _only_meaning("q24h") != _only_meaning("daily")
    assert _only_meaning("q12h") != _only_meaning("BID")
    for text in ("q1h", "every 1 hour"):
        assert _only_meaning(text) == _only_meaning("every hour") == _only_meaning("hourly")
    ranged = _only_meaning("q4-6h")
    for text in ("q6-4h", "every 6 to 4 hours", "q 6-4 hrs"):
        assert _only_meaning(text) == ranged, text
    for text in ("q 4-6 hrs", "q4\u20136h", "every 4-6 hours", "every 4 to 6 hours"):
        assert _only_meaning(text) == ranged, text
    assert ranged != every_4_hours
    assert ranged != _only_meaning("q6h")
    for text in ("q4", "for 4 hours", "D5W", "x2"):
        assert frequencies_in(text, after_a_unit=True) == [], text


def test_dotted_and_spaced_abbreviations_are_read() -> None:
    for text, undotted in (
        ("q.d.", "QD"),
        ("q.d", "QD"),
        ("Q.D.", "QD"),
        ("q d", "QD"),
        ("b.i.d.", "BID"),
        ("b.i.d", "BID"),
        ("t.i.d.", "TID"),
        ("q.i.d.", "QID"),
        ("q.o.d.", "QOD"),
        ("o.d.", "OD"),
        ("h.s.", "HS"),
        ("p.r.n.", "PRN"),
    ):
        [found] = frequencies_in(text, after_a_unit=True)
        assert found.meaning == _only_meaning(undotted), text
        assert found.text == text, text


def test_a_dotted_abbreviation_is_read_only_whole() -> None:
    for text in ("q.d.s.", "q.h.s.", "q d/c", "q d-c"):
        assert frequencies_in(text, after_a_unit=True) == [], text
    assert [f.text for f in frequencies_in("MTX 15 mg q.d. then b.i.d.", after_a_unit=True)] == [
        "q.d.",
        "b.i.d.",
    ]


def test_a_day_before_breakfast_is_a_frequency() -> None:
    for text in (
        "500 mg a day before breakfast",
        "500 mg a day before lunch",
        "500 mg a day before  dinner",
        "500 mg a day before supper",
        "500 mg a day before meals",
        "500 mg a day before food",
        "500 mg a day before bed",
        "500 mg a day before bedtime",
        "500 mg a day before sleep",
    ):
        assert [f.meaning for f in frequencies_in(text, after_a_unit=True)] == [(1, "day")], text
    for text in ("15 mg a day before", "15 mg a day before the scan", "15 mg a day ago"):
        assert frequencies_in(text, after_a_unit=True) == [], text


def test_after_a_unit_has_no_default() -> None:
    parameter = inspect.signature(frequencies_in).parameters["after_a_unit"]
    assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
    assert parameter.default is inspect.Parameter.empty


def test_q_and_x_take_the_separators_of_other_frequency_words() -> None:
    for text, meaning in (
        ("q-day", (1, "day")),
        ("q - week", (1, "week")),
        ("x-2 daily", (2, "day")),
        ("x - 2 a day", (2, "day")),
    ):
        assert _only_meaning(text) == meaning, text
    assert _only_meaning("q\nday") == (1, "day")
    # A duration is no frequency, and an "x" that starts a word is no count's.
    for text in ("x 3 days", "x3 days", "for 3 days"):
        assert frequencies_in(text, after_a_unit=True) == [], text
    assert [f.text for f in frequencies_in("x-ray 2 daily", after_a_unit=True)] == ["daily"]


def test_every_and_two_periods_joined_by_and_is_a_meaning_of_its_own() -> None:
    for text in (
        "every morning and evening",
        "each morning & evening",
        "every morning and every evening",
        "every morning and each evening",
    ):
        assert _only_meaning(text) == (1, "morning and evening"), text
    assert _only_meaning("every morning and evening") != _only_meaning("every morning")
    assert _meanings("every day and nightly") == [
        ("every day", (0, 9), (1, "day")),
        ("nightly", (14, 21), (1, "night")),
    ]


def test_every_week_and_every_week_is_two_frequencies() -> None:
    found = frequencies_in("MTX 15 mg every week and every week folic acid", after_a_unit=False)
    assert [f.text for f in found] == ["every week", "every week"]
    assert {f.meaning for f in found} == {(1, "week")}


def test_the_stop_of_a_dotted_route_is_no_clause_end_before_a_lowercase_or_all_capitals_word() -> (
    None
):
    for text in (
        "p.o. b.i.d",
        "P.O. B.I.D",
        "p.o. BID",
        "i.v. q6h",
        "Gave i.v. push",
        "given s.c. daily",
        "s.q. weekly",
        "i.m. PRN",
        "s.l. now",
        "p.r. at 1400",
    ):
        assert [m.start() for m in CLAUSE_END.finditer(text)] == [], text


def test_the_stop_of_a_dotted_route_ends_the_clause_before_a_sentences_first_word() -> None:
    for text, stop in (
        ("MTX 15 mg p.o. Daily folic acid", 13),
        ("MTX 15 mg P.O. Daily folic acid", 13),
        ("Morphine 2 mg i.v. Hourly obs", 17),
    ):
        assert [m.start() for m in CLAUSE_END.finditer(text)] == [stop], text


def test_the_stop_of_any_other_dotted_run_still_ends_the_clause() -> None:
    for text, stop in (
        ("Given 2 tabs. Resting.", 12),
        ("Vitamin K. Resting.", 9),
        ("MTX q.d. folic acid", 7),
        ("PRN p.r.n. then", 9),
        ("MTX 15 mg d.c. daily", 13),
        ("Insulin 10 units a.c. weekly", 20),
        ("given p.c. daily", 9),
        ("at 2 p.m. dose", 8),
        ("a.m. dose", 3),
        ("e.g. dose", 3),
        ("t.d.s. dose", 5),
        ("P.C.M. 500 mg", 5),
    ):
        assert [m.start() for m in CLAUSE_END.finditer(text)][:1] == [stop], text
