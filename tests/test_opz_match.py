"""The anchor-visit rule of OPZ events, on bare rows with no database.

A booking is an OPZ event when it was made on the day of the client's latest visit or the morning after,
and only the first booking of a visit counts. The windows of the dashboards add up (months into a year),
so each rule here is one a double count or a dropped event would break: a visit on the eve of a period,
two bookings of one visit, a booking made late in the evening UTC that is already tomorrow in the branch.
`tests/test_opz_events_prefilter.py` checks the same rule against a random database world, SQL included.
"""
from datetime import date, datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from dashboard_service import _local_midnight_utc, _match_opz_events

MOSCOW = ZoneInfo('Europe/Moscow')
UTC = ZoneInfo('UTC')
START = date(2025, 3, 1)


def _visit(visit_id, day, moment=None, *, staff_id=5, client_id=1, company_id=1):
    return SimpleNamespace(
        id=visit_id, company_id=company_id, client_id=client_id, staff_id=staff_id, date=day, datetime=moment
    )


def _booking(booking_id, created, booked_for, *, client_id=1, company_id=1, user_id=77):
    return SimpleNamespace(
        id=booking_id, company_id=company_id, client_id=client_id, date=booked_for, create_date=created,
        created_user_id=user_id,
    )


def _ids(events):
    return [event.event_id for event in events]


def test_each_anchor_visit_gets_one_event_from_its_first_booking():
    visits = [
        _visit(1, date(2025, 3, 10), datetime(2025, 3, 10, 10), staff_id=5),
        _visit(2, date(2025, 3, 20), datetime(2025, 3, 20, 11), staff_id=6),
    ]
    bookings = [
        _booking(101, datetime(2025, 3, 10, 12), date(2025, 3, 25)),  # same day as visit 1
        _booking(102, datetime(2025, 3, 10, 18), date(2025, 3, 26)),  # second booking of visit 1: not an event
        _booking(103, datetime(2025, 3, 21, 5), date(2025, 4, 2)),  # morning after visit 2, though visit 1 is older
    ]

    events = _match_opz_events(bookings, visits, MOSCOW, START)

    assert _ids(events) == [101, 103]
    first, second = events
    assert (first.event_date, first.last_visit_date, first.barber_staff_id) == (
        date(2025, 3, 10), date(2025, 3, 10), 5
    )
    assert (second.event_date, second.last_visit_date, second.barber_staff_id) == (
        date(2025, 3, 21), date(2025, 3, 20), 6
    )
    assert (first.client_id, first.company_id, first.created_user_id) == (1, 1, 77)
    assert first.appointment_date == date(2025, 3, 25)
    assert first.create_date == datetime(2025, 3, 10, 12)
    # The first-visit flag needs the client's whole history: the caller sets it.
    assert not first.first_visit


def test_the_caller_orders_the_bookings_and_the_first_one_given_wins():
    """The rule never sorts: SQL hands bookings over by `create_date`, and reversing them changes the winner."""
    visits = [_visit(1, date(2025, 3, 10), datetime(2025, 3, 10, 10))]
    early = _booking(101, datetime(2025, 3, 10, 12), date(2025, 3, 25))
    late = _booking(102, datetime(2025, 3, 10, 18), date(2025, 3, 26))

    assert _ids(_match_opz_events([early, late], visits, MOSCOW, START)) == [101]
    assert _ids(_match_opz_events([late, early], visits, MOSCOW, START)) == [102]


@pytest.mark.parametrize(
    ('created', 'expected_event_date'),
    [
        pytest.param(datetime(2025, 3, 10, 9), date(2025, 3, 10), id='same_day'),
        pytest.param(datetime(2025, 3, 11, 5), date(2025, 3, 11), id='morning_after'),
        pytest.param(datetime(2025, 3, 12, 6), None, id='two_days_later'),
        pytest.param(datetime(2025, 3, 9, 20), None, id='before_the_visit'),
    ],
)
def test_a_booking_counts_on_the_visit_day_or_the_morning_after_only(created, expected_event_date):
    visits = [_visit(1, date(2025, 3, 10), datetime(2025, 3, 10, 10))]

    events = _match_opz_events([_booking(101, created, date(2025, 4, 1))], visits, MOSCOW, START)

    assert [event.event_date for event in events] == ([] if expected_event_date is None else [expected_event_date])


def test_a_booking_before_any_visit_of_the_client_is_no_event():
    assert _match_opz_events(
        [_booking(101, datetime(2025, 3, 5, 9), date(2025, 3, 6))],
        [_visit(1, date(2025, 3, 10), datetime(2025, 3, 10, 10))],
        MOSCOW, START,
    ) == []


def test_a_client_without_visits_and_a_branch_without_bookings_give_nothing():
    visit = _visit(1, date(2025, 3, 10), datetime(2025, 3, 10, 10))
    booking = _booking(101, datetime(2025, 3, 10, 12), date(2025, 3, 25))

    assert _match_opz_events([booking], [], MOSCOW, START) == []
    assert _match_opz_events([], [visit], MOSCOW, START) == []


def test_visits_of_another_client_or_branch_are_not_anchors():
    booking = _booking(101, datetime(2025, 3, 10, 12), date(2025, 3, 25))
    visits = [
        _visit(1, date(2025, 3, 10), datetime(2025, 3, 10, 10), client_id=2),
        _visit(2, date(2025, 3, 10), datetime(2025, 3, 10, 10), company_id=2),
    ]

    assert _match_opz_events([booking], visits, MOSCOW, START) == []


