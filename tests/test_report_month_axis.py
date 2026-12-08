"""The monthly axis of reports and tables: one list of months, one refusal, raised before any query."""

import inspect
from datetime import date, datetime, timedelta

import pytest

from payment_methods import fetch_payment_breakdown
from report_common import month_starts, period_starts
from report_payload import MAX_PERIOD_BUCKETS, ReportInputError, ReportRequest
from reports_clients import build_retention_3_6_12, build_revenue_at_risk

FROZEN_NOW = datetime(2026, 10, 9, 12, 0)
TODAY = FROZEN_NOW.date()
START_OF_TIME = date(1, 1, 1)  # about 24 000 months before TODAY, far past the limit


def _request(start: date, end: date) -> ReportRequest:
    # `db=None`: a builder that reaches for the database before it checks the axis dies on `None`, not on the refusal.
    return ReportRequest(
        db=None,
        base={'cards': [], 'charts': [], 'tables': [], 'notes': []},
        start=start,
        end=end,
        company_id=None,
        staff_id=None,
        granularity='month',
        allowed_company_ids=[1],
        factual_at=FROZEN_NOW,
    )


# Every way a report asks for a monthly axis, as a call over a window.
MONTHLY_AXES = {
    'month_starts': lambda start, end: month_starts(start, end),
    'period_starts': lambda start, end: period_starts(start, end, 'month'),
    'payment_methods': lambda start, end: fetch_payment_breakdown(None, start, end, [1], FROZEN_NOW),
    'retention': lambda start, end: build_retention_3_6_12(_request(start, end)),
    'revenue_at_risk': lambda start, end: build_revenue_at_risk(_request(start, end)),
}


async def _refusal(call, start: date, end: date) -> str:
    with pytest.raises(ReportInputError) as refused:
        result = call(start, end)
        if inspect.isawaitable(result):
            await result
    return str(refused.value)


def _walk_days(start: date, end: date) -> list[date]:
    """The first day of every month a day of [start, end] falls in, found the slow way."""
    months: list[date] = []
    day = start
    while day <= end:
        first = day.replace(day=1)
        if not months or months[-1] != first:
            months.append(first)
        day += timedelta(days=1)
    return months


@pytest.mark.parametrize('start, end', [
    (date(2026, 9, 7), date(2026, 9, 7)),
    (date(2026, 8, 1), date(2026, 8, 31)),
    (date(2025, 12, 15), date(2026, 2, 1)),
    (date(2024, 1, 31), date(2024, 3, 1)),
    (date(2000, 2, 29), date(2000, 2, 29)),
    (date(2023, 5, 17), date(2026, 9, 7)),
])
def test_the_month_axis_lists_every_month_a_day_of_the_window_falls_in(start, end):
    assert month_starts(start, end) == _walk_days(start, end)
    assert period_starts(start, end, 'month') == [day.isoformat() for day in _walk_days(start, end)]


def test_a_window_ending_inside_the_month_it_starts_in_keeps_that_month_and_an_earlier_end_has_none():
    # Callers cut the end at "today" or the churn cut-off, which can land before the start; the axis is then
    # the start's month if the end is still in it, and nothing otherwise.
    assert month_starts(date(2026, 9, 10), date(2026, 9, 5)) == [date(2026, 9, 1)]
    assert month_starts(date(2026, 9, 10), date(2026, 8, 31)) == []


def test_the_month_axis_ends_with_the_calendar():
    assert month_starts(date(9999, 11, 5), date(9999, 12, 31)) == [date(9999, 11, 1), date(9999, 12, 1)]


@pytest.mark.parametrize('axis', ['month_starts', 'period_starts'])
def test_the_longest_axis_is_served_and_one_month_more_is_refused(axis):
    call = MONTHLY_AXES[axis]
    start = date(2000, 1, 1)
    last_allowed = start.year * 12 + MAX_PERIOD_BUCKETS - 1
    first_over = last_allowed + 1

    assert len(call(start, date(last_allowed // 12, last_allowed % 12 + 1, 15))) == MAX_PERIOD_BUCKETS
    with pytest.raises(ReportInputError):
        call(start, date(first_over // 12, first_over % 12 + 1, 1))


@pytest.mark.asyncio
async def test_every_monthly_axis_refuses_a_window_of_centuries_in_the_same_words_before_any_query():
    messages = {name: await _refusal(call, START_OF_TIME, TODAY) for name, call in MONTHLY_AXES.items()}

    assert len(set(messages.values())) == 1, messages
    # Month is the coarsest granularity there is: advising a coarser one is the hint the daily axis gives.
    assert 'coarser' not in next(iter(messages.values()))


@pytest.mark.parametrize('granularity', ['day', 'week'])
def test_a_daily_or_weekly_axis_refusal_names_the_granularity_to_change(granularity):
    with pytest.raises(ReportInputError, match=granularity) as refused:
        period_starts(START_OF_TIME, TODAY, granularity)

    assert 'coarser' in str(refused.value)
