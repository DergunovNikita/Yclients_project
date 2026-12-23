"""One event per rebooked visit (OPZ): the anchor-visit rule, its SQL prefilter and the first-visit counts.

A lower layer of the dashboard: it reads `models` and `dashboard_filters` and nothing from `dashboard_service`, which
imports it. `fetch_opz_events` keeps the events of one branch and window in `db.info['opz_events']` for the request.
"""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, Optional
from zoneinfo import ZoneInfo

from sqlalchemy import and_, exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from dashboard_filters import (
    COMPLETED_ATTENDANCE,
    DateRange,
    DayShift,
    StaffSelection,
    appointment_factual_at_condition,
    appt_revenue_filters,
    branch_timezone,
    business_appointment_condition,
    coerce_date,
    company_scope_clause,
    company_timezone_names,
    local_event_moment,
    reporting_window_clause,
    request_cache,
    staff_in,
)
from models import Appointment


# Ids bound into the OPZ visits read; asyncpg allows 32767 parameters per statement.
OPZ_SURVIVOR_ID_LIMIT = 20000


@dataclass(frozen=True)
class OpzEvent:
    event_id: int
    company_id: int
    client_id: int
    create_date: datetime
    event_date: date
    appointment_date: date
    last_visit_date: date
    barber_staff_id: Optional[int]
    created_user_id: Optional[int]
    # The anchor visit is the client's first in the branch (`_first_visit_days`).
    first_visit: bool


def _first_visit_days(end: date, *conditions):
    """Each client's first visit day in a branch up to `end`: `(company_id, client_id, first_day)`.

    The one definition of a first visit — a visit on that day. Whole days, like the new-client
    count, so two visits on the first day are both first, and the visits that count reads
    (completed, business staff, reporting window), taken per branch and without `factual_at`:
    any earlier day is already in the past.
    OPZ events flag their anchors by it and the first-visit bases count by it. A grouped read:
    asked per visit as a NOT EXISTS, the same question cost 0.6 s for a month of a network.
    """
    return (
        select(
            Appointment.company_id,
            Appointment.client_id,
            func.min(Appointment.date).label('first_day'),
        )
        .where(
            Appointment.client_id.is_not(None),
            Appointment.date <= end,
            Appointment.attendance == COMPLETED_ATTENDANCE,
            business_appointment_condition(),
            reporting_window_clause(Appointment.company_id, Appointment.date),
            *conditions,
        )
        .group_by(Appointment.company_id, Appointment.client_id)
    )


def first_visit_join(dr: DateRange, company_id: Optional[int], allowed_company_ids: Optional[list[int]]):
    """The first-visit days of a scope and the join that keeps only `Appointment` rows on them.

    The join is on the day itself, so a caller without the history filters (business staff,
    reporting window) still cannot count an earlier visit of a service row as a first one.

    Only clients with a completed visit in `dr` are grouped: the others cannot match, and the
    history of a whole network costs more than the period's visits. The history is narrowed by client
    alone, not by (branch, client): for two branches the pair made PostgreSQL combine the branch index
    with the client one and read a branch's whole history per client. Grouping and join stay per branch.
    """
    scope = company_scope_clause(Appointment.company_id, company_id, allowed_company_ids)
    period_visit = aliased(Appointment)
    period_scope = company_scope_clause(period_visit.company_id, company_id, allowed_company_ids)
    period_clients = select(period_visit.client_id).where(
        period_visit.attendance == COMPLETED_ATTENDANCE,
        period_visit.date >= dr.start,
        period_visit.date <= dr.end,
        *([period_scope] if period_scope is not None else []),
    )
    first_days = _first_visit_days(
        dr.end,
        Appointment.client_id.in_(period_clients),
        *([scope] if scope is not None else []),
    ).subquery()
    return first_days, and_(
        first_days.c.company_id == Appointment.company_id,
        first_days.c.client_id == Appointment.client_id,
        Appointment.date == first_days.c.first_day,
    )


