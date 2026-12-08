"""Query and label helpers shared by several report builders.

They live apart from `dashboard_reports` (the catalog and dispatcher) so that builder modules can
import them without importing the module that imports the builders.
"""

from __future__ import annotations

from calendar import monthrange
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, Callable

from dashboard_filters import (
    COMPLETED_ATTENDANCE,
    StaffSelection,
    appointment_factual_at_condition,
    business_appointment_condition,
    company_scope_clause,
    reporting_window_clause,
    staff_match,
)
from models import Appointment
from report_payload import MAX_PERIOD_BUCKETS, ReportInputError


def appointment_conditions(
    start: date | None,
    end: date,
    company_id: int | None,
    staff_id: StaffSelection | None,
    *,
    attended_only: bool = False,
    allowed_company_ids: list[int] | None = None,
    factual_at: datetime,
) -> list[Any]:
    """Shared appointment filters. A `start` of None opens the window to full history.

    `factual_at` has no default: a caller that forgets it would count visits that have not happened yet.
    """
    conditions = [
        Appointment.date <= end,
        business_appointment_condition(),
        reporting_window_clause(Appointment.company_id, Appointment.date),
    ]
    if start is not None:
        conditions.append(Appointment.date >= start)
    if attended_only:
        conditions.append(Appointment.attendance == COMPLETED_ATTENDANCE)
    conditions.append(appointment_factual_at_condition(factual_at))
    scope = company_scope_clause(Appointment.company_id, company_id, allowed_company_ids)
    if scope is not None:
        conditions.append(scope)
    if staff_id is not None:
        conditions.append(staff_match(Appointment.staff_id, staff_id))
    return conditions


def percent(part: int | float, whole: int | float, digits: int | None = None) -> float | None:
    """`part` as a percentage of `whole`, rounded to `digits` places when given; None for a zero `whole`."""
    if not whole:
        return None
    value = 100.0 * part / whole
    return value if digits is None else round(value, digits)


def month_end(day: date) -> date:
    return day.replace(day=monthrange(day.year, day.month)[1])


def period_key(value: date | datetime | None, granularity: str) -> str:
    if value is None:
        return ''
    day = value.date() if isinstance(value, datetime) else value
    if granularity == 'month':
        return day.replace(day=1).isoformat()
    if granularity == 'week':
        return (day - timedelta(days=day.weekday())).isoformat()
    return day.isoformat()


def month_starts(start: date, end: date) -> list[date]:
    """First days of every calendar month touched by [start, end]: the monthly axis of reports and tables.

    Empty when `end` falls before the month of `start`. Raises ReportInputError past `MAX_PERIOD_BUCKETS` months,
    before building anything: the axis is zero-filled, so a window of centuries would otherwise allocate thousands
    of rows (and a label for each) for a request that has data on a few of them.
    """
    count = (end.year - start.year) * 12 + end.month - start.month + 1
    if count > MAX_PERIOD_BUCKETS:
        raise ReportInputError('period is too long: choose a shorter one')
    first = start.year * 12 + start.month - 1
    return [date(index // 12, index % 12 + 1, 1) for index in range(first, first + max(count, 0))]


def period_starts(start: date, end: date, granularity: str) -> list[str]:
    """Every period start from the one holding `start` to the one holding `end`, so empty periods stay on the axis.

    Raises ReportInputError past `MAX_PERIOD_BUCKETS`: the axis is zero-filled, so a window of centuries by day would
    otherwise allocate millions of rows for a request that has data on a few hundred of them.
    """
    if granularity == 'month':
        return [day.isoformat() for day in month_starts(start, end)]
    current = date.fromisoformat(period_key(start, granularity))
    keys = []
    while current <= end:
        if len(keys) >= MAX_PERIOD_BUCKETS:
            raise ReportInputError(
                f'period is too long for granularity {granularity}: choose a coarser one or a shorter period'
            )
        keys.append(current.isoformat())
        try:
            current += timedelta(days=7 if granularity == 'week' else 1)
        except OverflowError:
            break
    return keys


RU_MONTHS = (
    'январь', 'февраль', 'март', 'апрель', 'май', 'июнь',
    'июль', 'август', 'сентябрь', 'октябрь', 'ноябрь', 'декабрь',
)


def month_label(month: str) -> str:
    """'2026-06' as 'июнь 2026', for text a person reads."""
    year, number = month.split('-')
    return f'{RU_MONTHS[int(number) - 1]} {year}'


SHORT_RU_MONTHS = ('янв', 'фев', 'мар', 'апр', 'май', 'июн', 'июл', 'авг', 'сен', 'окт', 'ноя', 'дек')


def short_month_label(month: str) -> str:
    """'2026-06' as 'июн 2026', for an axis."""
    year, number = month.split('-')
    return f'{SHORT_RU_MONTHS[int(number) - 1]} {year}'


def _ordinal_runs(ordinals: list[int]) -> list[list[int]]:
    """Group sorted ordinals into runs of consecutive values."""
    runs: list[list[int]] = []
    for ordinal in ordinals:
        if runs and ordinal == runs[-1][-1] + 1:
            runs[-1].append(ordinal)
        else:
            runs.append([ordinal])
    return runs


def _describe_runs(ordinals: list[int], label: Callable[[int], str]) -> str:
    """Comma-separated labels; a run of three or more neighbours collapses to 'first – last'."""
    parts = []
    for run in _ordinal_runs(ordinals):
        if len(run) > 2:
            parts.append(f'{label(run[0])} – {label(run[-1])}')
        else:
            parts.extend(label(ordinal) for ordinal in run)
    return ', '.join(parts)


def describe_months(months: list[str]) -> str:
    """ISO months as calendar text; a run of three or more neighbours becomes 'январь 2026 – март 2026'."""
    ordinals = sorted({int(month[:4]) * 12 + int(month[5:7]) - 1 for month in months})

    def label(ordinal: int) -> str:
        return month_label(f'{ordinal // 12:04d}-{ordinal % 12 + 1:02d}')

    return _describe_runs(ordinals, label)


def format_rubles(amount: float | Decimal) -> str:
    """'1 234 ₽' for whole rubles, '1 234,50 ₽' otherwise, for text a person reads."""
    value = round(float(amount), 2)
    text = f'{value:,.0f}' if value == int(value) else f'{value:,.2f}'
    return text.replace(',', ' ').replace('.', ',') + ' ₽'


def format_day(day: date, reference_year: int) -> str:
    """'07.10', or '07.10.2025' when the year is not the one the reader is looking at."""
    return day.strftime('%d.%m') if day.year == reference_year else day.strftime('%d.%m.%Y')


def describe_days(days: list[str], reference_year: int) -> str:
    """ISO days as '03.12, 07.12 – 11.12': a run of three or more neighbours becomes a range."""
    ordinals = sorted({date.fromisoformat(day).toordinal() for day in days})
    return _describe_runs(ordinals, lambda ordinal: format_day(date.fromordinal(ordinal), reference_year))
