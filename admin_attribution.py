"""Which visits, clients, rebookings and extra services belong to an administrator.

A lower layer of the dashboard: it reads `config`, `models`, `dashboard_filters`, `staff_roles`, `opz_events`,
`kpi_groups` and `sync_control`, and nothing from `dashboard_service`, which imports it. An administrator has no
visits of their own: a selected administrator's Overview takes the branch during their shifts
(`administrator_service_scope`), and the Plan/fact rows share each record, rebooking and extra service out between
the administrators on shift (`_admin_event_assignments`). Both read `staff_schedules`. Without schedule coverage the
Overview scope fails closed, while the hand-out falls back to the creator or the least loaded administrator and the
caller only raises a warning (`staff_schedule_coverage_diagnostic`).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any, Optional
from zoneinfo import ZoneInfo

from sqlalchemy import Date as SQLDate
from sqlalchemy import (
    Time as SQLTime,
    and_,
    cast,
    exists,
    func,
    not_,
    or_,
    select,
)
from sqlalchemy.ext.asyncio import AsyncSession

from config import DEFAULT_BRANCH_TIMEZONE
from dashboard_filters import (
    DateRange,
    StaffSelection,
    appt_revenue_filters,
    branch_local_moment,
    branch_timezone,
    coerce_date,
    coerce_time,
    company_timezone_names,
    factual_branch_date,
    factual_now,
    local_event_moment,
    request_cache,
    schedule_slot_covers_local_moment,
)
from kpi_groups import ACTIVE_GROUP_LINK, IS_EXTRA_GROUP, group_timeline, transaction_group_on
from models import (
    Appointment,
    Company,
    PORTAL_MIRROR_POSITIONS,
    Staff,
    StaffSchedule,
    SyncSourceState,
    Transaction,
)
from opz_events import OpzEvent, first_visit_join
from staff_roles import staff_role_periods_by_staff
from sync_control import STAFF_SCHEDULE_SOURCE


@dataclass(frozen=True)
class AdminAssignmentEvent:
    event_id: int
    event_date: date
    event_moment: Any
    created_user_id: Optional[int]


@dataclass(frozen=True)
class AdministratorServiceScope:
    is_administrator: bool
    company_id: Optional[int] = None
    source_status: str = 'ready'
    missing_sources: tuple[str, ...] = ()
    appointment_condition: Any = None
    appointment_count: int = 0
    unique_client_count: int = 0


async def _admin_event_context(
    db: AsyncSession,
    start: date,
    end: date,
    company_id: int,
    ordered_staff_ids: list[int],
) -> tuple[ZoneInfo, dict[date, list[Any]]]:
    """Branch timezone and StaffSchedule rows (bucketed by local date) for a staff segment.

    Returns the CACHED structure itself, not a copy — read the buckets, or copy before
    changing them (_admin_event_assignments does `list(...)` for exactly this reason). Appending
    to a bucket in place would corrupt every later caller in the same request. Same
    read-only contract as fetch_opz_events, stated because a dict of lists cannot enforce it.

    admin_assigned_records and admin_opz_events_by_created_appointments both
    call _admin_event_assignments for the same (company, staff segment, period) but with
    different event lists — this is the part of that call that does not depend on which
    events are being assigned, so it is fetched once per request instead of twice.
    Cached on the staff-id SET, not just company_id: a different admin roster (a
    different role segment in the same company/period) needs its own schedule rows.
    """
    cache: dict[tuple[Any, ...], tuple[ZoneInfo, dict[date, list[Any]]]] = request_cache(db, 'admin_event_context')
    cache_key = (company_id, tuple(ordered_staff_ids), start, end)
    cached = cache.get(cache_key)
    if cached is not None:
        return cached
    timezone_name = (await company_timezone_names(db, [company_id])).get(company_id)
    timezone = branch_timezone(timezone_name)
    schedule_rows = (
        await db.execute(
            select(
                StaffSchedule.staff_id,
                StaffSchedule.date,
                StaffSchedule.slot_from,
                StaffSchedule.slot_to,
            )
            .where(
                StaffSchedule.staff_id.in_(ordered_staff_ids),
                StaffSchedule.company_id == company_id,
                StaffSchedule.date >= start - timedelta(days=1),
                StaffSchedule.date <= end + timedelta(days=1),
            )
            .order_by(StaffSchedule.date.asc(), StaffSchedule.slot_from.asc(), StaffSchedule.staff_id.asc())
        )
    ).all()
    schedules_by_date: dict[date, list[Any]] = {}
    for row in schedule_rows:
        schedules_by_date.setdefault(coerce_date(row.date), []).append(row)
    result = (timezone, schedules_by_date)
    cache[cache_key] = result
    return result


async def _admin_event_assignments(
    db: AsyncSession,
    start: date,
    end: date,
    company_id: int,
    staff_ids: list[int],
    user_id_by_staff: dict[int, Optional[int]],
    events: list[AdminAssignmentEvent],
) -> dict[int, int]:
    """Which administrator each event belongs to: `event_id` → staff id.

    The creator if they were on shift, else the on-shift administrator with the fewest events that
    local day (so a double-shift day is split evenly), then the fewest over the window, else the creator
    or the least loaded of all over the window. Every event goes to exactly one administrator, so the
    shares sum to the events.
    """
    if not staff_ids or not events:
        return {}
    ordered_staff_ids = sorted({int(staff_id) for staff_id in staff_ids})
    counts = {staff_id: 0 for staff_id in ordered_staff_ids}
    day_counts: dict[date, dict[int, int]] = {}
    assignments: dict[int, int] = {}

    user_to_staff = {
        int(user_id): staff_id
        for staff_id, user_id in user_id_by_staff.items()
        if staff_id in counts and user_id is not None
    }
    timezone, schedules_by_date = await _admin_event_context(
        db, start, end, company_id, ordered_staff_ids
    )

    for event in sorted(events, key=lambda item: (item.event_date, item.event_moment or datetime.min, item.event_id)):
        local_moment = local_event_moment(event.event_moment, timezone)
        local_date = local_moment.date() if local_moment is not None else event.event_date
        creator_staff_id = (
            user_to_staff.get(int(event.created_user_id))
            if event.created_user_id is not None
            else None
        )
        candidate_schedules = list(schedules_by_date.get(local_date, []))
        if local_moment is not None:
            candidate_schedules = [
                *schedules_by_date.get(local_date - timedelta(days=1), []),
                *candidate_schedules,
            ]
        scheduled_staff_ids = {
            int(schedule.staff_id)
            for schedule in candidate_schedules
            # Without a timestamp there is no slot to test: anyone scheduled that day qualifies.
            if local_moment is None
            or schedule_slot_covers_local_moment(
                coerce_date(schedule.date),
                schedule.slot_from,
                schedule.slot_to,
                local_moment,
            )
        }
        if creator_staff_id in scheduled_staff_ids:
            assigned_staff_id = creator_staff_id
        elif scheduled_staff_ids:
            today_counts = day_counts.get(local_date, {})
            assigned_staff_id = min(scheduled_staff_ids, key=lambda sid: (today_counts.get(sid, 0), counts[sid], sid))
        elif creator_staff_id in counts:
            assigned_staff_id = creator_staff_id
        else:
            assigned_staff_id = min(ordered_staff_ids, key=lambda sid: (counts[sid], sid))
        counts[assigned_staff_id] += 1
        today_counts = day_counts.setdefault(local_date, {})
        today_counts[assigned_staff_id] = today_counts.get(assigned_staff_id, 0) + 1
        assignments[event.event_id] = assigned_staff_id

    return assignments


def _scheduled_staff_ids_by_appointment(
    appointment_rows: list[Any],
    schedule_rows: list[Any],
    timezone: ZoneInfo,
    start: date,
    end: date,
) -> dict[int, set[int]]:
    unique_slots = {
        (
            int(row.staff_id),
            coerce_date(row.date),
            coerce_time(row.slot_from),
            coerce_time(row.slot_to),
        )
        for row in schedule_rows
    }
    slots_by_date: dict[date, list[tuple[int, date, time | None, time | None]]] = {}
    for staff_id, schedule_date, slot_from, slot_to in unique_slots:
        slots_by_date.setdefault(schedule_date, []).append(
            (staff_id, schedule_date, slot_from, slot_to)
        )

    result: dict[int, set[int]] = {}
    for appointment in appointment_rows:
        local_moment = local_event_moment(appointment.datetime, timezone)
        if local_moment is None or not start <= local_moment.date() <= end:
            continue
        local_date = local_moment.date()
        candidate_slots = [
            *slots_by_date.get(local_date - timedelta(days=1), []),
            *slots_by_date.get(local_date, []),
        ]
        covered_staff_ids = {
            staff_id
            for staff_id, schedule_date, slot_from, slot_to in candidate_slots
            if schedule_slot_covers_local_moment(
                schedule_date,
                slot_from,
                slot_to,
                local_moment,
            )
        }
        if covered_staff_ids:
            result[int(appointment.id)] = covered_staff_ids
    return result


def _date_period_condition(column: Any, periods: list[tuple[date, date]]) -> Any:
    return or_(*[
        and_(column >= period_start, column <= period_end)
        for period_start, period_end in periods
    ])


def merge_date_periods(periods: list[tuple[date, date]]) -> list[tuple[date, date]]:
    merged: list[tuple[date, date]] = []
    for period_start, period_end in sorted(periods):
        if merged and period_start <= merged[-1][1] + timedelta(days=1):
            merged[-1] = (merged[-1][0], max(merged[-1][1], period_end))
        else:
            merged.append((period_start, period_end))
    return merged


def _postgres_administrator_schedule_condition(staff_id: int, timezone_name: str) -> Any:
    """Whether the administrator's shift covers the visit (an EXISTS over `StaffSchedule`). PostgreSQL only.

    SQL mirror of `schedule_slot_covers_local_moment`; change both together. An overnight shift is matched by the
    morning it runs into, so the shift's day is pinned up front with `IN (day, day - 1)`: leaving the date inside
    the `OR` of the match made the predicate unusable for the planner.
    """
    schedule = StaffSchedule
    local_moment = branch_local_moment(Appointment.datetime, timezone_name)
    local_date = cast(local_moment, SQLDate)
    local_time = cast(local_moment, SQLTime)
    same_day = schedule.date == local_date
    regular_shift = and_(
        schedule.slot_to > schedule.slot_from,
        same_day,
        local_time >= schedule.slot_from,
        local_time < schedule.slot_to,
    )
    overnight_shift = and_(
        schedule.slot_to <= schedule.slot_from,
        or_(
            and_(same_day, local_time >= schedule.slot_from),
            and_(not_(same_day), local_time < schedule.slot_to),
        ),
    )
    return exists(
        select(1).where(
            and_(
                schedule.company_id == Appointment.company_id,
                # Redundant with the match below — every shift it accepts falls on one of these two days — but
                # stated up front it gives the planner a sargable date.
                schedule.date.in_([local_date, local_date - 1]),
                and_(
                    schedule.slot_from.is_not(None),
                    schedule.slot_to.is_not(None),
                    or_(regular_shift, overnight_shift),
                ),
            ),
            schedule.staff_id == staff_id,
        )
    )


async def administrator_service_scope(
    db: AsyncSession,
    start: date,
    end: date,
    staff_id: Optional[StaffSelection],
    allowed_company_ids: Optional[list[int]] = None,
    factual_at: Optional[datetime] = None,
) -> AdministratorServiceScope:
    """Resolve each selected-staff month using its historical role. A group of people is never an administrator."""
    if staff_id is None or isinstance(staff_id, frozenset):
        return AdministratorServiceScope(is_administrator=False)

    factual_at = factual_at or factual_now()
    cache: dict[tuple[Any, ...], AdministratorServiceScope] = request_cache(db, 'administrator_service_scopes')
    key = (
        start,
        end,
        int(staff_id),
        tuple(sorted(allowed_company_ids)) if allowed_company_ids is not None else None,
        factual_at,
    )
    if key in cache:
        return cache[key]

    staff = (
        await db.execute(
            select(Staff.company_id, Staff.position).where(Staff.id == staff_id)
        )
    ).one_or_none()
    if staff is None or staff.position in PORTAL_MIRROR_POSITIONS or (
        allowed_company_ids is not None
        and int(staff.company_id) not in {int(value) for value in allowed_company_ids}
    ):
        result = AdministratorServiceScope(is_administrator=False)
        cache[key] = result
        return result

    company_id = int(staff.company_id)
    admin_periods, master_periods = (
        await staff_role_periods_by_staff(
            db,
            start,
            end,
            company_id,
            {int(staff_id): staff.position},
        )
    )[int(staff_id)]
    if not admin_periods:
        result = AdministratorServiceScope(is_administrator=False)
        cache[key] = result
        return result

    coverage_rows = [
        await _staff_schedule_coverage_info(
            db,
            period_start,
            period_end,
            company_id,
            factual_at=factual_at,
        )
        for period_start, period_end in admin_periods
    ]
    missing_sources = tuple(sorted({
        source
        for coverage in coverage_rows
        for source in coverage.get('missing_sources', [])
    }))
    if any(not coverage['ready'] for coverage in coverage_rows):
        result = AdministratorServiceScope(
            is_administrator=True,
            company_id=company_id,
            source_status='partial',
            missing_sources=missing_sources,
            appointment_condition=Appointment.id.in_([]),
        )
        cache[key] = result
        return result

    timezone_name = (
        await company_timezone_names(db, [company_id])
    ).get(company_id) or DEFAULT_BRANCH_TIMEZONE
    base_filters = appt_revenue_filters(
        start,
        end,
        company_id,
        allowed_company_ids=[company_id],
        factual_at=factual_at,
    )
    admin_date_filter = _date_period_condition(Appointment.date, admin_periods)
    master_filter = (
        and_(
            _date_period_condition(Appointment.date, master_periods),
            Appointment.staff_id == staff_id,
        )
        if master_periods
        else None
    )

    dialect_name = db.get_bind().dialect.name
    if dialect_name == 'postgresql':
        schedule_filter = _postgres_administrator_schedule_condition(
            int(staff_id),
            branch_timezone(timezone_name).key,
        )
        appointment_condition = or_(
            and_(admin_date_filter, schedule_filter),
            *([master_filter] if master_filter is not None else []),
        )
        counts = (
            await db.execute(
                select(
                    func.count(func.distinct(Appointment.id)).label('appointments'),
                    func.count(func.distinct(Appointment.client_id)).label('clients'),
                ).where(base_filters, appointment_condition)
            )
        ).one()
        result = AdministratorServiceScope(
            is_administrator=True,
            company_id=company_id,
            appointment_condition=appointment_condition,
            appointment_count=int(counts.appointments or 0),
            unique_client_count=int(counts.clients or 0),
        )
        cache[key] = result
        return result

    appointment_rows = (
        await db.execute(
            select(
                Appointment.id,
                Appointment.date,
                Appointment.datetime,
                Appointment.staff_id,
                Appointment.client_id,
            ).where(base_filters)
        )
    ).all()
    schedule_rows = (
        await db.execute(
            select(
                StaffSchedule.staff_id,
                StaffSchedule.date,
                StaffSchedule.slot_from,
                StaffSchedule.slot_to,
            ).where(
                StaffSchedule.company_id == company_id,
                StaffSchedule.staff_id == staff_id,
                StaffSchedule.date >= min(period[0] for period in admin_periods) - timedelta(days=1),
                StaffSchedule.date <= max(period[1] for period in admin_periods),
            )
        )
    ).all()
    scheduled = _scheduled_staff_ids_by_appointment(
        appointment_rows,
        schedule_rows,
        branch_timezone(timezone_name),
        start,
        end,
    )

    def _inside(value: date, periods: list[tuple[date, date]]) -> bool:
        return any(period_start <= value <= period_end for period_start, period_end in periods)

    appointment_ids = frozenset(
        int(row.id)
        for row in appointment_rows
        if (
            _inside(coerce_date(row.date), admin_periods)
            and int(staff_id) in scheduled.get(int(row.id), set())
        ) or (
            _inside(coerce_date(row.date), master_periods)
            and row.staff_id == staff_id
        )
    )
    result = AdministratorServiceScope(
        is_administrator=True,
        company_id=company_id,
        appointment_condition=Appointment.id.in_(appointment_ids),
        appointment_count=len(appointment_ids),
        unique_client_count=len({
            int(row.client_id)
            for row in appointment_rows
            if int(row.id) in appointment_ids and row.client_id is not None
        }),
    )
    cache[key] = result
    return result


async def _staff_schedule_coverage_info(
    db: AsyncSession,
    start: date,
    end: date,
    company_id: int,
    factual_at: Optional[datetime] = None,
) -> dict[str, Any]:
    """Schedule/timestamp coverage of one branch and period, memoised for the request.

    Plan/fact asks the same (period, branch) from the role segment and again from the
    diagnostic; callers only read the dict, and nothing in a request writes the sync state.
    """
    factual_at = factual_at or factual_now()
    cache: dict[tuple, dict[str, Any]] = request_cache(db, 'staff_schedule_coverage')
    key = (start, end, company_id, factual_at)
    if key not in cache:
        cache[key] = await _load_staff_schedule_coverage(db, start, end, company_id, factual_at)
    return cache[key]


async def _load_staff_schedule_coverage(
    db: AsyncSession,
    start: date,
    end: date,
    company_id: int,
    factual_at: datetime,
) -> dict[str, Any]:
    reporting_start, reporting_end, state = (
        await db.execute(
            select(Company.reporting_start_date, Company.reporting_end_date, SyncSourceState)
            .outerjoin(
                SyncSourceState,
                and_(
                    SyncSourceState.company_id == Company.id,
                    SyncSourceState.source == STAFF_SCHEDULE_SOURCE,
                ),
            )
            .where(Company.id == company_id)
        )
    ).one()
    if reporting_start is None:
        reporting_start = await db.scalar(
            select(func.min(Appointment.date)).where(Appointment.company_id == company_id)
        ) or factual_branch_date()
    first_reportable_date = max(start, coerce_date(reporting_start))
    # A branch that left the tenant stops being synced, so schedule coverage must not be
    # demanded past its last day — it would never arrive and the period would read partial.
    last_reportable_date = (
        min(end, coerce_date(reporting_end)) if reporting_end is not None else end
    )
    required_start = first_reportable_date - timedelta(days=1)
    no_reportable_period = first_reportable_date > last_reportable_date
    invalid_event_timestamps = False
    if not no_reportable_period:
        invalid_event_timestamps = bool(
            await db.scalar(
                select(
                    exists(
                        select(1).where(
                            appt_revenue_filters(
                                first_reportable_date,
                                last_reportable_date,
                                company_id,
                                factual_at=factual_at,
                            ),
                            Appointment.datetime.is_(None),
                        )
                    )
                )
            )
        )
    covered = (no_reportable_period or (
        state is not None
        and coerce_date(state.period_start) <= required_start
        and coerce_date(state.period_end) >= last_reportable_date
    )) and not invalid_event_timestamps
    missing_sources = []
    if invalid_event_timestamps:
        missing_sources.append('appointments_detail')
    if not no_reportable_period and (
        state is None
        or coerce_date(state.period_start) > required_start
        or coerce_date(state.period_end) < last_reportable_date
    ):
        missing_sources.append(STAFF_SCHEDULE_SOURCE)
    return {
        'ready': covered,
        'required_start': required_start,
        'required_end': last_reportable_date,
        'covered_start': coerce_date(state.period_start) if state is not None else None,
        'covered_end': coerce_date(state.period_end) if state is not None else None,
        'missing_sources': missing_sources,
        'invalid_event_timestamps': invalid_event_timestamps,
    }


async def staff_schedule_coverage_diagnostic(
    db: AsyncSession,
    company_id: int,
    company_title: str | None = None,
    factual_at: Optional[datetime] = None,
    *,
    periods: list[tuple[date, date]],
) -> dict[str, Any] | None:
    infos = [
        await _staff_schedule_coverage_info(
            db,
            period_start,
            period_end,
            company_id,
            factual_at=factual_at,
        )
        for period_start, period_end in periods
    ]
    unavailable = [info for info in infos if not info['ready']]
    if not unavailable:
        return None
    invalid_timestamps = any(
        bool(info.get('invalid_event_timestamps'))
        for info in unavailable
    )
    required_start = min(info['required_start'] for info in unavailable)
    required_end = max(info['required_end'] for info in unavailable)
    covered_starts = [
        info['covered_start'] for info in unavailable
        if info['covered_start'] is not None
    ]
    covered_ends = [
        info['covered_end'] for info in unavailable
        if info['covered_end'] is not None
    ]
    return {
        'code': (
            'appointment_timestamp_coverage'
            if invalid_timestamps
            else 'staff_schedule_coverage'
        ),
        'severity': 'warning',
        'message': (
            'Не у всех завершенных записей есть время для сопоставления со сменой'
            if invalid_timestamps
            else 'Графики администраторов покрывают не весь выбранный период'
        ),
        'company_id': company_id,
        'company_title': company_title,
        'required_start': required_start.isoformat(),
        'required_end': required_end.isoformat(),
        'covered_start': min(covered_starts).isoformat() if covered_starts else None,
        'covered_end': max(covered_ends).isoformat() if covered_ends else None,
    }


async def admin_extra_services_by_staff(
    db: AsyncSession,
    start: date,
    end: date,
    company_id: int,
    staff_ids: list[int],
    user_id_by_staff: dict[int, Optional[int]],
    barber_staff_ids: list[int] | None = None,
    factual_at: Optional[datetime] = None,
) -> dict[int, dict[str, float]]:
    """Extra-service quantity of the visits each administrator is credited with, as `staff id → components`.

    The visits are `admin_assigned_records` — the ones the administrator's `clients` fact counts — so the shares add
    up to the branch's extra services, and `extra_services_pct` divides by those same visits.
    """
    records = await admin_assigned_records(
        db, start, end, company_id, staff_ids, user_id_by_staff, barber_staff_ids, factual_at
    )
    # Only the visits that sold an extra: the rest add nothing and are the bulk of the branch's visits.
    timeline = await group_timeline(db)
    extra_by_appointment = {
        int(row.appointment_id): float(row.qty or 0.0)
        for row in (
            await db.execute(
                select(
                    Transaction.appointment_id.label('appointment_id'),
                    func.sum(func.coalesce(Transaction.amount, 0)).label('qty'),
                )
                .select_from(Transaction)
                .join(Appointment, Appointment.id == Transaction.appointment_id)
                .join(ACTIVE_GROUP_LINK, transaction_group_on(timeline))
                .where(
                    appt_revenue_filters(start, end, company_id, factual_at=factual_at),
                    IS_EXTRA_GROUP,
                )
                .group_by(Transaction.appointment_id)
            )
        ).all()
    }
    return {
        staff_id: {
            'extra_services_qty': sum(extra_by_appointment.get(int(row.id), 0.0) for row in rows),
        }
        for staff_id, rows in records.items()
    }


async def admin_opz_events_by_created_appointments(
    db: AsyncSession,
    start: date,
    end: date,
    company_id: int,
    staff_ids: list[int],
    user_id_by_staff: dict[int, Optional[int]],
    barber_staff_ids: list[int] | None = None,
    *,
    opz_events: list[OpzEvent],
) -> dict[int, list[OpzEvent]]:
    """The OPZ events each administrator is credited with, by who was on shift when the rebooking was made."""
    if not staff_ids:
        return {}
    if barber_staff_ids:
        allowed_barbers = {int(staff_id) for staff_id in barber_staff_ids}
        opz_events = [
            event for event in opz_events
            if event.barber_staff_id in allowed_barbers
        ]
    events = [
        AdminAssignmentEvent(
            event_id=event.event_id,
            event_date=event.event_date,
            event_moment=event.create_date,
            created_user_id=event.created_user_id,
        )
        for event in opz_events
    ]
    assignments = await _admin_event_assignments(db, start, end, company_id, staff_ids, user_id_by_staff, events)
    by_staff: dict[int, list[OpzEvent]] = {int(staff_id): [] for staff_id in staff_ids}
    for event in opz_events:
        by_staff[assignments[event.event_id]].append(event)
    return by_staff


async def admin_opz_by_created_appointments(
    db: AsyncSession,
    start: date,
    end: date,
    company_id: int,
    staff_ids: list[int],
    user_id_by_staff: dict[int, Optional[int]],
    barber_staff_ids: list[int] | None = None,
    *,
    opz_events: list[OpzEvent],
) -> dict[int, int]:
    by_staff = await admin_opz_events_by_created_appointments(
        db, start, end, company_id, staff_ids, user_id_by_staff, barber_staff_ids, opz_events=opz_events
    )
    return {staff_id: len(events) for staff_id, events in by_staff.items()}


async def admin_assigned_records(
    db: AsyncSession,
    start: date,
    end: date,
    company_id: int,
    staff_ids: list[int],
    user_id_by_staff: dict[int, Optional[int]],
    barber_staff_ids: list[int] | None = None,
    factual_at: Optional[datetime] = None,
    *,
    with_first_visits: bool = False,
) -> dict[int, tuple[Any, ...]]:
    """Assign each finished appointment to at most one admin, keeping admin totals aligned with barbers.

    Returns `staff id → their appointment rows` (`id`, `date`, and `is_first_visit` — the client's first visit in the
    branch — when `with_first_visits`, which costs one more grouped query). Cached per request on every
    argument that shapes the answer: the Overview's administrator mode and the Plan/fact row it must equal ask for the
    same segment up to five times. The result is read-only, hence the tuples; a cached answer that has the first-visit
    flag also serves a caller that does not need it.
    """
    if not staff_ids:
        return {}
    cache: dict[tuple[Any, ...], tuple[bool, dict[int, tuple[Any, ...]]]] = request_cache(db, 'admin_assigned_records')
    cache_key = (
        start,
        end,
        company_id,
        tuple(sorted(int(staff_id) for staff_id in staff_ids)),
        tuple(sorted((int(staff_id), user_id) for staff_id, user_id in user_id_by_staff.items())),
        tuple(sorted(barber_staff_ids)) if barber_staff_ids else None,
        factual_at,
    )
    cached = cache.get(cache_key)
    if cached is not None and (cached[0] or not with_first_visits):
        return cached[1]

    # The visits the branch's "clients" fact counts, so a segment without barbers (no staff_id
    # clause to hide the difference) cannot hand administrators the placeholder-staffed ones.
    appointment_filters = [appt_revenue_filters(start, end, company_id, factual_at=factual_at)]
    if barber_staff_ids:
        appointment_filters.append(Appointment.staff_id.in_(barber_staff_ids))

    columns = [Appointment.id, Appointment.date, Appointment.datetime, Appointment.created_user_id]
    stmt = select(*columns)
    if with_first_visits:
        first_days, on_first_day = first_visit_join(DateRange(start, end), company_id, [company_id])
        stmt = select(*columns, first_days.c.client_id.is_not(None).label('is_first_visit')).outerjoin(
            first_days, on_first_day
        )
    appointment_rows = (
        await db.execute(
            stmt.where(*appointment_filters).order_by(
                Appointment.date.asc(), Appointment.datetime.asc(), Appointment.id.asc()
            )
        )
    ).all()
    events = [
        AdminAssignmentEvent(
            event_id=int(appointment.id),
            event_date=coerce_date(appointment.date),
            event_moment=appointment.datetime,
            created_user_id=(
                int(appointment.created_user_id)
                if appointment.created_user_id is not None
                else None
            ),
        )
        for appointment in appointment_rows
    ]
    assignments = await _admin_event_assignments(db, start, end, company_id, staff_ids, user_id_by_staff, events)
    grouped: dict[int, list[Any]] = {int(staff_id): [] for staff_id in staff_ids}
    for appointment in appointment_rows:
        grouped[assignments[int(appointment.id)]].append(appointment)
    records = {staff_id: tuple(rows) for staff_id, rows in grouped.items()}
    cache[cache_key] = (with_first_visits, records)
    return records


async def admin_clients_by_finished_appointments(
    db: AsyncSession,
    start: date,
    end: date,
    company_id: int,
    staff_ids: list[int],
    user_id_by_staff: dict[int, Optional[int]],
    barber_staff_ids: list[int] | None = None,
    factual_at: Optional[datetime] = None,
) -> dict[int, int]:
    records = await admin_assigned_records(
        db, start, end, company_id, staff_ids, user_id_by_staff, barber_staff_ids, factual_at
    )
    return {staff_id: len(rows) for staff_id, rows in records.items()}