def _booked_within_anchor_reach(visit, booking_create_date):
    """Whether `visit` is where a booking created at `booking_create_date` could be anchored.

    The anchor is on the booking's local day or the day before, and the local day is the UTC day
    +-1 for any timezone, so [UTC day - 2, UTC day + 1] cannot miss it. The exact local-day test
    stays in Python, where the timezone lives; SQL only discards what cannot qualify.
    """
    return and_(
        visit.date >= DayShift(booking_create_date, -2),
        visit.date <= DayShift(booking_create_date, 1),
    )


def _visit_order_key(visit: Any) -> tuple[date, datetime, int]:
    """Which of a client's visits is the later one. Same order the OPZ anchor is picked by."""
    visit_date = coerce_date(visit.date)
    return (
        visit_date,
        visit.datetime or datetime.combine(visit_date, time.min),
        int(visit.id or 0),
    )


def local_midnight_utc(day: date, timezone: ZoneInfo) -> datetime:
    """The naive UTC instant `day` starts at in `timezone`: how `Appointment.create_date` is stored."""
    return datetime.combine(day, time.min, tzinfo=timezone).astimezone(UTC).replace(tzinfo=None)


def match_opz_events(
    candidates: list[Any],
    visits: list[Any],
    timezone: ZoneInfo,
    start: date,
) -> list[OpzEvent]:
    """The bookings among `candidates` that are rebooking events, one per anchor visit, as of `start`.

    `candidates` must arrive in booking order (`create_date`, `id`): the first booking of an anchor
    wins, and this function does not sort. `first_visit` is left unset (`False`) for the caller.
    """
    visits_by_client: dict[tuple[int, int], list[Any]] = {}
    for visit in visits:
        visits_by_client.setdefault((visit.company_id, visit.client_id), []).append(visit)
    # Each client's visits, ordered once by the very key the search below wants its maximum
    # on, with the dates alongside for the bisect. Scanning and re-maximising the list per
    # booking cost 1.6M comparisons over the full history; the order makes the answer the
    # entry just before the first visit later than the booking day.
    visit_index: dict[tuple[int, int], tuple[list[date], list[Any]]] = {}
    for client_key, client_visits in visits_by_client.items():
        client_visits.sort(key=_visit_order_key)
        visit_index[client_key] = (
            [coerce_date(visit.date) for visit in client_visits],
            client_visits,
        )

    events: list[OpzEvent] = []
    rebooked_visit_ids: set[int] = set()
    for candidate in candidates:
        local_create_moment = local_event_moment(candidate.create_date, timezone)
        if local_create_moment is None:
            continue
        create_day = local_create_moment.date()
        visit_dates, ordered_visits = visit_index.get(
            (candidate.company_id, candidate.client_id),
            ([], []),
        )
        position = bisect_right(visit_dates, create_day)
        if not position:
            continue
        last_visit = ordered_visits[position - 1]
        last_visit_date = visit_dates[position - 1]
        if candidate.date <= last_visit_date:
            continue
        if create_day not in {last_visit_date, last_visit_date + timedelta(days=1)}:
            continue
        if last_visit.id in rebooked_visit_ids:
            continue
        # Before the period check: a booking of the eve of the period already took its anchor, so the
        # next booking of that anchor, inside the period, is not a second event of the same visit.
        rebooked_visit_ids.add(last_visit.id)
        if create_day < start:
            continue
        events.append(
            OpzEvent(
                event_id=int(candidate.id),
                company_id=int(candidate.company_id),
                client_id=int(candidate.client_id),
                create_date=candidate.create_date,
                event_date=create_day,
                appointment_date=coerce_date(candidate.date),
                last_visit_date=last_visit_date,
                barber_staff_id=int(last_visit.staff_id) if last_visit.staff_id is not None else None,
                created_user_id=(
                    int(candidate.created_user_id)
                    if candidate.created_user_id is not None
                    else None
                ),
                first_visit=False,  # the caller knows the events' clients
            )
        )
    return events


