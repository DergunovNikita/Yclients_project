"""The role-segment pipeline: who is an administrator in which month, and the events and records each one is given.

Plan/fact rows, the "current OPZ" column of the manual-fact editor and the Overview of a selected administrator all
split a window by the months' roles and spread the same OPZ events over the same people; the editor's baseline is the
number the manual top-up is added to, so it has to be the number the Plan/fact row shows.
"""

from datetime import date, datetime, time

import pytest

import dashboard_service
from models import Appointment, Client, Company, Group, PlanMetric, Staff, StaffSchedule
from opz_events import OpzEvent
from staff_roles import BranchStaffContext, role_segments_with_events

BARBER, ADMIN_A, ADMIN_B = 1, 3, 4
USER_A, USER_B = 500, 501
JANUARY, FEBRUARY = (date(2025, 1, 1), date(2025, 1, 31)), (date(2025, 2, 1), date(2025, 2, 28))


def _visit(id, client_id, staff_id, day, *, created=None, created_by=None, attendance=1):
    return Appointment(
        id=id, company_id=1, client_id=client_id, staff_id=staff_id, date=day,
        datetime=datetime.combine(day, time(12)), attendance=attendance, create_date=created,
        created_user_id=created_by,
    )


def _rebooking(id, client_id, staff_id, anchor_day, *, by_user, hour=14):
    """A future booking made on the anchor visit's day: the OPZ event of that visit."""
    created = datetime.combine(anchor_day, time(hour))
    return _visit(
        id, client_id, staff_id, date(anchor_day.year, anchor_day.month + 1, 25), created=created,
        created_by=by_user, attendance=0,
    )


def _role(month, staff_id, category):
    return PlanMetric(
        period_start=month[0], period_end=month[1], company_id=1, staff_id=staff_id, staff_category=category,
        metric_code='clients', value=10.0, updated_at=datetime(2025, 1, 1),
    )


async def _seed_two_administrators_who_swap_roles(async_session):
    """January: A is the administrator and B a barber; February: the other way round. One more barber throughout.

    Every OPZ event is booked by the administrator of its month, so the answer is known by hand:
    Jan 10 (anchor: the barber), Jan 11 (anchor: B as a barber), Jan 12 (anchor: A himself — no administrator row
    is credited with the visits an administrator did), Feb 10 (anchor: the barber), Feb 11 (anchor: A as a barber),
    Feb 12 (anchor: B himself).
    """
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1, timezone='UTC'))
    async_session.add_all([
        Staff(id=BARBER, name='Barber', position='Барбер', company_id=1),
        Staff(id=ADMIN_A, name='Admin A', position='Администратор', company_id=1, user_id=USER_A),
        Staff(id=ADMIN_B, name='Admin B', position='Барбер', company_id=1, user_id=USER_B),
        *[Client(id=client_id, name=f'Client {client_id}', company_id=1) for client_id in range(1, 7)],
    ])
    await async_session.flush()
    async_session.add_all([
        _role(JANUARY, BARBER, 'barber'), _role(JANUARY, ADMIN_A, 'administrator'), _role(JANUARY, ADMIN_B, 'barber'),
        _role(FEBRUARY, BARBER, 'barber'), _role(FEBRUARY, ADMIN_A, 'barber'),
        _role(FEBRUARY, ADMIN_B, 'administrator'),
    ])
    async_session.add_all([
        _visit(1, 1, BARBER, date(2025, 1, 10)), _rebooking(2, 1, BARBER, date(2025, 1, 10), by_user=USER_A),
        _visit(3, 2, ADMIN_B, date(2025, 1, 11)), _rebooking(4, 2, ADMIN_B, date(2025, 1, 11), by_user=USER_A),
        _visit(5, 3, ADMIN_A, date(2025, 1, 12)), _rebooking(6, 3, ADMIN_A, date(2025, 1, 12), by_user=USER_A),
        _visit(7, 4, BARBER, date(2025, 2, 10)), _rebooking(8, 4, BARBER, date(2025, 2, 10), by_user=USER_B),
        _visit(9, 5, ADMIN_A, date(2025, 2, 11)), _rebooking(10, 5, ADMIN_A, date(2025, 2, 11), by_user=USER_A),
        _visit(11, 6, ADMIN_B, date(2025, 2, 12)), _rebooking(12, 6, ADMIN_B, date(2025, 2, 12), by_user=USER_B),
    ])
    async_session.add_all([
        StaffSchedule(staff_id=ADMIN_A, company_id=1, date=day, slot_from=time(9), slot_to=time(21))
        for day in (date(2025, 1, 10), date(2025, 1, 11), date(2025, 1, 12))
    ] + [
        StaffSchedule(staff_id=ADMIN_B, company_id=1, date=day, slot_from=time(9), slot_to=time(21))
        for day in (date(2025, 2, 10), date(2025, 2, 11), date(2025, 2, 12))
    ])
    await async_session.commit()


