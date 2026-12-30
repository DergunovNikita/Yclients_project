"""Who is an administrator and who a barber in which month, and which employees belong to a period at all.

A lower layer of the dashboard: it reads `models`, `plan_config`, `opz_events` and `dashboard_filters` and nothing from
`dashboard_service`, which imports it. The per-request caches `administrator_role_periods` and `staff_role_periods`
live in `db.info` here; `drop_role_period_caches` drops every cache listed in `ROLE_DERIVED_CACHES`, three of them
(`staff_opz_segments`, `current_month_administrator_keys`, `administrator_service_scopes`) other readers' by their key,
so a plan save leaves no stale role anywhere.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import date, timedelta
from typing import TYPE_CHECKING, Any, NamedTuple, Optional

from sqlalchemy import and_, exists, literal, or_, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from dashboard_filters import (
    COMPLETED_ATTENDANCE,
    month_slices,
    month_window,
    reporting_window_clause,
    request_cache,
)
from kpi_groups import metric_catalog
from models import (
    PORTAL_MIRROR_POSITIONS,
    Appointment,
    ManualFactMetric,
    PlanMetric,
    PlanStaffInput,
    Staff,
    StaffSchedule,
    is_service_staff_name,
)
from plan_config import STAFF_CATEGORIES, normalize_staff_category

if TYPE_CHECKING:
    from opz_events import OpzEvent


# Months asked per query of `fired_staff_active_months`: every month binds its own dates and branch ids, and one
# query for a window of the whole allowed calendar (2000-2099) would exceed the driver's limit on parameters.
FIRED_STAFF_MONTHS_PER_QUERY = 100

# From this month on a plan alone does not keep a fired employee in a month: plans are set ahead, and whoever left
# before the month began is no part of it. Earlier months keep the old rule: records no shift covers were shared out
# among everyone it lists, and a new one would move their reported numbers from one administrator to another.
PLAN_IS_NO_TRACE_FROM = date(2027, 1, 1)


def staff_role_segments(
    start: date,
    end: date,
    role_periods_by_staff: dict[
        int,
        tuple[list[tuple[date, date]], list[tuple[date, date]]],
    ],
) -> list[tuple[date, date, dict[int, str]]]:
    """Merge adjacent months whose complete staff-role map is identical."""
    segments: list[tuple[date, date, dict[int, str]]] = []
    for slice_start, slice_end in month_slices(start, end):
        categories = {
            staff_id: (
                'administrator'
                if any(
                    period_start <= slice_end and period_end >= slice_start
                    for period_start, period_end in periods[0]
                )
                else 'barber'
            )
            for staff_id, periods in role_periods_by_staff.items()
        }
        if segments and segments[-1][2] == categories:
            segments[-1] = (segments[-1][0], slice_end, categories)
        else:
            segments.append((slice_start, slice_end, categories))
    return segments


@dataclass(frozen=True)
class BranchStaffContext:
    """The staff of one branch for a window, with their plan categories and monthly roles.

    Lives for one call and is never cached: the dicts are mutable and `staff_rows` follows the window.
    """

    staff_rows: list[Any]
    staff_ids: list[int]
    plans_by_staff: dict[int, dict[str, float]]
    categories_by_staff_id: dict[int, str]
    role_periods_by_staff: dict[int, RolePeriods]
    user_id_by_staff: dict[int, Optional[int]]


class RoleSegment(NamedTuple):
    """A stretch of months with the same roles, with the OPZ events made in it.

    `barber_ids` is `None` when the segment has no barbers: "no barber filter", so the visits of the placeholder
    staff do not go to the administrators.
    """

    start: date
    end: date
    categories: dict[int, str]
    admin_ids: list[int]
    barber_ids: list[int] | None
    events: list[OpzEvent]


def role_segments_with_events(
    ctx: BranchStaffContext,
    start: date,
    end: date,
    opz_events: list[OpzEvent],
) -> Iterator[RoleSegment]:
    """The window cut into role segments, the order of `staff_role_segments`, each with its share of the events.

    One cut for Plan/fact rows, the editor's "current OPZ" and the Overview of an administrator: they have to
    spread the same events over the same people.
    """
    for segment_start, segment_end, categories in staff_role_segments(start, end, ctx.role_periods_by_staff):
        barber_ids = [staff_id for staff_id in ctx.staff_ids if categories.get(staff_id) == 'barber']
        yield RoleSegment(
            start=segment_start,
            end=segment_end,
            categories=categories,
            admin_ids=[staff_id for staff_id in ctx.staff_ids if categories.get(staff_id) == 'administrator'],
            barber_ids=barber_ids or None,
            events=[event for event in opz_events if segment_start <= event.event_date <= segment_end],
        )


def plan_row_recency(row: Any) -> tuple[Any, int]:
    """The order of the plan rows that name a staff category: the newest `updated_at` wins, the later row on a tie.

    One order for every reader of the plan category (the monthly roles, the editors' administrator set, the Plan/fact
    rows): SQL gives no order, so what a reader sees last must never decide. A save writes all its rows with one
    `updated_at`, so the tie only separates rows of one save when the data was put there by hand.
    """
    return row.updated_at, row.id


def newest_plan_row(rows: Iterable[Any]) -> Any | None:
    """The row of `rows` that wins by `plan_row_recency`, or `None` for no rows."""
    return max(rows, key=plan_row_recency, default=None)


def newest_plan_categories(input_rows: Iterable[Any], metric_rows: Iterable[Any]) -> dict[tuple[int, int], str]:
    """The category the plan of one month gives each employee, by `(company_id, staff_id)`; no entry for one named
    only by rows without a category.

    A `PlanMetric` row beats a `PlanStaffInput` row, as in `_resolve_staff_role_periods`; among rows of a kind the
    newest wins (`plan_row_recency`). A row filed under another branch than the employee's does not count for him
    (the key says so). Rows carry `id`, `company_id`, `staff_id`, `staff_category` and `updated_at`.
    """
    categories: dict[tuple[int, int], str] = {}
    for rows in (input_rows, metric_rows):
        by_staff: dict[tuple[int, int], list[Any]] = defaultdict(list)
        for row in rows:
            if row.staff_category in STAFF_CATEGORIES:
                by_staff[(int(row.company_id), int(row.staff_id))].append(row)
        categories.update({
            key: newest_plan_row(staff_rows).staff_category for key, staff_rows in by_staff.items()
        })
    return categories


async def administrator_role_periods_by_company(
    db: AsyncSession,
    start: date,
    end: date,
    company_ids: list[int],
) -> dict[int, dict[int, list[tuple[date, date]]]]:
    # One request asks for the same window several times (overview, branch fact, network
    # fact), and every miss costs a Staff query plus the role-period queries. Safe while nothing writes the
    # tables the roles come from (`PlanMetric`, `PlanStaffInput`, `Staff`) and then re-reads
    # roles in the same session — a save that starts doing so must drop this entry.
    cache = request_cache(db, 'administrator_role_periods')
    cache_key = (start, end, tuple(sorted(int(company_id) for company_id in company_ids)))
    cached = cache.get(cache_key)
    if cached is not None:
        return cached
    plan_start, plan_end = month_window(start, end)
    staff_rows = (
        await db.execute(
            select(Staff.id, Staff.name, Staff.position, Staff.company_id).where(
                Staff.company_id.in_(company_ids),
                period_relevant_staff_clause(
                    start,
                    end,
                    plan_start,
                    plan_end,
                ),
            )
        )
    ).all()
    rows_by_company: dict[int, list[Any]] = defaultdict(list)
    for row in staff_rows:
        if is_service_staff_name(row.name):
            continue
        rows_by_company[int(row.company_id)].append(row)

    role_periods_by_company = await staff_role_periods_by_company(
        db,
        start,
        end,
        {
            int(company_id): {
                int(row.id): row.position for row in rows_by_company.get(int(company_id), [])
            }
            for company_id in company_ids
        },
    )
    result: dict[int, dict[int, list[tuple[date, date]]]] = {
        company_id: {
            staff_id: admin_periods
            for staff_id, (admin_periods, _) in role_periods.items()
            if admin_periods
        }
        for company_id, role_periods in role_periods_by_company.items()
    }
    cache[cache_key] = result
    return result


RolePeriods = tuple[list[tuple[date, date]], list[tuple[date, date]]]


# The per-request caches whose answers come from the plan categories and positions, so a plan save makes them stale.
# Left out on purpose: `admin_assigned_records` (its key carries the administrators, barbers and user ids, so other
# roles mean another key), `admin_event_context`, `staff_schedule_coverage` (schedules and sync state, not roles),
# `opz_events`, `company_timezone_names`, `reporting_windows`, `staff_positions` (nothing the plan writes).
ROLE_DERIVED_CACHES = (
    'administrator_role_periods',
    'staff_role_periods',
    'staff_opz_segments',
    'current_month_administrator_keys',
    'administrator_service_scopes',
)


def drop_role_period_caches(db: AsyncSession) -> None:
    for name in ROLE_DERIVED_CACHES:
        db.info.pop(name, None)


async def staff_role_periods_by_company(
    db: AsyncSession,
    start: date,
    end: date,
    positions_by_company: dict[int, dict[int, Optional[str]]],
) -> dict[int, dict[int, RolePeriods]]:
    """Resolve monthly administrator/master periods for staff of several branches in two queries.

    A member's periods depend only on their own plan rows and position, so each answer is kept in
    `db.info` per `(start, end, company, staff, position)` and a request that asks again — the
    network, branch and row views of Plan/fact all do — reads no tables. Safe while nothing
    writes `PlanMetric`/`PlanStaffInput` and then re-reads roles in the same session: a save that
    does so must drop `staff_role_periods`, as `save_plan_settings` does.
    """
    cache: dict[Any, RolePeriods] = request_cache(db, 'staff_role_periods')
    requested = {
        int(company_id): {int(staff_id): position for staff_id, position in current_positions.items()}
        for company_id, current_positions in positions_by_company.items()
    }
    unresolved = {
        company_id: {
            staff_id: position
            for staff_id, position in current_positions.items()
            if (start, end, company_id, staff_id, position) not in cache
        }
        for company_id, current_positions in requested.items()
    }
    unresolved = {company_id: staff for company_id, staff in unresolved.items() if staff}
    if unresolved:
        resolved = await _resolve_staff_role_periods(db, start, end, unresolved)
        for company_id, current_positions in unresolved.items():
            for staff_id, position in current_positions.items():
                cache[(start, end, company_id, staff_id, position)] = resolved[(company_id, staff_id)]
    # Copies: callers own what they get back, the cache keeps its own lists.
    return {
        company_id: {
            staff_id: tuple(list(periods) for periods in cache[(start, end, company_id, staff_id, position)])
            for staff_id, position in current_positions.items()
        }
        for company_id, current_positions in requested.items()
    }


async def staff_role_periods_by_staff(
    db: AsyncSession,
    start: date,
    end: date,
    company_id: int,
    current_positions: dict[int, Optional[str]],
) -> dict[int, RolePeriods]:
    """`staff_role_periods_by_company` for one branch."""
    resolved = await staff_role_periods_by_company(
        db, start, end, {int(company_id): current_positions}
    )
    return resolved[int(company_id)]


async def fired_staff_active_months(
    db: AsyncSession,
    months: list[tuple[date, date]],
    company_ids: list[int],
    staff_ids: list[int],
) -> dict[tuple[int, int], set[int]]:
    """Month indexes in which each fired employee of the request still belongs to the period.

    Same rule as everywhere (`period_relevant_staff_clause`), asked per month; a fired employee is absent from
    the roles of the months after he left (or before he came) instead of taking a share of them. Employees who
    are not fired are not in the result: they keep a role in every month.
    """
    fired_rows = (
        await db.execute(
            select(Staff.company_id, Staff.id).where(
                Staff.id.in_(staff_ids), Staff.company_id.in_(company_ids), Staff.fired != 0
            )
        )
    ).all()
    if not fired_rows:
        return {}
    # No id list inside the branches: it would be bound once per month, and a window of the whole history
    # against a few hundred fired employees would run into the driver's limit on query parameters.
    active: dict[tuple[int, int], set[int]] = {(int(row.company_id), int(row.id)): set() for row in fired_rows}
    indexed_months = list(enumerate(months))
    for offset in range(0, len(indexed_months), FIRED_STAFF_MONTHS_PER_QUERY):
        traced = union_all(*[
            select(Staff.company_id, Staff.id, literal(index).label('month_index')).where(
                Staff.fired != 0,
                Staff.company_id.in_(company_ids),
                period_relevant_staff_clause(month_start, month_end, *month_window(month_start, month_end)),
            )
            for index, (month_start, month_end) in indexed_months[offset:offset + FIRED_STAFF_MONTHS_PER_QUERY]
        ])
        for row in (await db.execute(traced)).all():
            key = (int(row.company_id), int(row.id))
            if key in active:
                active[key].add(int(row.month_index))
    return active


async def _resolve_staff_role_periods(
    db: AsyncSession,
    start: date,
    end: date,
    positions_by_company: dict[int, dict[int, Optional[str]]],
) -> dict[tuple[int, int], RolePeriods]:
    plan_start, plan_end = month_window(start, end)
    company_ids = sorted(positions_by_company)
    staff_ids = sorted({staff_id for positions in positions_by_company.values() for staff_id in positions})
    input_rows = (
        await db.execute(
            select(
                PlanStaffInput.id,
                PlanStaffInput.company_id,
                PlanStaffInput.staff_id,
                PlanStaffInput.period_start,
                PlanStaffInput.period_end,
                PlanStaffInput.staff_category,
                PlanStaffInput.updated_at,
            ).where(
                PlanStaffInput.staff_id.in_(staff_ids),
                PlanStaffInput.company_id.in_(company_ids),
                PlanStaffInput.period_start <= plan_end,
                PlanStaffInput.period_end >= plan_start,
            )
        )
    ).all()
    metric_rows = (
        await db.execute(
            select(
                PlanMetric.id,
                PlanMetric.company_id,
                PlanMetric.staff_id,
                PlanMetric.period_start,
                PlanMetric.period_end,
                PlanMetric.staff_category,
                PlanMetric.updated_at,
            ).where(
                PlanMetric.staff_id.in_(staff_ids),
                PlanMetric.company_id.in_(company_ids),
                PlanMetric.period_start <= plan_end,
                PlanMetric.period_end >= plan_start,
                PlanMetric.staff_category.in_(STAFF_CATEGORIES),
            )
        )
    ).all()
    # Keyed by branch too: a plan row filed under another branch than the one the staff row
    # belongs to must not count for it.
    input_by_staff: dict[tuple[int, int], list[Any]] = defaultdict(list)
    metric_by_staff: dict[tuple[int, int], list[Any]] = defaultdict(list)
    for row in input_rows:
        input_by_staff[(int(row.company_id), int(row.staff_id))].append(row)
    for row in metric_rows:
        metric_by_staff[(int(row.company_id), int(row.staff_id))].append(row)

    months = month_slices(start, end)
    active_months = await fired_staff_active_months(db, months, company_ids, staff_ids)

    resolved: dict[tuple[int, int], RolePeriods] = {}
    for company_id, current_positions in positions_by_company.items():
        for staff_id, position in current_positions.items():
            fallback = normalize_staff_category(position) or 'barber'
            categorized: list[tuple[date, date, str]] = []
            traced_months = active_months.get((company_id, staff_id))
            for month_index, (slice_start, slice_end) in enumerate(months):
                if traced_months is not None and month_index not in traced_months:
                    continue
                input_candidates = [
                    row for row in input_by_staff.get((company_id, staff_id), [])
                    if row.period_start <= slice_end and row.period_end >= slice_start
                    and row.staff_category in STAFF_CATEGORIES
                ]
                metric_candidates = [
                    row for row in metric_by_staff.get((company_id, staff_id), [])
                    if row.period_start <= slice_end and row.period_end >= slice_start
                ]
                candidates = metric_candidates or input_candidates
                selected = newest_plan_row(candidates)
                category = selected.staff_category if selected is not None else fallback
                if (
                    categorized
                    and categorized[-1][2] == category
                    # A month the fired employee sat out is a gap, not part of the run.
                    and categorized[-1][1] + timedelta(days=1) == slice_start
                ):
                    categorized[-1] = (categorized[-1][0], slice_end, category)
                else:
                    categorized.append((slice_start, slice_end, category))
            resolved[(company_id, staff_id)] = (
                [
                    (period_start, period_end)
                    for period_start, period_end, category in categorized
                    if category == 'administrator'
                ],
                [
                    (period_start, period_end)
                    for period_start, period_end, category in categorized
                    if category != 'administrator'
                ],
            )
    return resolved


def staff_row_category(staff_row: Any, plan_category: str | None, plan_values: dict[str, float] | None = None) -> str:
    if plan_category in STAFF_CATEGORIES:
        return plan_category
    category = normalize_staff_category(getattr(staff_row, 'position', None))
    if category in STAFF_CATEGORIES:
        return category
    return 'barber' if plan_values else 'unknown'


async def admin_staff_ids_by_company(
    db: AsyncSession,
    plan_start: date,
    plan_end: date,
    company_ids: list[int],
) -> dict[int, list[int]]:
    """Administrators as Plan/fact sees them — the plan category wins over the position.

    This set drives the manual-fact editors and validates what they write. The reported
    numbers go through the monthly roles instead (`administrator_role_periods_by_company`),
    which is what keeps a value out of the reports once its owner stops being an
    administrator; while plans are monthly the two agree.
    """
    if not company_ids:
        return {}
    staff_rows = (
        await db.execute(
            select(Staff.id, Staff.name, Staff.position, Staff.company_id)
            .where(
                Staff.company_id.in_(company_ids),
                period_relevant_staff_clause(
                    plan_start,
                    plan_end,
                    plan_start,
                    plan_end,
                ),
            )
        )
    ).all()
    # The groups of the plan's own month: a plan row of a group archived in that month decides nobody's category.
    plan_metric_codes = {
        metric['code'] for metric in (await metric_catalog(db, company_ids, plan_start, plan_end)).metrics
    }
    plan_rows = (
        await db.execute(
            select(
                PlanMetric.id,
                PlanMetric.company_id,
                PlanMetric.staff_id,
                PlanMetric.staff_category,
                PlanMetric.updated_at,
            ).where(
                PlanMetric.period_start == plan_start,
                PlanMetric.period_end == plan_end,
                PlanMetric.company_id.in_(company_ids),
                PlanMetric.staff_id.is_not(None),
                PlanMetric.metric_code.in_(plan_metric_codes),
            )
        )
    ).all()
    input_rows = (
        await db.execute(
            select(
                PlanStaffInput.id,
                PlanStaffInput.company_id,
                PlanStaffInput.staff_id,
                PlanStaffInput.staff_category,
                PlanStaffInput.updated_at,
            ).where(
                PlanStaffInput.period_start == plan_start,
                PlanStaffInput.period_end == plan_end,
                PlanStaffInput.company_id.in_(company_ids),
                PlanStaffInput.staff_id.is_not(None),
            )
        )
    ).all()
    plan_category_by_staff = newest_plan_categories(input_rows, plan_rows)

    out: dict[int, list[int]] = {int(company_id): [] for company_id in company_ids}
    for row in staff_rows:
        if is_service_staff_name(row.name):
            continue
        if staff_row_category(row, plan_category_by_staff.get((int(row.company_id), int(row.id)))) != 'administrator':
            continue
        out.setdefault(int(row.company_id), []).append(int(row.id))
    return {company_id: sorted(staff_ids) for company_id, staff_ids in out.items()}


def counts_as_staff():
    """SQL for a `Staff` row that is a person of the branch, not a portal account's mirror.

    Portal owners, branch admins and managers get a synthetic `staff` row per branch
    (`portal_staff_sync`); it is an account, not a chair or a stand. Rows of `admin` and `barber`
    accounts stay staff by design.
    """
    return or_(Staff.position.is_(None), Staff.position.notin_(sorted(PORTAL_MIRROR_POSITIONS)))


def worked_in_period_clause(start: date, end: date):
    """SQL for a `Staff` row with a trace of work in the period: a completed visit, a shift or a non-zero manual fact.

    A booking that never took place does not count: leftover future records of a fired employee must not keep him
    listed.
    """
    has_visit_in_period = exists(
        select(1).where(
            Appointment.staff_id == Staff.id,
            Appointment.company_id == Staff.company_id,
            Appointment.attendance == COMPLETED_ATTENDANCE,
            Appointment.date >= start,
            Appointment.date <= end,
            # Leftover test records and a later owner's visits are not this tenant's result.
            reporting_window_clause(Appointment.company_id, Appointment.date),
        )
    )
    has_schedule_in_period = exists(
        select(1).where(
            StaffSchedule.staff_id == Staff.id,
            StaffSchedule.company_id == Staff.company_id,
            StaffSchedule.date <= end,
            # The day before the period counts only for a shift running over midnight into it.
            or_(
                StaffSchedule.date >= start,
                and_(StaffSchedule.date == start - timedelta(days=1), StaffSchedule.slot_to <= StaffSchedule.slot_from),
            ),
        )
    )
    # An entered value is the employee's result and a trace of work in itself; whether it is counted is still
    # decided by the reporting window and the manual-fact counting rule, not here.
    has_manual_fact_in_period = exists(
        select(1).where(
            ManualFactMetric.staff_id == Staff.id,
            ManualFactMetric.company_id == Staff.company_id,
            ManualFactMetric.value != 0,
            # A daily row by its day; a whole-month row only when the period covers the month, as it is
            # counted (`countable_manual_months`): a week of the month would otherwise keep him for it.
            ManualFactMetric.period_end >= start,
            ManualFactMetric.period_start <= end,
            or_(
                ManualFactMetric.period_start == ManualFactMetric.period_end,
                and_(ManualFactMetric.period_start >= start, ManualFactMetric.period_end <= end),
            ),
            reporting_window_clause(ManualFactMetric.company_id, ManualFactMetric.period_end),
        )
    )
    return or_(has_visit_in_period, has_manual_fact_in_period, has_schedule_in_period)


def period_relevant_staff_clause(
    start: date,
    end: date,
    plan_start: date,
    plan_end: date,
):
    """Staff the plan, the roles and the editors enumerate for a period: mirror rows never qualify.

    The one definition of «belongs to the period». `staff.fired` is the current flag, not history, so a fired
    employee belongs to every period he still left traces in (`worked_in_period_clause`; before
    `PLAN_IS_NO_TRACE_FROM` a plan or a plan input too) and to none after.
    """
    has_plan_in_period = exists(
        select(1).where(
            PlanMetric.staff_id == Staff.id,
            PlanMetric.company_id == Staff.company_id,
            PlanMetric.period_start <= plan_end,
            PlanMetric.period_end >= plan_start,
            PlanMetric.period_start < PLAN_IS_NO_TRACE_FROM,
        )
    )
    has_plan_input_in_period = exists(
        select(1).where(
            PlanStaffInput.staff_id == Staff.id,
            PlanStaffInput.company_id == Staff.company_id,
            PlanStaffInput.period_start <= plan_end,
            PlanStaffInput.period_end >= plan_start,
            PlanStaffInput.period_start < PLAN_IS_NO_TRACE_FROM,
        )
    )
    return and_(
        counts_as_staff(),
        or_(
            Staff.fired == 0,
            worked_in_period_clause(start, end),
            has_plan_in_period,
            has_plan_input_in_period,
        ),
    )