async def fetch_opz_events(
    db: AsyncSession,
    start: date,
    end: date,
    company_id: int,
    *,
    factual_at: Optional[datetime] = None,
) -> list[OpzEvent]:
    """Rebooking events made in [start, end], one per anchor visit.

    The unit is the visit, like the completed visits OPZ % divides by: a client rebooked after
    each of two visits is two events, and a visit rebooked twice is one, its first booking. So
    the count of a window is the sum of the counts of its parts.
    """
    timezone = branch_timezone((await company_timezone_names(db, [company_id])).get(company_id))
    # One summary asks for the same branch and period from a dozen places — per metric, per
    # branch row, and again for the baseline. Measured on the full history, 66 calls covered
    # 12 distinct scopes. Callers only read the list or filter it into a new one, and OpzEvent
    # is frozen, so the same list is safe to hand out.
    cache: dict[tuple[Any, ...], list[OpzEvent]] = request_cache(db, 'opz_events')
    cache_key = (
        int(company_id),
        start,
        end,
        factual_at,
        timezone.key,
    )
    cached = cache.get(cache_key)
    if cached is not None:
        return cached
    # Bookings of the day before the period are read only to learn which anchors they already
    # rebooked: an anchor is on the booking's day or the day before, so one day is enough, and
    # without it a visit on the eve of the period would count once in each of two adjacent periods.
    # Not at the very start of the calendar, where the day before (and its zone shift) would overflow.
    reach_start = start - timedelta(days=1) if start > date.min + timedelta(days=3) else start
    create_start = local_midnight_utc(reach_start, timezone)
    create_end = local_midnight_utc(end + timedelta(days=1), timezone)
    candidate_filters = [
        Appointment.company_id == company_id,
        Appointment.client_id.is_not(None),
        Appointment.date.is_not(None),
        Appointment.create_date.is_not(None),
        Appointment.create_date >= create_start,
        Appointment.create_date < create_end,
    ]
    if factual_at is not None:
        candidate_filters.append(Appointment.create_date <= factual_at)
    # Almost every appointment is a candidate, but only a few percent have a completed visit of
    # the same client shortly before them, and without one there is no anchor. The probe must
    # stay a superset of the exact rule: it asks for a visit dated before the booking's own
    # `date`, which the exact rule demands of the anchor too, and leaves out the reporting
    # window and factual_at, which the visits read applies in full. The order is part of the rule too:
    # `match_opz_events` does not sort, and the first booking of an anchor is the event.
    prior_visit = aliased(Appointment)
    has_prior_visit = exists(
        select(1).where(
            prior_visit.company_id == Appointment.company_id,
            prior_visit.client_id == Appointment.client_id,
            prior_visit.attendance == COMPLETED_ATTENDANCE,
            prior_visit.date < Appointment.date,
            prior_visit.date >= reach_start - timedelta(days=1),
            prior_visit.date <= end,
            _booked_within_anchor_reach(prior_visit, Appointment.create_date),
        )
    )
    candidates_stmt = (
        select(
            Appointment.id,
            Appointment.company_id,
            Appointment.client_id,
            Appointment.date,
            Appointment.create_date,
            Appointment.created_user_id,
        )
        .where(*candidate_filters, has_prior_visit)
        .order_by(Appointment.create_date.asc(), Appointment.id.asc())
    )
    candidates = (await db.execute(candidates_stmt)).all()
    if not candidates:
        cache[cache_key] = []
        return []

    visit_filters = [
        Appointment.company_id == company_id,
        Appointment.attendance == COMPLETED_ATTENDANCE,
        Appointment.date.is_not(None),
        Appointment.date <= end,
        # An event is only counted when the booking was made on the anchor visit's day or
        # the morning after, and a booking's local day is inside the read window — so an anchor
        # is never older than the day before it starts. Earlier visits can only be rejected
        # further down, and dropping them here keeps a month from reading a client's whole
        # history. They cannot change which visit anchors either: they are all older than
        # every visit that survives, so they only ever win when nothing else is left, and
        # that case is rejected by the same day rule.
        Appointment.date >= reach_start - timedelta(days=1),
        # Anchoring a rebooking on a visit the branch does not report would count an
        # OPZ event whose denominator visit is excluded, inflating opz_pct. Cutting the
        # anchor is enough: a rebooking made before the reporting start can only anchor
        # on an earlier visit, which this same clause already removes.
        reporting_window_clause(Appointment.company_id, Appointment.date),
    ]
    if len(candidates) <= OPZ_SURVIVOR_ID_LIMIT:
        # Reading the survivors' whole history cost more than finding them, so only visits within
        # reach of a surviving candidate are read. The ids are bound one parameter each (asyncpg
        # allows 32767; the largest branch has ~3k over its full history), and past the limit
        # the narrowing is skipped: the Python rule rejects the extra visits anyway.
        survivor = aliased(Appointment)
        visit_filters.append(
            exists(
                select(1).where(
                    survivor.id.in_([candidate.id for candidate in candidates]),
                    survivor.client_id == Appointment.client_id,
                    _booked_within_anchor_reach(Appointment, survivor.create_date),
                )
            )
        )
    if factual_at is not None:
        visit_filters.append(appointment_factual_at_condition(factual_at))
    visits_stmt = (
        select(
            Appointment.company_id,
            Appointment.client_id,
            Appointment.staff_id,
            Appointment.date,
            Appointment.datetime,
            Appointment.id,
        )
        .where(*visit_filters)
    )
    visits = (await db.execute(visits_stmt)).all()
    events = match_opz_events(candidates, visits, timezone, start)

    if events:
        # Only the events' own clients: most candidates never qualify.
        history_filters = [Appointment.company_id == company_id]
        if len(events) <= OPZ_SURVIVOR_ID_LIMIT:
            history_filters.append(Appointment.client_id.in_({event.client_id for event in events}))
        first_visit_days: dict[int, date] = {
            int(row.client_id): coerce_date(row.first_day)
            for row in await db.execute(_first_visit_days(end, *history_filters))
        }
        events = [
            replace(event, first_visit=event.last_visit_date <= first_visit_days.get(event.client_id, date.max))
            for event in events
        ]
    cache[cache_key] = events
    return events


