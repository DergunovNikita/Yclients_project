"""The fact link picks a membership stretch by SEGMENT of the group timeline, comparing the visit's date with constants.

`group_timeline` lists the dates at which any stretch starts or ends; they cut time into segments, a stretch covers a
whole segment or none of it, and the stretch of a visit is decided at one point of the visit's segment. These tests put
visits on both sides of every boundary of one pair that changes group twice, of a pair first assigned in the middle of
the history and of a group archived for a month, and pin the timeline itself (sentinels, cache, invalidation).
"""

from datetime import date, datetime

import pytest
from sqlalchemy import event

import dashboard_service
import kpi_group_admin
from dashboard_service import fetch_top_services
from kpi_groups import financial_group_on, group_timeline, transaction_group_on
from kpi_helpers import (
    SEEDED_AT,
    TENANT_ID,
    classified_lines,
    kpi_group_with_life,
    member_stretches,
    seed_service_lines,
)
from models import (
    KPI_HISTORY_START,
    KPI_OPEN_END,
    Appointment,
    Company,
    FinancialTransaction,
    Group,
    PortalAccount,
    Staff,
    Transaction,
)

FEB, MAR, APR, MAY, JUN = (date(2025, month, 1) for month in (2, 3, 4, 5, 6))
WAX, SPA, HAIR = 1, 2, 3
SPLIT, LATE, ARCHIVED, UNREVIEWED = 10, 11, 12, 13  # the services: regrouped twice, assigned in March, in Hair, in none


async def _seed_history(db):
    """Wax is an extra and Spa is not, both always; Hair is an extra archived for April. Service 10 sits in Wax, then
    from February in Spa, then from June in Wax again; 11 is first assigned in March (Wax); 12 is always in Hair; 13 was
    never reviewed. The boundaries are February, March, April, May and June."""
    db.add_all([Group(id=1, title='G'), PortalAccount(id=TENANT_ID, label='Tenant', created_at=SEEDED_AT)])
    await db.flush()
    db.add(Company(id=1, title='Salon', group_id=1, portal_account_id=TENANT_ID))
    await db.flush()
    db.add_all([
        kpi_group_with_life(WAX, 'wax_qty', [(KPI_HISTORY_START, KPI_OPEN_END, True, True)]),
        kpi_group_with_life(SPA, 'spa', [(KPI_HISTORY_START, KPI_OPEN_END, False, True)]),
        kpi_group_with_life(
            HAIR,
            'hair',
            [(KPI_HISTORY_START, APR, True, True), (APR, MAY, True, False), (MAY, KPI_OPEN_END, True, True)],
        ),
    ])
    await db.flush()
    db.add_all([
        *member_stretches(1, SPLIT, WAX, KPI_HISTORY_START, FEB),
        *member_stretches(1, SPLIT, SPA, FEB, JUN),
        *member_stretches(1, SPLIT, WAX, JUN, KPI_OPEN_END),
        *member_stretches(1, LATE, WAX, MAR, KPI_OPEN_END),
        *member_stretches(1, ARCHIVED, HAIR),
    ])
    await db.commit()


def _days_around(boundaries):
    """The day before, the day itself and the day after each boundary, and a day long before the first."""
    days = {date(2025, 1, 15)}
    for boundary in boundaries:
        days |= {date.fromordinal(boundary.toordinal() + shift) for shift in (-1, 0, 1)}
    return sorted(days)


def _expected(day, service_id):
    """What the owner's history says a line of the service on `day` belongs to, written out by hand."""
    if service_id == SPLIT:
        return (SPA, False) if FEB <= day < JUN else (WAX, True)
    if service_id == LATE:
        return (WAX, True) if day >= MAR else None
    if service_id == ARCHIVED:
        return None if APR <= day < MAY else (HAIR, True)
    return None


@pytest.mark.asyncio
async def test_a_line_is_classified_by_the_segment_of_its_visit_date_on_both_sides_of_every_boundary(async_session):
    """Catches an off-by-one at a boundary (the stretch that ends on the 1st still claiming it), a point taken at the
    wrong end of a segment, and a missing segment (the dates between two boundaries falling to nobody)."""
    await _seed_history(async_session)
    days = _days_around([FEB, MAR, APR, MAY, JUN])
    await seed_service_lines(async_session, days)

    assert await group_timeline(async_session) == (FEB, MAR, APR, MAY, JUN)
    assert await classified_lines(async_session) == {
        (day, service_id): _expected(day, service_id)
        for day in days
        for service_id in (SPLIT, LATE, ARCHIVED, UNREVIEWED)
    }


async def _seed_paid_lines(db):
    """Visits of the split service, one a day, each paid in full on the given day: `{visit date: paid on}`."""
    await _seed_history(db)
    db.add_all([
        Staff(id=1, name='Barber', position='Барбер', company_id=1),
        Staff(id=2, name='Admin', position='Администратор', company_id=1),
    ])
    paid_on = {
        date(2025, 1, 31): datetime(2025, 7, 5, 13),  # Wax before February, paid after June: counted
        date(2025, 2, 1): datetime(2025, 2, 1, 13),  # Spa from the very first day of its stretch: not counted
        date(2025, 5, 31): datetime(2025, 6, 2, 13),  # the last day of Spa, paid after it ended: not counted
        date(2025, 6, 1): datetime(2025, 6, 1, 13),  # the first day of the second Wax stretch: counted
    }
    for number, day in enumerate(paid_on, start=1):
        db.add(Appointment(
            id=number, company_id=1, staff_id=1, client_id=number, date=day,
            datetime=datetime(day.year, day.month, day.day, 12), attendance=1,
        ))
    await db.flush()
    for number, paid_at in enumerate(paid_on.values(), start=1):
        db.add_all([
            Transaction(
                id=number, appointment_id=number, company_id=1, service_id=SPLIT, service_title='Split', amount=1
            ),
            FinancialTransaction(
                id=number, company_id=1, record_id=number, date=paid_at, amount=100.0, sold_item_id=SPLIT,
                sold_item_type='service', master_id=1,
            ),
        ])
    await db.commit()


