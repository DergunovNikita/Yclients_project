"""What the manual facts (reviews, extra OPZ) add to the numbers every showcase reads.

A lower layer of the dashboard: it reads `models`, `plan_config`, `dashboard_filters` and `staff_roles` and nothing
from `dashboard_service`, which imports it. The counting rule has two twins that live side by side,
`_manual_row_counts_clause` (SQL) and `_manual_row_counts` (Python): fix both in one change.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Optional

from sqlalchemy import and_, func, or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from dashboard_filters import (
    StaffSelection,
    coerce_date,
    factual_branch_date,
    month_slices,
    month_window,
    reporting_window_clause,
)
from models import ManualFactMetric
from plan_config import OPZ_QTY_CODE
from staff_roles import administrator_role_periods_by_company


def countable_manual_months(
    start: date,
    end: date,
    factual_at: Optional[datetime] = None,
) -> set[date]:
    """Legacy month rows the period is allowed to count, keyed by the month's 1st day.

    Daily rows need no such set (see `_manual_row_counts`). A whole-month value cannot be split,
    so it counts only where a whole month is the honest answer: the period covers the
    month, or it reaches today while starting no later than the 1st of that month — the
    month-to-date view the dashboard opens with. A past week would otherwise import a whole
    month of top-ups into seven days; early in a month, month-to-date is genuinely a few days long.
    """
    today = factual_branch_date(factual_at)
    countable: set[date] = set()
    for month_start, month_end in month_slices(*month_window(start, end)):
        covers_month = start <= month_start and end >= month_end
        month_to_date = (
            start <= month_start
            and month_start <= today <= month_end
            and end >= today
        )
        if covers_month or month_to_date:
            countable.add(month_start)
    return countable


def _manual_row_counts_clause(start: date, end: date, legacy_months: set[date]) -> Any:
    """SQL form of `_manual_row_counts`."""
    daily = and_(
        ManualFactMetric.period_start == ManualFactMetric.period_end,
        ManualFactMetric.period_start >= start,
        ManualFactMetric.period_start <= end,
    )
    if not legacy_months:
        return daily
    return or_(
        daily,
        and_(
            ManualFactMetric.period_start != ManualFactMetric.period_end,
            ManualFactMetric.period_start.in_(sorted(legacy_months)),
        ),
    )


def _manual_row_counts(row: Any, start: date, end: date, legacy_months: set[date]) -> bool:
    """Whether a stored manual value counts for the window [start, end].

    Editors write one row per day, so a daily row counts when its day lies in the window. Rows
    entered before that are whole months (`period_start != period_end`) and are indivisible, so
    they count only for the months in `legacy_months` (`countable_manual_months`). The rule is
    the same for `reviews_qty` and `opz_qty`; the SQL twin is `_manual_row_counts_clause`.
    """
    period_start = coerce_date(row.period_start)
    if period_start == coerce_date(row.period_end):
        return start <= period_start <= end
    return period_start in legacy_months


async def manual_fact_values_by_staff(
    db: AsyncSession,
    start: date,
    end: date,
    company_id: int,
    staff_ids: list[int],
    metric_code: str,
    legacy_months: set[date],
) -> dict[int, float]:
    """Manual facts of one branch's staff that count for the window (`_manual_row_counts`).

    `legacy_months` is decided once for the whole period, while the window here is a role segment
    of it. Segments are whole month slices, so keeping only the legacy months inside the segment
    lands each month in exactly one segment instead of in every segment its staff appears in.
    """
    if not staff_ids:
        return {}
    window_start, window_end = month_window(start, end)
    segment_legacy = {month for month in legacy_months if window_start <= month <= window_end}
    stmt = (
        select(
            ManualFactMetric.staff_id,
            func.coalesce(func.sum(ManualFactMetric.value), 0.0).label('value'),
        )
        .where(
            _manual_row_counts_clause(start, end, segment_legacy),
            tuple_(ManualFactMetric.company_id, ManualFactMetric.staff_id).in_(
                [(company_id, staff_id) for staff_id in staff_ids]
            ),
            ManualFactMetric.metric_code == metric_code,
            reporting_window_clause(ManualFactMetric.company_id, ManualFactMetric.period_end),
        )
        .group_by(ManualFactMetric.company_id, ManualFactMetric.staff_id)
    )
    return {int(row.staff_id): float(row.value or 0.0) for row in (await db.execute(stmt)).all()}


async def _manual_fact_rows_for_role_periods(
    db: AsyncSession,
    role_periods_by_company: dict[int, dict[int, list[tuple[date, date]]]],
    metric_code: str,
    start: date,
    end: date,
    legacy_months: set[date],
) -> list[Any]:
    """Stored rows that count for the window, in periods in which the staff member was an administrator.

    Every surface that shows a manual fact reads it through this filter, so a value left
    behind by someone who stopped being an administrator cannot count on one screen and
    be missing on another.
    """
    pairs = [
        (company_id, staff_id)
        for company_id, staff_periods in role_periods_by_company.items()
        for staff_id in staff_periods
    ]
    if not pairs:
        return []
    rows = (
        await db.execute(
            select(
                ManualFactMetric.company_id,
                ManualFactMetric.staff_id,
                ManualFactMetric.period_start,
                ManualFactMetric.period_end,
                ManualFactMetric.value,
            ).where(
                _manual_row_counts_clause(start, end, legacy_months),
                tuple_(ManualFactMetric.company_id, ManualFactMetric.staff_id).in_(pairs),
                ManualFactMetric.metric_code == metric_code,
                reporting_window_clause(
                    ManualFactMetric.company_id,
                    ManualFactMetric.period_end,
                ),
            )
        )
    ).all()
    return [
        row for row in rows
        if _manual_row_counts(row, start, end, legacy_months)
        and any(
            role_start <= row.period_end and role_end >= row.period_start
            for role_start, role_end in role_periods_by_company
            .get(int(row.company_id), {})
            .get(int(row.staff_id), [])
        )
    ]


async def manual_fact_values_for_role_periods(
    db: AsyncSession,
    role_periods_by_company: dict[int, dict[int, list[tuple[date, date]]]],
    metric_code: str,
    start: date,
    end: date,
    legacy_months: set[date],
) -> dict[int, float]:
    """Sum counting manual facts per branch over the administrator months only."""
    totals = {company_id: 0.0 for company_id in role_periods_by_company}
    for row in await _manual_fact_rows_for_role_periods(
        db, role_periods_by_company, metric_code, start, end, legacy_months
    ):
        totals[int(row.company_id)] = totals.get(int(row.company_id), 0.0) + float(row.value or 0.0)
    return totals


async def _manual_opz_scope_keys(
    db: AsyncSession,
    start: date,
    end: date,
    company_ids: list[int],
    legacy_months: set[date],
) -> list[tuple[int, int]]:
    """(branch, staff) pairs that carry a counting top-up in the window.

    Resolving administrator role periods costs queries per branch, so the dashboard first
    asks who has anything at all — an empty top-up then stays a single query, and a filled
    one only resolves the branches that actually hold a value.
    """
    if not company_ids:
        return []
    rows = (
        await db.execute(
            select(ManualFactMetric.company_id, ManualFactMetric.staff_id)
            .where(
                _manual_row_counts_clause(start, end, legacy_months),
                ManualFactMetric.company_id.in_(company_ids),
                ManualFactMetric.metric_code == OPZ_QTY_CODE,
                # A stored zero adds nothing, and the editor keeps writing them: counting it as a
                # value would make every branch resolve role periods to add 0.0.
                ManualFactMetric.value != 0,
            )
            .distinct()
        )
    ).all()
    return [(int(row.company_id), int(row.staff_id)) for row in rows]


async def _administrator_role_periods_for_keys(
    db: AsyncSession,
    start: date,
    end: date,
    keys: list[tuple[int, int]],
) -> dict[int, dict[int, list[tuple[date, date]]]]:
    """Administrator months of exactly the (branch, staff) pairs that hold a stored value."""
    selected_by_company: dict[int, set[int]] = {}
    for company_id, staff_id in keys:
        selected_by_company.setdefault(int(company_id), set()).add(int(staff_id))
    role_periods = await administrator_role_periods_by_company(
        db, start, end, sorted(selected_by_company)
    )
    return {
        company_id: {
            sid: periods
            for sid, periods in staff_periods.items()
            if sid in selected_by_company.get(company_id, set())
        }
        for company_id, staff_periods in role_periods.items()
    }


async def manual_opz_by_month(
    db: AsyncSession,
    start: date,
    end: date,
    company_ids: list[int],
    factual_at: Optional[datetime] = None,
) -> dict[date, float]:
    """Counting manual OPZ of the window, keyed by the 1st day of the month each row belongs to."""
    if not company_ids:
        return {}
    legacy_months = countable_manual_months(start, end, factual_at)
    keys = await _manual_opz_scope_keys(db, start, end, company_ids, legacy_months)
    if not keys:
        return {}
    role_periods = await _administrator_role_periods_for_keys(db, start, end, keys)
    totals: dict[date, float] = {}
    for row in await _manual_fact_rows_for_role_periods(
        db, role_periods, OPZ_QTY_CODE, start, end, legacy_months
    ):
        month_start = coerce_date(row.period_start).replace(day=1)
        totals[month_start] = totals.get(month_start, 0.0) + float(row.value or 0.0)
    return totals


async def manual_opz_scope_total(
    db: AsyncSession,
    start: date,
    end: date,
    company_ids: list[int],
    staff_id: Optional[StaffSelection] = None,
    factual_at: Optional[datetime] = None,
) -> float:
    """Manual OPZ of a window, counted the way Plan/fact counts it for a branch.

    Administrator roles are resolved over the same window Plan/fact uses: the staff set depends
    on the window, and two windows would let the same row admit different administrators on the
    two screens. The Overview's baseline calls this with its previous window.

    A staff filter is left out on purpose: the calculated half of a filtered overview is
    attributed to the barber of the visit, so adding the administrator's top-up would
    produce a number that reconciles with neither their Plan/fact row nor the branch.
    """
    if staff_id is not None:
        return 0.0
    return float(sum((await manual_opz_by_month(db, start, end, company_ids, factual_at)).values()))


def apply_manual_opz(fact: dict[str, float], manual_value: float) -> None:
    """Add the manual OPZ top-up to a fact block and re-derive its percentage.

    `_fact_metric_components()` derives `opz_pct` before the manual part is known, so the
    percentage has to follow the summed numerator — otherwise the branch shows a grown
    quantity next to the old share.
    """
    if not manual_value:
        return
    fact['opz_qty'] = float(fact.get('opz_qty') or 0.0) + float(manual_value)
    clients = float(fact.get('clients') or 0.0)
    fact['opz_pct'] = 100.0 * fact['opz_qty'] / clients if clients else 0.0