async def scope_opz_events(
    db: AsyncSession,
    start: date,
    end: date,
    company_ids: list[int],
    staff_id: Optional[StaffSelection],
    factual_at: Optional[datetime],
) -> list[tuple[int, OpzEvent]]:
    """`(company_id, event)` of the scope's calculated OPZ; a staff selection keeps events of its barbers' visits."""
    # One query for the whole scope: `fetch_opz_events` would otherwise look the zone up per branch.
    await company_timezone_names(db, company_ids)
    scoped: list[tuple[int, OpzEvent]] = []
    for item_company_id in company_ids:
        for event in await fetch_opz_events(db, start, end, item_company_id, factual_at=factual_at):
            if staff_id is None or staff_in(staff_id, event.barber_staff_id):
                scoped.append((item_company_id, event))
    return scoped


async def first_visit_count(
    db: AsyncSession,
    dr: DateRange,
    company_id: Optional[int],
    staff_id: Optional[StaffSelection],
    allowed_company_ids: Optional[list[int]],
    factual_at: Optional[datetime],
) -> int:
    """Completed visits of the period that were their client's first in the branch.

    A subset of `_completed_visit_counts`, so the rest of those visits are repeat ones.
    """
    first_days, on_first_day = first_visit_join(dr, company_id, allowed_company_ids)
    count = (
        await db.execute(
            select(func.count(func.distinct(Appointment.id)))
            .select_from(Appointment)
            .join(first_days, on_first_day)
            .where(
                appt_revenue_filters(
                    dr.start,
                    dr.end,
                    company_id,
                    staff_id,
                    allowed_company_ids=allowed_company_ids,
                    factual_at=factual_at,
                )
            )
        )
    ).scalar_one()
    return int(count or 0)
