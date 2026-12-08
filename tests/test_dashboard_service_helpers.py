"""Small input helpers of the dashboard service: typed numbers, time values and the branch timezone."""
from datetime import datetime, time

import pytest

import dashboard_service
from plan_values import MAX_INPUT_VALUE, parse_setting_number
from manual_fact_editor import parse_manual_value
from dashboard_filters import branch_timezone, coerce_time

# `bool` is deliberately absent from every table of `parse_setting_number`: whether `true` may pass for a plan
# number is the owner's decision, and a test would freeze whichever answer the code gives today.


@pytest.mark.parametrize('raw', [None, '', '   '], ids=['none', 'empty', 'blank'])
def test_plan_setting_without_a_value_is_none(raw):
    """"Nothing typed" is an empty cell, not a zero: a zero plan would be saved and shown as a target of 0."""
    assert parse_setting_number(raw, 'clients') is None
    assert parse_setting_number(raw, 'opz_pct', percent=True) is None


@pytest.mark.parametrize(
    ('raw', 'expected'),
    [
        ('12,5', 12.5),
        ('12.5', 12.5),
        ('1 000', 1000.0),
        ('1\xa0000', 1000.0),
        ('12%', 12.0),
        (' 7 ', 7.0),
        (12, 12.0),
        (12.5, 12.5),
        (0, 0.0),
        ('0', 0.0),
        (MAX_INPUT_VALUE, MAX_INPUT_VALUE),
    ],
    ids=['decimal_comma', 'decimal_point', 'thousands_space', 'thousands_nbsp', 'percent_sign_stripped', 'padded',
         'int', 'float', 'zero', 'zero_text', 'ceiling_itself'],
)
def test_plan_setting_number_reads_what_the_editor_sends(raw, expected):
    """The editor sends typed text as is: a comma, a thousands space or a trailing % must not make the save fail.

    The ceiling itself is accepted, so a plan can be as large as the cap and no larger (see the next test).
    """
    assert parse_setting_number(raw, 'clients') == expected


@pytest.mark.parametrize(
    'raw',
    [
        'nan', 'inf', '-inf', '1e999', float('nan'), float('inf'),
        'abc', '1,2,3', '12 apples', [1], {},
        -1, '-1', -0.5,
        MAX_INPUT_VALUE + 1, '1000000001', 1e300,
    ],
    ids=['nan_text', 'inf_text', 'minus_inf_text', 'overflow_text', 'nan', 'inf',
         'word', 'two_commas', 'trailing_word', 'list', 'dict',
         'minus_one', 'minus_one_text', 'minus_half',
         'just_above_ceiling', 'just_above_ceiling_text', 'huge'],
)
def test_plan_setting_number_rejects_what_is_not_a_plan_value(raw):
    """Garbage, non-finite numbers, negatives (a plan is not a percent change) and values above the cap are a 400.

    Without the finite check `nan` would reach the plan tables and `/dashboard/bundle` could not serialize the
    answer; without the cap `1e300` would turn into `inf` in `opz_pct`.
    """
    with pytest.raises(ValueError):
        parse_setting_number(raw, 'clients')


@pytest.mark.parametrize(
    ('raw', 'expected'),
    [('12,5', 0.125), ('12%', 0.12), (1, 0.01), (100, 1.0), (50.0, 0.5), ('100', 1.0)],
    ids=['decimal_comma', 'percent_sign', 'lower_bound', 'upper_bound', 'float', 'upper_bound_text'],
)
def test_percent_setting_is_stored_as_a_fraction(raw, expected):
    """Percent fields are typed as percents and stored as fractions: 12,5 means 0.125, not 12.5."""
    assert parse_setting_number(raw, 'opz_pct', percent=True) == pytest.approx(expected)


@pytest.mark.parametrize(
    'raw',
    [0, '0', 0.99, -1, '-5', 100.01, 101, 1000, 'nan', 'abc', float('inf')],
    ids=['zero', 'zero_text', 'below_one', 'negative', 'negative_text', 'just_above_hundred', 'above_hundred',
         'thousand', 'nan', 'word', 'inf'],
)
def test_percent_setting_outside_one_to_hundred_is_rejected(raw):
    """A percent of the plan is between 1 and 100: 0 or 1000 is a typo, and a typo must not become a 0 % target."""
    with pytest.raises(ValueError):
        parse_setting_number(raw, 'opz_pct', percent=True)