@pytest.mark.parametrize('booked_for', [date(2025, 3, 10), date(2025, 3, 9)], ids=['on_the_visit_day', 'before_it'])
def test_a_booking_not_after_the_visit_is_no_event_and_does_not_take_the_anchor(booked_for):
    """A booking dated on or before the visit is no rebooking; the next real one still is the event."""
    visits = [_visit(1, date(2025, 3, 10), datetime(2025, 3, 10, 10))]
    bookings = [
        _booking(101, datetime(2025, 3, 10, 12), booked_for),
        _booking(102, datetime(2025, 3, 10, 18), date(2025, 3, 25)),
    ]

    assert _ids(_match_opz_events(bookings, visits, MOSCOW, START)) == [102]


def test_a_booking_on_the_eve_of_the_period_is_no_event_but_takes_the_anchor():
    """A visit on the last day before the period is counted by the previous period, never again by this one.

    Its rebooking made that evening is not in the period; a second booking of the same visit the next
    morning is, but the visit was already rebooked, so the period must not count it as a new event.
    """
    visits = [_visit(1, date(2025, 2, 28), datetime(2025, 2, 28, 10))]
    eve = _booking(101, datetime(2025, 2, 28, 12), date(2025, 3, 20))
    morning = _booking(102, datetime(2025, 3, 1, 6), date(2025, 3, 21))

    assert _match_opz_events([eve, morning], visits, MOSCOW, START) == []
    # Without the eve booking the same morning booking is the event, so it is the eve one that held the anchor.
    assert _ids(_match_opz_events([morning], visits, MOSCOW, START)) == [102]


@pytest.mark.parametrize('reverse', [False, True], ids=['as_listed', 'reversed'])
def test_the_latest_visit_of_a_day_is_the_anchor_whatever_order_the_visits_come_in(reverse):
    """Several visits in a day: the later by time, then by id; a visit with no time counts from midnight."""
    day = date(2025, 3, 10)
    visits = [
        _visit(4, day, datetime(2025, 3, 10, 15), staff_id=44),
        _visit(7, day, datetime(2025, 3, 10, 15), staff_id=77),
        _visit(9, day, None, staff_id=99),
        _visit(5, day, datetime(2025, 3, 10, 9), staff_id=55),
    ]
    booking = _booking(101, datetime(2025, 3, 10, 18), date(2025, 3, 25))

    (event,) = _match_opz_events([booking], visits[::-1] if reverse else visits, MOSCOW, START)

    assert event.barber_staff_id == 77


def test_the_visits_given_are_left_in_the_order_they_came():
    """The caller reads the same rows afterwards: the rule works on its own index, not on the caller's list."""
    visits = [
        _visit(2, date(2025, 3, 20), datetime(2025, 3, 20, 10)),
        _visit(1, date(2025, 3, 10), datetime(2025, 3, 10, 10)),
    ]
    given = list(visits)

    _match_opz_events([_booking(101, datetime(2025, 3, 10, 12), date(2025, 3, 25))], visits, MOSCOW, START)

    assert visits == given


@pytest.mark.parametrize(
    ('timezone', 'event_dates'),
    [
        pytest.param(MOSCOW, [date(2025, 3, 11)], id='moscow_is_already_tomorrow'),
        pytest.param(UTC, [date(2025, 3, 10)], id='utc'),
    ],
)
def test_the_booking_day_is_the_branch_day_not_the_utc_day(timezone, event_dates):
    """22:30 UTC is 01:30 the next day in Moscow: the event belongs to the day the branch lived it."""
    visits = [_visit(1, date(2025, 3, 10), datetime(2025, 3, 10, 10))]
    booking = _booking(101, datetime(2025, 3, 10, 22, 30), date(2025, 3, 25))

    assert [event.event_date for event in _match_opz_events([booking], visits, timezone, START)] == event_dates


def test_the_branch_day_can_reach_a_visit_the_utc_day_does_not():
    """Booked at 22:30 UTC the evening before the visit, it is the visit's own day in Moscow: an event there only."""
    visits = [_visit(1, date(2025, 3, 11), datetime(2025, 3, 11, 10))]
    booking = _booking(101, datetime(2025, 3, 10, 22, 30), date(2025, 3, 25))

    assert _ids(_match_opz_events([booking], visits, MOSCOW, START)) == [101]
    assert _match_opz_events([booking], visits, UTC, START) == []


def test_a_booking_without_a_creation_moment_is_skipped():
    visits = [_visit(1, date(2025, 3, 10), datetime(2025, 3, 10, 10))]
    undated = _booking(101, None, date(2025, 3, 25))
    dated = _booking(102, datetime(2025, 3, 10, 12), date(2025, 3, 25))

    assert _ids(_match_opz_events([undated, dated], visits, MOSCOW, START)) == [102]


def test_a_visit_without_a_master_and_a_booking_without_an_author_stay_empty_in_the_event():
    """Visits and bookings with no master / no creator exist; the event carries None, not a crash or a 0."""
    visits = [_visit(1, date(2025, 3, 10), staff_id=None)]
    booking = _booking(101, datetime(2025, 3, 10, 12), date(2025, 3, 25), user_id=None)

    (event,) = _match_opz_events([booking], visits, MOSCOW, START)

    assert (event.barber_staff_id, event.created_user_id) == (None, None)


@pytest.mark.parametrize(
    ('timezone', 'expected'),
    [
        pytest.param(MOSCOW, datetime(2025, 3, 9, 21), id='moscow_midnight_is_21_utc_the_day_before'),
        pytest.param(UTC, datetime(2025, 3, 10), id='utc'),
    ],
)
def test_the_local_midnight_is_stored_as_naive_utc(timezone, expected):
    """`create_date` is stored as naive UTC, so the branch day starts at its local midnight expressed in UTC."""
    assert _local_midnight_utc(date(2025, 3, 10), timezone) == expected