@pytest.mark.asyncio
async def test_a_payment_is_classified_by_the_segment_of_its_visit_not_of_the_day_it_was_paid(async_session):
    """Catches the payment path reading the payment's own date: the January visit paid in July must count as Wax's
    extra and the May 31 visit paid in June must not, whichever side of the June boundary the money arrived on."""
    await _seed_paid_lines(async_session)

    async_session.info.clear()
    paid_in_june_and_july = await dashboard_service._extra_service_revenue_by_staff(
        async_session, date(2025, 6, 1), date(2025, 7, 31), [1]
    )
    async_session.info.clear()
    paid_in_february = await dashboard_service._extra_service_revenue_by_staff(
        async_session, date(2025, 2, 1), date(2025, 2, 28), [1]
    )

    assert paid_in_june_and_july == {1: 200.0}  # the January visit (July) and the June 1 visit
    assert paid_in_february == {}  # the February 1 visit sat in Spa, which is not an extra


@pytest.mark.asyncio
async def test_the_counted_extras_of_a_window_over_a_boundary_follow_each_visits_own_segment(async_session):
    """Catches the transaction path comparing the window, not the visit: a window over the February boundary holds
    Wax's extra on the 31st and Spa's non-extra on the 1st."""
    await _seed_paid_lines(async_session)

    async_session.info.clear()
    top = await fetch_top_services(
        async_session, date(2025, 1, 31), date(2025, 2, 1), company_id=1, only_extra=True, limit=None
    )

    assert [(row['title'], row['sold']) for row in top] == [('Split', 1.0)]


# --- the timeline itself -------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_timeline_of_stretches_that_have_always_held_is_empty(async_session):
    """The state right after the migration: every stretch is [1970-01-01, 9999-01-01), so there is nothing to cut at."""
    async_session.add_all([
        Group(id=1, title='G'), PortalAccount(id=TENANT_ID, label='Tenant', created_at=SEEDED_AT),
    ])
    await async_session.flush()
    async_session.add(Company(id=1, title='Salon', group_id=1, portal_account_id=TENANT_ID))
    await async_session.flush()
    async_session.add_all([
        kpi_group_with_life(WAX, 'wax_qty', [(KPI_HISTORY_START, KPI_OPEN_END, True, True)]),
        *member_stretches(1, SPLIT, WAX),
    ])
    await async_session.commit()

    assert await group_timeline(async_session) == ()


@pytest.mark.asyncio
async def test_the_timeline_is_ascending_distinct_and_without_the_sentinels(async_session):
    """Catches a sentinel leaking in (a 1970 or 9999 segment would cut the history for nothing) and a boundary shared by
    two pairs being listed twice (a segment of no days)."""
    await _seed_history(async_session)
    async_session.add_all(member_stretches(1, 14, SPA, KPI_HISTORY_START, FEB) + member_stretches(1, 14, WAX, FEB))
    await async_session.commit()

    timeline = await group_timeline(async_session)

    assert timeline == (FEB, MAR, APR, MAY, JUN)
    assert KPI_HISTORY_START not in timeline and KPI_OPEN_END not in timeline


@pytest.mark.asyncio
async def test_the_timeline_is_read_once_per_session_and_a_group_write_in_that_session_drops_it(
    async_session, freeze_now
):
    """Catches a timeline read on every statement (a query each) and one that survives a write that adds a boundary
    (a stale timeline classifies the new months with the old stretches)."""
    await _seed_history(async_session)
    freeze_now(datetime(2025, 8, 10, 9, 0))
    sent: list[str] = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        sent.append(statement)

    engine = async_session.bind.sync_engine
    event.listen(engine, 'before_cursor_execute', capture)
    try:
        first = await group_timeline(async_session)
        second = await group_timeline(async_session)
    finally:
        event.remove(engine, 'before_cursor_execute', capture)
    assert first is second
    assert len([statement for statement in sent if 'kpi_group_services' in statement]) == 1  # the second call sent none

    await kpi_group_admin.update_groups(
        async_session, portal_account_id=TENANT_ID, actor_user_id=None, changes=[{'id': WAX, 'counts_as_extra': False}]
    )

    assert await group_timeline(async_session) == (FEB, MAR, APR, MAY, JUN, date(2025, 8, 1))


def test_a_link_clause_asks_for_the_timeline_instead_of_reading_no_history_without_it():
    """Catches a default that makes a forgotten timeline silent: a path that skips it would count every line by the
    stretch of 1970, so the call must fail instead."""
    with pytest.raises(TypeError):
        transaction_group_on()
    with pytest.raises(TypeError):
        financial_group_on()