@pytest.mark.parametrize('raw', [None, ''], ids=['none', 'empty'])
def test_manual_fact_without_a_value_is_none(raw):
    """An empty cell stays "nothing entered" and is not turned into a stored zero."""
    assert parse_manual_value(raw, 'reviews_qty', 7) is None


@pytest.mark.parametrize(
    ('raw', 'expected'),
    [
        (0, 0.0), (0.0, 0.0), (3, 3.0), ('5', 5.0), (2.4, 2.0), (2.5, 3.0), (0.5, 1.0), (16.5, 17.0),
        (MAX_INPUT_VALUE, MAX_INPUT_VALUE),
    ],
    ids=['zero', 'zero_float', 'whole', 'whole_text', 'rounds_down', 'half_up_2_5', 'half_up_0_5', 'half_up_16_5',
         'ceiling_itself'],
)
def test_manual_fact_is_a_whole_count_rounded_half_up(raw, expected):
    """A day's count is a whole number rounded the school way: 2.5 is 3, where Python's `round` would say 2."""
    assert parse_manual_value(raw, 'opz_qty', 7) == expected


@pytest.mark.parametrize(
    'raw',
    ['nan', 'inf', 'abc', float('nan'), float('inf'), float('-inf'), [], {}, -1, -0.1, '-3',
     MAX_INPUT_VALUE + 1, 1e300],
    ids=['nan_text', 'inf_text', 'word', 'nan', 'inf', 'minus_inf', 'list', 'dict', 'minus_one', 'minus_tenth',
         'minus_three_text', 'just_above_ceiling', 'huge'],
)
def test_manual_fact_rejects_garbage_negatives_and_values_above_the_cap(raw):
    """A manual count that is not a finite, non-negative number within the cap is a 400, never a stored `inf`."""
    with pytest.raises(ValueError):
        parse_manual_value(raw, 'opz_qty', 7)


@pytest.mark.parametrize(
    ('raw', 'expected'),
    [
        (None, None),
        (datetime(2025, 3, 3, 9, 30, 15), time(9, 30, 15)),
        (datetime(2025, 3, 3, 9, 30, 15, 123456), time(9, 30, 15, 123456)),
        (time(9, 30, 15), time(9, 30, 15)),
        (time(9, 30, 15, 123456), time(9, 30, 15, 123456)),
        ('09:30:15', time(9, 30, 15)),
        ('2025-03-03T09:30:15', time(9, 30, 15)),
        ('2025-03-03 09:30:15', time(9, 30, 15)),
        ('09:30:15.123456', time(9, 30, 15)),
        ('2025-03-03T09:30:15.123456', time(9, 30, 15)),
        ('2025-03-03 09:30:15.123456', time(9, 30, 15)),
    ],
    ids=['none', 'datetime', 'datetime_micro', 'time', 'time_micro', 'clock_text', 'iso_t_text', 'iso_space_text',
         'clock_text_micro', 'iso_t_text_micro', 'iso_space_text_micro'],
)
def test_coerce_time_reads_every_shape_the_sources_give(raw, expected):
    """Slots and visit moments arrive as objects or as text with a date in front; the time of day is what is kept.

    Text drops its fractional seconds (the slice to `HH:MM:SS`), while a `datetime` / `time` object is returned as
    it is: catches a date left in front of the clock (`ValueError`) and an object round-tripped through text.
    """
    assert coerce_time(raw) == expected


@pytest.mark.parametrize('raw', [None, ''], ids=['none', 'empty'])
def test_branch_timezone_without_a_name_is_the_default(raw):
    """A branch without a stored timezone is read in the default one rather than failing on `ZoneInfo(None)`."""
    assert branch_timezone(raw).key == dashboard_service.DEFAULT_BRANCH_TIMEZONE


def test_branch_timezone_of_a_known_zone_is_that_zone():
    """The branch's own zone is used as is (a zone other than the default shows the name is not ignored)."""
    assert dashboard_service.DEFAULT_BRANCH_TIMEZONE != 'Asia/Vladivostok'
    assert branch_timezone('Asia/Vladivostok').key == 'Asia/Vladivostok'
    assert branch_timezone('UTC').key == 'UTC'


def test_branch_timezone_of_an_unknown_zone_falls_back_to_the_default():
    """A well-formed but unknown zone name (a typo in the branch row) reads as the default, not as a 500.

    A malformed key (characters a zone name cannot hold) raises `ValueError` out of `ZoneInfo` and is not caught
    here; that is left unpinned.
    """
    assert branch_timezone('Not/AZone').key == branch_timezone(None).key