async def _plan_fact_facts(client, day):
    response = await client.get(
        '/dashboard/widget/plan_fact', params={'start_date': day, 'end_date': day, 'company_id': 1},
    )
    assert response.status_code == 200
    by_category: dict[str, dict[int, float]] = {}
    for group in response.json()['data']['groups']:
        if group.get('staff_id') is None:
            continue
        cells = {cell['code']: cell['fact'] for cell in group['metrics']}
        by_category.setdefault(group['category'], {})[group['staff_id']] = cells['opz_qty']
    return by_category


@pytest.mark.asyncio
async def test_editor_current_opz_equals_plan_fact_cell_across_a_role_change(async_session, client):
    """Catches the editor's baseline drifting from the administrator rows of Plan/fact when the roles change.

    The "current OPZ" column is the number a manual top-up is added to, so it must be the very `opz_qty` of the
    administrator's Plan/fact row for the same day, whichever of the people is the administrator that month; and
    every event of a barber must reach exactly one administrator, never two and never none.
    """
    await _seed_two_administrators_who_swap_roles(async_session)

    expected_by_day = {
        '2025-01-10': {ADMIN_A: 1.0}, '2025-01-11': {ADMIN_A: 1.0}, '2025-01-12': {ADMIN_A: 0.0},
        '2025-02-10': {ADMIN_B: 1.0}, '2025-02-11': {ADMIN_B: 1.0}, '2025-02-12': {ADMIN_B: 0.0},
    }
    for day, expected in expected_by_day.items():
        editor = await client.get('/dashboard/plan/opz_fact', params={'day': day, 'company_id': 1})
        assert editor.status_code == 200
        editor_values = {row['staff_id']: row['current_value'] for row in editor.json()['data']['rows']}
        facts = await _plan_fact_facts(client, day)

        assert editor_values == expected, day
        assert facts['administrator'] == editor_values, day
        assert sum(editor_values.values()) == sum(facts['barber'].values()), day


@pytest.mark.asyncio
async def test_the_editor_baseline_matches_the_branch_total_when_the_roles_change_inside_the_window(async_session):
    """Catches the role segments of the editor's baseline being cut differently from Plan/fact's.

    A window of two months with a change of roles is two segments; an administrator row is the sum over the segments
    where the person is one, so both paths must give each person the same number for the same window.
    """
    await _seed_two_administrators_who_swap_roles(async_session)
    window = (date(2025, 1, 1), date(2025, 2, 28))
    plan_start, plan_end = await dashboard_service.resolve_plan_period(async_session, *window, [1])

    baseline = await dashboard_service.admin_opz_by_staff_for_period(async_session, *window, plan_start, plan_end, 1)
    async_session.info.clear()
    plan_fact = await dashboard_service.fetch_plan_fact(async_session, *window, company_id=1)
    rows = {
        group['staff_id']: {cell['code']: cell['fact'] for cell in group['metrics']}['opz_qty']
        for group in plan_fact['groups'] if group.get('staff_id') is not None
    }

    assert baseline == {ADMIN_A: 2.0, ADMIN_B: 2.0}
    assert rows[ADMIN_A] == baseline[ADMIN_A] + 1.0  # plus the event of his own February visit as a barber
    assert rows[ADMIN_B] == baseline[ADMIN_B] + 1.0  # plus the event of his own January visit as a barber


@pytest.mark.asyncio
async def test_the_editor_baseline_adds_up_the_segments_of_an_administrator_who_stays_one(async_session):
    """Catches the editor's per-segment totals overwriting each other instead of adding up.

    A is the administrator in both months and a third person changes role in February, so the window is two segments
    that both contain A: the baseline of the manual top-up is his events of January plus those of February.
    """
    switcher = 5
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1, timezone='UTC'))
    async_session.add_all([
        Staff(id=BARBER, name='Barber', position='Барбер', company_id=1),
        Staff(id=ADMIN_A, name='Admin A', position='Администратор', company_id=1, user_id=USER_A),
        Staff(id=switcher, name='Switcher', position='Барбер', company_id=1, user_id=USER_B),
        *[Client(id=client_id, name=f'Client {client_id}', company_id=1) for client_id in (1, 2)],
    ])
    await async_session.flush()
    async_session.add_all([
        _role(JANUARY, BARBER, 'barber'), _role(JANUARY, ADMIN_A, 'administrator'), _role(JANUARY, switcher, 'barber'),
        _role(FEBRUARY, BARBER, 'barber'), _role(FEBRUARY, ADMIN_A, 'administrator'),
        _role(FEBRUARY, switcher, 'administrator'),
        _visit(1, 1, BARBER, date(2025, 1, 10)), _rebooking(2, 1, BARBER, date(2025, 1, 10), by_user=USER_A),
        _visit(3, 2, BARBER, date(2025, 2, 10)), _rebooking(4, 2, BARBER, date(2025, 2, 10), by_user=USER_A),
        *[
            StaffSchedule(staff_id=ADMIN_A, company_id=1, date=day, slot_from=time(9), slot_to=time(21))
            for day in (date(2025, 1, 10), date(2025, 2, 10))
        ],
    ])
    await async_session.commit()
    window = (date(2025, 1, 1), date(2025, 2, 28))
    plan_start, plan_end = await dashboard_service.resolve_plan_period(async_session, *window, [1])

    baseline = await dashboard_service.admin_opz_by_staff_for_period(async_session, *window, plan_start, plan_end, 1)
    async_session.info.clear()
    plan_fact = await dashboard_service.fetch_plan_fact(async_session, *window, company_id=1)
    rows = {
        group['staff_id']: {cell['code']: cell['fact'] for cell in group['metrics']}['opz_qty']
        for group in plan_fact['groups'] if group.get('staff_id') is not None and group['category'] == 'administrator'
    }

    assert baseline[ADMIN_A] == 2.0
    assert rows[ADMIN_A] == baseline[ADMIN_A]


def _event(event_id, day):
    return OpzEvent(
        event_id=event_id, company_id=1, client_id=1, create_date=datetime.combine(day, time(12)), event_date=day,
        appointment_date=day, last_visit_date=day, barber_staff_id=None, created_user_id=None, first_visit=False,
    )


def test_role_segments_are_cut_where_the_roles_change_and_every_event_lands_in_exactly_one():
    """Catches a segment losing or doubling an event at its edge, or a barber-less segment keeping an empty filter.

    Three months, one change of roles: in January both people are administrators (nobody to filter the events
    by), from February on one of them sits in the chair. The order of the ids is the order of the branch's staff,
    because the order of the answers the administrators are credited in follows it.
    """
    january, rest = (date(2025, 1, 1), date(2025, 1, 31)), (date(2025, 2, 1), date(2025, 3, 31))
    always_an_administrator = ([(january[0], rest[1])], [])
    barber_from_february = ([january], [rest])
    ctx = BranchStaffContext(
        staff_rows=[], staff_ids=[2, 1], plans_by_staff={}, categories_by_staff_id={},
        role_periods_by_staff={1: always_an_administrator, 2: barber_from_february}, user_id_by_staff={},
    )
    edge_days = [date(2025, 1, 1), january[1], rest[0], date(2025, 2, 28), date(2025, 3, 1), rest[1]]
    events = [_event(number, day) for number, day in enumerate(edge_days, start=1)]

    segments = list(role_segments_with_events(ctx, january[0], rest[1], events))

    assert [(segment.start, segment.end) for segment in segments] == [january, rest]
    assert [(segment.admin_ids, segment.barber_ids) for segment in segments] == [([2, 1], None), ([1], [2])]
    assert [[event.event_id for event in segment.events] for segment in segments] == [[1, 2], [3, 4, 5, 6]]
    assert segments[0].categories == {1: 'administrator', 2: 'administrator'}
    assert segments[1].categories == {1: 'administrator', 2: 'barber'}
