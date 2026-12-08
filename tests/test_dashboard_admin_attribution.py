"""Dashboard JSON API: administrator attribution: visits, OPZ events and extra services handed to administrators."""

from datetime import date, datetime, time

import pytest

import dashboard_reports
import dashboard_service
import reports_year_over_year
from dashboard_service import fetch_plan_fact
from report_helpers import REPORT_NOW_2026, _opz_appointments, _opz_client_fixtures, table_rows
from kpi_helpers import extra_service
from models import (
    Appointment,
    Client,
    Company,
    FinancialTransaction,
    GoodTransaction,
    Group,
    PlanMetric,
    PlanStaffInput,
    Staff,
    StaffSchedule,
    SyncSourceState,
    Transaction,
)


@pytest.mark.asyncio
async def test_opz_event_belongs_to_the_barber_of_its_anchor_visit(async_session):
    """The February event belongs to the barber of its anchor visit, January's to the first one."""
    async_session.add_all([
        *_opz_client_fixtures(),
        Staff(id=2, name='Second master', position='Барбер', company_id=1),
    ])
    await async_session.flush()
    appointments = _opz_appointments()
    appointments[1].staff_id = 2  # the February visit, anchor of the February event
    async_session.add_all(appointments)
    await async_session.commit()

    async def opz(staff_id, first_day, last_day):
        summary = await dashboard_service.fetch_summary(
            async_session, first_day, last_day, company_id=1, staff_id=staff_id, factual_at=REPORT_NOW_2026,
        )
        return summary['visit_metrics']

    january = (date(2025, 1, 1), date(2025, 1, 31))
    february = (date(2025, 2, 1), date(2025, 2, 28))
    assert (await opz(2, *january))['opz_qty'] == 0.0
    second_february = await opz(2, *february)
    assert (second_february['opz_qty'], second_february['opz_repeat_visit_qty']) == (1.0, 1.0)
    assert (await opz(1, *january))['opz_qty'] == 1.0
    assert (await opz(1, *february))['opz_qty'] == 0.0


@pytest.mark.asyncio
async def test_opz_ignores_a_later_same_day_visit_of_another_barber_that_is_not_factual_yet(
    async_session,
):
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Salon', group_id=1),
        Staff(id=1, name='Factual master', position='Барбер', company_id=1),
        Staff(id=2, name='Future master', position='Барбер', company_id=1),
        Client(id=1, name='Client', company_id=1),
        Appointment(
            id=1,
            company_id=1,
            staff_id=1,
            client_id=1,
            date=date(2026, 7, 31),
            datetime=datetime(2026, 7, 31, 10),
            attendance=1,
        ),
        Appointment(
            id=2,
            company_id=1,
            staff_id=1,
            client_id=1,
            date=date(2026, 8, 15),
            create_date=datetime(2026, 8, 1, 10),
            attendance=0,
        ),
        Appointment(
            id=3,
            company_id=1,
            staff_id=2,
            client_id=1,
            date=date(2026, 8, 1),
            datetime=datetime(2026, 8, 1, 18),
            attendance=1,
        ),
    ])
    await async_session.commit()

    summary = await dashboard_service.fetch_summary(
        async_session,
        date(2026, 7, 31),
        date(2026, 8, 1),
        company_id=1,
        staff_id=1,
        factual_at=datetime(2026, 8, 1, 12),
    )

    assert summary['visit_metrics']['opz_qty'] == 1.0


@pytest.mark.asyncio
async def test_admin_opz_attributes_to_creator(async_session, client):
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    async_session.add(Staff(id=1, name='Barber', position='Барбер', company_id=1))
    async_session.add(Staff(id=2, name='Admin', position='Администратор', company_id=1, user_id=500))
    async_session.add(Client(id=1, name='C', company_id=1, visits_count=1, last_visit_date=date(2025, 1, 10)))
    now = datetime(2025, 1, 1)
    await async_session.flush()

    async_session.add_all([
        Appointment(
            id=1, company_id=1, staff_id=1, client_id=1,
            date=date(2025, 1, 10),
            datetime=datetime(2025, 1, 10, 12, 0, 0),
            create_date=datetime(2025, 1, 9, 12, 0, 0),
            seance_length=3600, attendance=1, created_user_id=999,
        ),
        Appointment(
            id=2, company_id=1, staff_id=1, client_id=1,
            date=date(2025, 2, 10),
            datetime=datetime(2025, 2, 10, 12, 0, 0),
            create_date=datetime(2025, 1, 10, 18, 0, 0),
            seance_length=3600, attendance=0, created_user_id=500,
        ),
        PlanMetric(
            period_start=date(2025, 1, 1),
            period_end=date(2025, 1, 31),
            company_id=1,
            staff_id=1,
            staff_category='barber',
            metric_code='opz_qty',
            value=1.0,
            updated_at=now,
        ),
        PlanMetric(
            period_start=date(2025, 1, 1),
            period_end=date(2025, 1, 31),
            company_id=1,
            staff_id=2,
            staff_category='administrator',
            metric_code='opz_qty',
            value=1.0,
            updated_at=now,
        ),
    ])
    await async_session.commit()

    r = await client.get(
        '/dashboard/widget/plan_fact',
        params={'start_date': '2025-01-01', 'end_date': '2025-01-31', 'company_id': 1},
    )

    assert r.status_code == 200
    groups = r.json()['data']['groups']
    admin_group = next(g for g in groups if g['category'] == 'administrator')
    barber_group = next(g for g in groups if g['category'] == 'barber')
    admin_cells = {cell['code']: cell for cell in admin_group['metrics']}
    barber_cells = {cell['code']: cell for cell in barber_group['metrics']}
    assert admin_cells['opz_qty']['fact'] == 1.0
    assert barber_cells['opz_qty']['fact'] == 1.0


@pytest.mark.asyncio
async def test_admin_opz_distributes_unknown_creator_by_schedule(async_session, client):
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    async_session.add(Staff(id=1, name='Barber', position='Барбер', company_id=1))
    async_session.add(Staff(id=2, name='Admin A', position='Администратор', company_id=1, user_id=500))
    async_session.add(Staff(id=3, name='Admin B', position='Администратор', company_id=1, user_id=501))
    async_session.add(Client(id=1, name='C', company_id=1, visits_count=1, last_visit_date=date(2025, 1, 10)))
    await async_session.flush()

    async_session.add_all([
        Appointment(
            id=1, company_id=1, staff_id=1, client_id=1,
            date=date(2025, 1, 10),
            datetime=datetime(2025, 1, 10, 12, 0, 0),
            create_date=datetime(2025, 1, 9, 12, 0, 0),
            seance_length=3600, attendance=1, created_user_id=999,
        ),
        Appointment(
            id=2, company_id=1, staff_id=1, client_id=1,
            date=date(2025, 2, 10),
            datetime=datetime(2025, 2, 10, 12, 0, 0),
            create_date=datetime(2025, 1, 10, 18, 0, 0),
            seance_length=3600, attendance=0, created_user_id=999,
        ),
        StaffSchedule(staff_id=2, company_id=1, date=date(2025, 1, 10),
                      slot_from=time(10, 0), slot_to=time(14, 0)),
        StaffSchedule(staff_id=3, company_id=1, date=date(2025, 1, 10),
                      slot_from=time(14, 0), slot_to=time(22, 0)),
        PlanMetric(
            period_start=date(2025, 1, 1),
            period_end=date(2025, 1, 31),
            company_id=1,
            staff_id=1,
            staff_category='barber',
            metric_code='opz_qty',
            value=1.0,
            updated_at=datetime(2025, 1, 1),
        ),
    ])
    await async_session.commit()

    r = await client.get(
        '/dashboard/widget/plan_fact',
        params={'start_date': '2025-01-01', 'end_date': '2025-01-31', 'company_id': 1},
    )
    admin_a_response = await client.get(
        '/dashboard/widget/plan_fact',
        params={'start_date': '2025-01-01', 'end_date': '2025-01-31', 'staff_id': 2},
    )
    admin_b_response = await client.get(
        '/dashboard/widget/plan_fact',
        params={'start_date': '2025-01-01', 'end_date': '2025-01-31', 'staff_id': 3},
    )

    assert r.status_code == 200
    groups = r.json()['data']['groups']
    barber_group = next(g for g in groups if g['category'] == 'barber')
    admin_opz_by_staff = {
        group['staff_id']: next(m for m in group['metrics'] if m['code'] == 'opz_qty')['fact']
        for group in groups
        if group['category'] == 'administrator'
    }
    admin_opz_pct_by_staff = {
        group['staff_id']: next(m for m in group['metrics'] if m['code'] == 'opz_pct')['fact']
        for group in groups
        if group['category'] == 'administrator'
    }
    barber_opz = next(m for m in barber_group['metrics'] if m['code'] == 'opz_qty')['fact']
    assert barber_opz == 1.0
    assert admin_opz_by_staff == {2: 0.0, 3: 1.0}
    assert sum(admin_opz_by_staff.values()) == barber_opz

    selected_admin_a = admin_a_response.json()['data']['selected_staff_plan']
    selected_admin_b = admin_b_response.json()['data']['selected_staff_plan']
    selected_admin_a_cells = {row['code']: row for row in selected_admin_a['metrics']}
    selected_admin_b_cells = {row['code']: row for row in selected_admin_b['metrics']}
    assert selected_admin_a_cells['opz_qty']['fact'] == admin_opz_by_staff[2] == 0.0
    assert selected_admin_b_cells['opz_qty']['fact'] == admin_opz_by_staff[3] == 1.0
    assert selected_admin_a_cells['opz_pct']['fact'] == admin_opz_pct_by_staff[2]
    assert selected_admin_b_cells['opz_pct']['fact'] == admin_opz_pct_by_staff[3]


async def _admin_clients_with_two_admins_on_shift(async_session, visits, window, *, schedules):
    """Admin visit counts from Plan/fact; `visits` are (created_user_id, datetime-or-None, date) of one barber."""
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Salon', group_id=1),
        Staff(id=1, name='Barber', position='Барбер', company_id=1),
        Staff(id=2, name='Admin A', position='Администратор', company_id=1, user_id=502),
        Staff(id=3, name='Admin B', position='Администратор', company_id=1, user_id=503),
    ])
    await async_session.flush()
    async_session.add_all([
        Appointment(
            id=index, company_id=1, staff_id=1, date=visit_date, datetime=moment,
            attendance=1, created_user_id=created_user_id,
        )
        for index, (created_user_id, moment, visit_date) in enumerate(visits, start=1)
    ])
    async_session.add_all([
        StaffSchedule(staff_id=staff_id, company_id=1, date=day, slot_from=time(10), slot_to=time(22))
        for staff_id, day in schedules
    ])
    await async_session.commit()

    plan_fact = await fetch_plan_fact(
        async_session, *window, company_id=1, factual_at=datetime(2025, 2, 1)
    )
    return {
        group['staff_id']: next(cell['fact'] for cell in group['metrics'] if cell['code'] == 'clients')
        for group in plan_fact['groups']
        if group['category'] == 'administrator'
    }


@pytest.mark.asyncio
async def test_admin_event_without_time_uses_only_same_day_schedule(async_session):
    clients = await _admin_clients_with_two_admins_on_shift(
        async_session,
        [(None, None, date(2025, 1, 10))],
        (date(2025, 1, 10), date(2025, 1, 10)),
        schedules=[(2, date(2025, 1, 9)), (3, date(2025, 1, 10))],
    )

    assert clients == {2: 0.0, 3: 1.0}


@pytest.mark.asyncio
async def test_admin_double_shift_day_is_split_evenly_not_by_month_to_date(async_session):
    # 9th: admin 2 alone takes 4 online bookings (UTC 08:00-11:00 = 11:00-14:00 Moscow); 10th: ten more, both on shift.
    visits = [(None, datetime(2025, 1, 9, 8 + i % 3, i), date(2025, 1, 9)) for i in range(1, 5)]
    visits += [(None, datetime(2025, 1, 10, 8 + i % 3, i), date(2025, 1, 10)) for i in range(10)]

    clients = await _admin_clients_with_two_admins_on_shift(
        async_session,
        visits,
        (date(2025, 1, 9), date(2025, 1, 10)),
        schedules=[(2, date(2025, 1, 9)), (2, date(2025, 1, 10)), (3, date(2025, 1, 10))],
    )

    # The 10th is shared 5/5 although admin 2 already carries the 9th.
    assert clients == {2: 9.0, 3: 5.0}


@pytest.mark.asyncio
async def test_admin_double_shift_split_gives_the_creator_his_own_bookings_first(async_session):
    # Admin 3 created four of the day's bookings himself; the creator rule wins even when it unbalances the day,
    # and the online rest then goes to the other administrator.
    visits = [(503, datetime(2025, 1, 10, 8, minute), date(2025, 1, 10)) for minute in (0, 5, 10, 15)]
    visits += [(None, datetime(2025, 1, 10, 9, minute), date(2025, 1, 10)) for minute in range(2)]

    clients = await _admin_clients_with_two_admins_on_shift(
        async_session,
        visits,
        (date(2025, 1, 10), date(2025, 1, 10)),
        schedules=[(2, date(2025, 1, 10)), (3, date(2025, 1, 10))],
    )

    assert clients == {2: 2.0, 3: 4.0}


@pytest.mark.asyncio
async def test_admin_extra_services_go_to_the_one_administrator_the_visit_is_credited_to(async_session):
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(portal_account_id=1, id=1, title='Salon', group_id=1),
        Staff(id=1, name='Barber', position='Барбер', company_id=1),
        Staff(id=2, name='Admin A', position='Администратор', company_id=1),
        Staff(id=3, name='Admin B', position='Администратор', company_id=1),
        Staff(id=4, name='Admin without shift', position='Администратор', company_id=1),
        *extra_service(1, 10),
    ])
    await async_session.flush()
    async_session.add_all([
        # 10:30 Moscow: both A and B are on shift, so the visit goes to the less loaded one (A).
        Appointment(id=1, company_id=1, staff_id=1, date=date(2025, 1, 10),
                    datetime=datetime(2025, 1, 10, 7, 30), attendance=1),
        # 15:30 Moscow: only B is on shift.
        Appointment(id=2, company_id=1, staff_id=1, date=date(2025, 1, 10),
                    datetime=datetime(2025, 1, 10, 12, 30), attendance=1),
        # 23:00 Moscow: nobody is on shift, so it goes to the least loaded of all (D, who has none yet).
        Appointment(id=3, company_id=1, staff_id=1, date=date(2025, 1, 10),
                    datetime=datetime(2025, 1, 10, 20, 0), attendance=1),
        Transaction(id=1, appointment_id=1, company_id=1, service_id=10, service_title='Care', amount=2),
        Transaction(id=3, appointment_id=3, company_id=1, service_id=10, service_title='Care', amount=3),
        StaffSchedule(staff_id=2, company_id=1, date=date(2025, 1, 10), slot_from=time(10), slot_to=time(12)),
        # A duplicate upstream slot must not change who the visit goes to.
        StaffSchedule(staff_id=2, company_id=1, date=date(2025, 1, 10), slot_from=time(10), slot_to=time(12)),
        StaffSchedule(staff_id=3, company_id=1, date=date(2025, 1, 10), slot_from=time(10), slot_to=time(16)),
        SyncSourceState(
            company_id=1,
            source=dashboard_service.STAFF_SCHEDULE_SOURCE,
            period_start=date(2024, 12, 31),
            period_end=date(2025, 1, 31),
        ),
    ])
    await async_session.commit()

    result = await fetch_plan_fact(
        async_session,
        date(2025, 1, 1),
        date(2025, 1, 31),
        company_id=1,
        for_ratings=True,
    )

    branch_cells = {cell['code']: cell for cell in result['parent_group']['metrics']}
    admin_cells = {
        group['staff_id']: {cell['code']: cell for cell in group['metrics']}
        for group in result['groups']
        if group['category'] == 'administrator'
    }
    assert branch_cells['extra_services_qty']['fact'] == 5.0
    assert admin_cells[2]['extra_services_qty']['fact'] == 2.0
    assert admin_cells[2]['extra_services_pct']['fact'] == 200.0
    assert admin_cells[3]['extra_services_qty']['fact'] == 0.0
    assert admin_cells[3]['extra_services_pct']['fact'] == 0.0
    assert admin_cells[4]['extra_services_qty']['fact'] == 3.0
    assert admin_cells[4]['extra_services_pct']['fact'] == 300.0
    # Every extra service went to exactly one administrator, so the shares add up to the branch.
    assert sum(cells['extra_services_qty']['fact'] for cells in admin_cells.values()) == 5.0
    for cells in admin_cells.values():
        assert cells['extra_services_qty']['calculation_scope'] == 'administrator_records'
        assert cells['extra_services_pct']['calculation_scope'] == 'administrator_records'
    board = {row['staff_id']: row['qty'] for row in result['staff_leaderboards']['extra_services_admin']}
    assert board == {2: 2.0, 4: 3.0}


@pytest.mark.asyncio
async def test_admin_extra_services_include_early_moscow_visit_before_utc_day_rollover(async_session):
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(portal_account_id=1, 
            id=1,
            title='Salon',
            group_id=1,
            timezone='Europe/Moscow',
            reporting_start_date=date(2025, 1, 2),
        ),
        Staff(id=1, name='Barber', position='Барбер', company_id=1),
        Staff(id=2, name='Admin', position='Администратор', company_id=1),
        *extra_service(1, 10),
        StaffSchedule(
            staff_id=2,
            company_id=1,
            date=date(2025, 1, 2),
            slot_from=time(0),
            slot_to=time(2),
        ),
        SyncSourceState(
            company_id=1,
            source=dashboard_service.STAFF_SCHEDULE_SOURCE,
            period_start=date(2025, 1, 1),
            period_end=date(2025, 1, 2),
        ),
    ])
    await async_session.flush()
    async_session.add_all([
        Appointment(
            id=1,
            company_id=1,
            staff_id=1,
            date=date(2025, 1, 2),
            datetime=datetime(2025, 1, 1, 21, 15),
            attendance=1,
        ),
        Transaction(
            id=1,
            appointment_id=1,
            company_id=1,
            service_id=10,
            service_title='Care',
            amount=1,
        ),
    ])
    await async_session.commit()

    result = await fetch_plan_fact(
        async_session,
        date(2025, 1, 2),
        date(2025, 1, 2),
        company_id=1,
        factual_at=datetime(2025, 1, 1, 21, 30),
    )

    branch_cells = {cell['code']: cell for cell in result['parent_group']['metrics']}
    admin = next(group for group in result['groups'] if group['staff_id'] == 2)
    admin_cells = {cell['code']: cell for cell in admin['metrics']}
    assert branch_cells['extra_services_qty']['fact'] == 1.0
    assert admin_cells['extra_services_qty']['fact'] == 1.0


@pytest.mark.asyncio
async def test_administrator_service_scope_is_explicitly_separated_from_personal_reports(
    async_session,
    monkeypatch,
    client,
):
    factual_at = datetime(2025, 2, 1, 12)
    monkeypatch.setattr(dashboard_reports, '_report_now', lambda: factual_at)
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(portal_account_id=1, 
            id=1,
            title='Salon',
            group_id=1,
            timezone='Europe/Moscow',
            reporting_start_date=date(2025, 1, 1),
        ),
        Staff(id=1, name='Barber', position='Барбер', company_id=1),
        Staff(id=2, name='Admin', position='Администратор', company_id=1),
        *extra_service(1, 10),
        StaffSchedule(
            staff_id=2,
            company_id=1,
            date=date(2025, 1, 10),
            slot_from=time(10),
            slot_to=time(12),
        ),
        SyncSourceState(
            company_id=1,
            source=dashboard_service.STAFF_SCHEDULE_SOURCE,
            period_start=date(2024, 12, 31),
            period_end=date(2025, 1, 31),
        ),
    ])
    await async_session.flush()
    async_session.add_all([
        Appointment(
            id=1,
            company_id=1,
            staff_id=1,
            client_id=1,
            date=date(2025, 1, 10),
            datetime=datetime(2025, 1, 10, 7, 30),
            attendance=1,
        ),
        Appointment(
            id=2,
            company_id=1,
            staff_id=1,
            client_id=2,
            date=date(2025, 1, 10),
            datetime=datetime(2025, 1, 10, 12, 30),
            attendance=1,
        ),
        Transaction(
            id=1,
            appointment_id=1,
            company_id=1,
            service_id=10,
            service_title='Extra',
            amount=2,
        ),
        Transaction(
            id=2,
            appointment_id=1,
            company_id=1,
            service_id=11,
            service_title='Regular',
            amount=1,
        ),
        Transaction(
            id=3,
            appointment_id=2,
            company_id=1,
            service_id=10,
            service_title='Extra',
            amount=5,
        ),
        FinancialTransaction(
            id=1,
            company_id=1,
            master_id=1,
            record_id=1,
            sold_item_id=10,
            sold_item_type='service',
            date=datetime(2025, 1, 10, 7, 30),
            amount=200,
        ),
        FinancialTransaction(
            id=2,
            company_id=1,
            master_id=1,
            record_id=1,
            sold_item_id=11,
            sold_item_type='service',
            date=datetime(2025, 1, 10, 7, 31),
            amount=100,
        ),
        FinancialTransaction(
            id=3,
            company_id=1,
            master_id=1,
            record_id=2,
            sold_item_id=10,
            sold_item_type='service',
            date=datetime(2025, 1, 10, 12, 30),
            amount=500,
        ),
    ])
    await async_session.commit()

    summary = await dashboard_service.fetch_summary(
        async_session,
        date(2025, 1, 10),
        date(2025, 1, 10),
        company_id=1,
        staff_id=2,
        factual_at=factual_at,
    )
    service_report = await dashboard_reports.fetch_report_data(
        async_session,
        'avg_check_by_service',
        date(2025, 1, 10),
        date(2025, 1, 10),
        company_id=1,
        staff_id=2,
    )

    bundle_response = await client.get(
        '/dashboard/bundle',
        params={
            'start_date': '2025-01-10',
            'end_date': '2025-01-10',
            'company_id': 1,
            'staff_id': 2,
        },
    )

    assert summary['source_status'] == 'ready'
    assert summary['service_attribution']['mode'] == 'administrator_schedule'
    assert summary['service_attribution']['appointment_count'] == 1
    assert summary['service_attribution']['unique_client_count'] == 1
    assert summary['revenue']['extra_service_count'] == 2.0
    assert summary['revenue']['extra_service_revenue'] == 200.0
    assert summary['visit_metrics']['extra_services_per_appointment_pct'] == 200.0
    assert summary['visit_metrics']['extra_service_clients_pct'] == 100.0

    report_cards = {card['label']: card['value'] for card in service_report['cards']}
    report_extra = next(
        table for table in service_report['tables'] if table['id'] == 'extra_services'
    )
    assert service_report['source_status'] == 'ready'
    assert service_report['calculation_scope']['mode'] == 'personal'
    assert report_cards['Услуг оказано'] == 0.0
    assert report_cards['Выручка услуг'] == 0.0
    assert report_extra['rows'] == []

    assert bundle_response.status_code == 200
    bundle = bundle_response.json()['data']
    assert bundle['source_status'] == 'ready'
    assert bundle['summary']['revenue']['extra_service_count'] == 2.0
    assert {row['title'] for row in bundle['top_services']} == {'Extra', 'Regular'}
    assert bundle['extra_services'][0]['sold'] == 2


@pytest.mark.asyncio
async def test_administrator_service_scope_fails_closed_without_schedule_coverage(async_session, monkeypatch, client):
    factual_at = datetime(2025, 2, 1, 12)
    monkeypatch.setattr(dashboard_reports, '_report_now', lambda: factual_at)
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(
            id=1,
            title='Salon',
            group_id=1,
            reporting_start_date=date(2025, 1, 1),
        ),
        Staff(id=1, name='Barber', position='Барбер', company_id=1),
        Staff(id=2, name='Admin', position='Администратор', company_id=1),
        *extra_service(1, 10),
    ])
    await async_session.flush()
    async_session.add_all([
        Appointment(
            id=1,
            company_id=1,
            staff_id=1,
            date=date(2025, 1, 10),
            datetime=datetime(2025, 1, 10, 9),
            attendance=1,
        ),
        Transaction(
            id=1,
            appointment_id=1,
            company_id=1,
            service_id=10,
            service_title='Extra',
            amount=1,
        ),
    ])
    await async_session.commit()

    summary = await dashboard_service.fetch_summary(
        async_session,
        date(2025, 1, 1),
        date(2025, 1, 31),
        company_id=1,
        staff_id=2,
        factual_at=factual_at,
    )
    report = await dashboard_reports.fetch_report_data(
        async_session,
        'avg_check_by_service',
        date(2025, 1, 1),
        date(2025, 1, 31),
        company_id=1,
        staff_id=2,
    )

    bundle_response = await client.get(
        '/dashboard/bundle',
        params={
            'start_date': '2025-01-01',
            'end_date': '2025-01-31',
            'company_id': 1,
            'staff_id': 2,
        },
    )

    assert summary['source_status'] == 'partial'
    assert summary['missing_sources'] == [dashboard_service.STAFF_SCHEDULE_SOURCE]
    assert summary['revenue']['extra_service_count'] is None
    assert summary['visit_metrics']['extra_services_per_appointment_pct'] is None
    assert report['source_status'] == 'ready'
    assert report['calculation_scope']['mode'] == 'personal'
    assert report['missing_sources'] == []
    assert table_rows(report, 'services') == []
    assert table_rows(report, 'extra_services') == []
    assert bundle_response.json()['data']['source_status'] == 'partial'
    assert bundle_response.json()['data']['extra_services'] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('january_category', 'february_category', 'current_position', 'expected_qty', 'expected_fact'),
    [
        ('administrator', 'barber', 'Администратор', 7, 5),
        ('barber', 'administrator', 'Барбер', 9, 5),
    ],
)
async def test_administrator_service_scope_follows_monthly_role_transitions(
    async_session,
    january_category,
    february_category,
    current_position,
    expected_qty,
    expected_fact,
):
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(portal_account_id=1, 
            id=1,
            title='Salon',
            group_id=1,
            timezone='Europe/Moscow',
            reporting_start_date=date(2025, 1, 1),
        ),
        Staff(id=1, name='Other barber', position='Барбер', company_id=1),
        Staff(id=2, name='Role transition', position=current_position, company_id=1),
        *extra_service(1, 10),
        PlanStaffInput(
            period_start=date(2025, 1, 1),
            period_end=date(2025, 1, 31),
            company_id=1,
            staff_id=2,
            staff_category=january_category,
            updated_at=datetime(2025, 1, 1),
        ),
        PlanStaffInput(
            period_start=date(2025, 2, 1),
            period_end=date(2025, 2, 28),
            company_id=1,
            staff_id=2,
            staff_category=february_category,
            updated_at=datetime(2025, 2, 1),
        ),
        StaffSchedule(
            staff_id=2,
            company_id=1,
            date=date(2025, 1, 10),
            slot_from=time(10),
            slot_to=time(12),
        ),
        StaffSchedule(
            staff_id=2,
            company_id=1,
            date=date(2025, 2, 10),
            slot_from=time(10),
            slot_to=time(12),
        ),
        SyncSourceState(
            company_id=1,
            source=dashboard_service.STAFF_SCHEDULE_SOURCE,
            period_start=date(2024, 12, 31),
            period_end=date(2025, 2, 28),
        ),
    ])
    await async_session.flush()
    appointments = [
        (1, date(2025, 1, 10), 1, 1),
        (2, date(2025, 1, 10), 2, 2),
        (3, date(2025, 2, 10), 1, 3),
        (4, date(2025, 2, 10), 2, 4),
    ]
    for appointment_id, appointment_date, master_id, qty in appointments:
        async_session.add(Appointment(
            id=appointment_id,
            company_id=1,
            staff_id=master_id,
            date=appointment_date,
            datetime=datetime.combine(appointment_date, time(7, 30)),
            attendance=1,
        ))
        async_session.add(Transaction(
            id=appointment_id,
            appointment_id=appointment_id,
            company_id=1,
            service_id=10,
            service_title='Extra',
            amount=qty,
        ))
    await async_session.commit()

    rows = await dashboard_service.fetch_top_services(
        async_session,
        date(2025, 1, 1),
        date(2025, 2, 28),
        company_id=1,
        limit=None,
        only_extra=True,
        staff_id=2,
        factual_at=datetime(2025, 3, 1),
        use_administrator_schedule=True,
    )
    plan_fact = await fetch_plan_fact(
        async_session,
        date(2025, 1, 1),
        date(2025, 2, 28),
        company_id=1,
        factual_at=datetime(2025, 3, 1),
        for_ratings=True,
    )

    # The Overview's selected administrator still means the branch during his shifts: January's 1 + 2 (every visit
    # of his shift) plus his own February visit, or his own January visit plus all of February's.
    assert rows[0]['sold'] == expected_qty
    staff_group = next(
        group for group in plan_fact['groups']
        if group['staff_id'] == 2
    )
    cells = {cell['code']: cell for cell in staff_group['metrics']}
    # Plan/fact credits an administrator month the other visits (not the ones he did himself): 1 + his own 4, or
    # his own 2 + February's 3.
    assert cells['extra_services_qty']['fact'] == expected_fact
    boards = plan_fact['staff_leaderboards']
    admin_board = boards['extra_services_admin']
    barber_board = boards['extra_services_barber_rankings']['qty']
    leaderboard, other = (
        (admin_board, barber_board) if staff_group['category'] == 'administrator' else (barber_board, admin_board)
    )
    assert next(row for row in leaderboard if row['staff_id'] == 2)['qty'] == expected_fact
    assert all(row['staff_id'] != 2 for row in other)


@pytest.mark.asyncio
async def test_opz_uses_branch_local_date_for_year_and_role_transition(async_session):
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(
            id=1,
            title='Salon',
            group_id=1,
            timezone='Europe/Moscow',
            reporting_start_date=date(2024, 12, 1),
        ),
        Staff(id=1, name='Barber', position='Барбер', company_id=1),
        Staff(id=2, name='Role transition', position='Барбер', company_id=1),
        Client(
            id=1,
            name='Client',
            company_id=1,
            visits_count=1,
            last_visit_date=date(2024, 12, 31),
        ),
        PlanStaffInput(
            period_start=date(2024, 12, 1),
            period_end=date(2024, 12, 31),
            company_id=1,
            staff_id=2,
            staff_category='administrator',
            updated_at=datetime(2024, 12, 1),
        ),
        PlanStaffInput(
            period_start=date(2025, 1, 1),
            period_end=date(2025, 1, 31),
            company_id=1,
            staff_id=2,
            staff_category='barber',
            updated_at=datetime(2025, 1, 1),
        ),
        Appointment(
            id=1,
            company_id=1,
            staff_id=1,
            client_id=1,
            date=date(2024, 12, 31),
            datetime=datetime(2024, 12, 31, 12),
            attendance=1,
        ),
        Appointment(
            id=2,
            company_id=1,
            staff_id=1,
            client_id=1,
            date=date(2025, 1, 10),
            datetime=datetime(2025, 1, 10, 10),
            create_date=datetime(2024, 12, 31, 22, 30),
            attendance=0,
        ),
        StaffSchedule(
            staff_id=2,
            company_id=1,
            date=date(2025, 1, 1),
            slot_from=time(0),
            slot_to=time(3),
        ),
        SyncSourceState(
            company_id=1,
            source=dashboard_service.STAFF_SCHEDULE_SOURCE,
            period_start=date(2024, 11, 30),
            period_end=date(2025, 1, 31),
        ),
    ])
    await async_session.commit()

    year_facts = await reports_year_over_year.fetch_opz_year_facts(
        async_session,
        date(2024, 12, 1),
        date(2025, 1, 31),
        1,
        None,
        factual_at=datetime(2025, 2, 1),
    )
    plan_fact = await fetch_plan_fact(
        async_session,
        date(2024, 12, 1),
        date(2025, 1, 31),
        company_id=1,
        for_ratings=True,
        factual_at=datetime(2025, 2, 1),
    )

    assert year_facts['counts'] == {2025: 1.0}
    opz_by_staff = {
        group['staff_id']: next(
            cell['fact'] for cell in group['metrics']
            if cell['code'] == 'opz_qty'
        )
        for group in plan_fact['groups']
    }
    assert opz_by_staff == {1: 1.0, 2: 0.0}


@pytest.mark.asyncio
async def test_administrator_service_scope_fails_closed_without_appointment_time(
    async_session,
):
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(portal_account_id=1, 
            id=1,
            title='Salon',
            group_id=1,
            reporting_start_date=date(2025, 1, 1),
        ),
        Staff(id=1, name='Barber', position='Барбер', company_id=1),
        Staff(id=2, name='Admin', position='Администратор', company_id=1),
        Appointment(
            id=1,
            company_id=1,
            staff_id=1,
            date=date(2025, 1, 10),
            datetime=None,
            attendance=1,
        ),
        StaffSchedule(
            staff_id=2,
            company_id=1,
            date=date(2025, 1, 10),
            slot_from=time(10),
            slot_to=time(22),
        ),
        *extra_service(1, 10),
        Transaction(id=1, appointment_id=1, company_id=1, service_id=10, service_title='Care', amount=2),
        SyncSourceState(
            company_id=1,
            source=dashboard_service.STAFF_SCHEDULE_SOURCE,
            period_start=date(2024, 12, 31),
            period_end=date(2025, 1, 31),
        ),
    ])
    await async_session.commit()

    summary = await dashboard_service.fetch_summary(
        async_session,
        date(2025, 1, 1),
        date(2025, 1, 31),
        company_id=1,
        staff_id=2,
        factual_at=datetime(2025, 2, 1),
    )
    plan_fact = await fetch_plan_fact(
        async_session,
        date(2025, 1, 1),
        date(2025, 1, 31),
        company_id=1,
        factual_at=datetime(2025, 2, 1),
    )

    admin = next(group for group in plan_fact['groups'] if group['staff_id'] == 2)
    cells = {cell['code']: cell for cell in admin['metrics']}
    assert summary['source_status'] == 'partial'
    assert summary['missing_sources'] == ['appointments_detail']
    assert summary['revenue']['extra_service_count'] is None
    # Plan/fact credits the visit to the one administrator scheduled that day, so a visit without a time is not lost.
    assert cells['extra_services_qty']['fact'] == 2.0
    assert any(
        item['code'] == 'appointment_timestamp_coverage'
        for item in plan_fact['diagnostics']
    )

    # A snapshot taken before the visit's day does not see the visit, so its missing time is no gap.
    before_the_visit = await fetch_plan_fact(
        async_session,
        date(2025, 1, 1),
        date(2025, 1, 31),
        company_id=1,
        factual_at=datetime(2025, 1, 9),
    )
    assert not any(
        item['code'] == 'appointment_timestamp_coverage'
        for item in before_the_visit['diagnostics']
    )


@pytest.mark.asyncio
async def test_admin_extra_services_are_credited_without_schedule_coverage(async_session):
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(portal_account_id=1, 
            id=1,
            title='Salon',
            group_id=1,
            reporting_start_date=date(2025, 1, 1),
        ),
        Staff(id=1, name='Barber', position='Барбер', company_id=1),
        Staff(id=2, name='Admin', position='Администратор', company_id=1),
        *extra_service(1, 10),
    ])
    await async_session.flush()
    async_session.add_all([
        Appointment(id=1, company_id=1, staff_id=1, date=date(2025, 1, 10),
                    datetime=datetime(2025, 1, 10, 7, 30), attendance=1),
        Transaction(id=1, appointment_id=1, company_id=1, service_id=10, service_title='Care', amount=2),
    ])
    await async_session.commit()

    result = await fetch_plan_fact(
        async_session,
        date(2025, 1, 1),
        date(2025, 1, 31),
        company_id=1,
        for_ratings=True,
    )

    admin = next(group for group in result['groups'] if group['staff_id'] == 2)
    cells = {cell['code']: cell for cell in admin['metrics']}
    # With no schedule the visit still goes to the only administrator, like the records and OPZ do.
    assert cells['extra_services_qty']['fact'] == 2.0
    assert cells['extra_services_pct']['fact'] == 200.0
    assert result['staff_leaderboards']['extra_services_admin_rankings']['qty'][0]['qty'] == 2.0
    assert '_partial_reasons' not in result['staff_leaderboards']
    # The shortage is still reported: who was on shift decides which administrator a visit goes to.
    diagnostic = next(item for item in result['diagnostics'] if item['code'] == 'staff_schedule_coverage')
    assert diagnostic['required_start'] == '2024-12-31'
    assert diagnostic['required_end'] == '2025-01-31'
    assert diagnostic['covered_start'] is None
    assert diagnostic['covered_end'] is None


@pytest.mark.asyncio
async def test_admin_without_user_id_preserves_staff_attribution_in_batch(async_session):
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    async_session.add(Staff(id=2, name='Admin', position='Администратор', company_id=1, user_id=None))
    async_session.add(Client(id=1, name='C', company_id=1))
    await async_session.flush()

    async_session.add_all([
        Appointment(
            id=1,
            company_id=1,
            staff_id=2,
            client_id=1,
            date=date(2025, 1, 10),
            datetime=datetime(2025, 1, 10, 12, 0, 0),
            attendance=1,
        ),
        FinancialTransaction(
            id=1,
            date=datetime(2025, 1, 10, 12, 0, 0),
            amount=1000.0,
            record_id=1,
            sold_item_type='service',
            master_id=2,
            company_id=1,
        ),
        FinancialTransaction(
            id=2,
            date=datetime(2025, 1, 10, 12, 5, 0),
            amount=300.0,
            record_id=1,
            sold_item_type='goods_transaction',
            master_id=2,
            company_id=1,
        ),
    ])
    await async_session.commit()

    result = await fetch_plan_fact(
        async_session,
        date(2025, 1, 1),
        date(2025, 1, 31),
        company_id=1,
        for_ratings=True,
    )

    admin_group = next(group for group in result['groups'] if group['staff_id'] == 2)
    cells = {cell['code']: cell for cell in admin_group['metrics']}
    assert 'revenue' not in cells
    assert 'avg_check_total' not in cells
    assert cells['clients']['fact'] == 1.0


@pytest.mark.asyncio
async def test_admin_fact_keeps_personal_revenue_separate_from_responsibility_metrics(async_session, client):
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    async_session.add(Staff(id=1, name='Barber', position='Барбер', company_id=1))
    async_session.add(Staff(id=2, name='Admin', position='Администратор', company_id=1, user_id=500))
    async_session.add(Client(id=1, name='C', company_id=1))
    await async_session.flush()

    async_session.add_all([
        Appointment(
            id=1,
            company_id=1,
            staff_id=1,
            client_id=1,
            date=date(2025, 1, 10),
            datetime=datetime(2025, 1, 10, 12, 0, 0),
            create_date=datetime(2025, 1, 5, 12, 0, 0),
            seance_length=3600,
            attendance=1,
            created_user_id=500,
        ),
        FinancialTransaction(
            id=1,
            date=datetime(2025, 1, 10, 12, 0, 0),
            amount=1000.0,
            record_id=1,
            visit_id=1,
            sold_item_id=10,
            sold_item_type='service',
            master_id=1,
            company_id=1,
        ),
        # A masterless direct payment with a dangling record id was excluded by
        # the pre-batch calculation and must not inflate every administrator.
        FinancialTransaction(
            id=2,
            date=datetime(2025, 1, 10, 13, 0, 0),
            amount=900.0,
            record_id=999,
            sold_item_type='goods_transaction',
            master_id=None,
            company_id=1,
        ),
        GoodTransaction(
            id=1,
            document_id=1,
            type_id=1,
            amount=-2.0,
            cost=300.0,
            master_id=2,
            company_id=1,
            date=datetime(2025, 1, 10, 12, 0, 0),
        ),
    ])

    now = datetime(2025, 1, 1)
    for code, value in {
        'revenue': 1.0,
        'clients': 1.0,
        'cosmo_qty': 1.0,
        'cosmo_sum': 1.0,
    }.items():
        async_session.add(
            PlanMetric(
                period_start=date(2025, 1, 1),
                period_end=date(2025, 1, 31),
                company_id=1,
                staff_id=2,
                staff_category='administrator',
                metric_code=code,
                value=value,
                updated_at=now,
            )
        )
    await async_session.commit()

    r = await client.get(
        '/dashboard/widget/plan_fact',
        params={'start_date': '2025-01-01', 'end_date': '2025-01-31', 'company_id': 1},
    )

    assert r.status_code == 200
    summary = await dashboard_service.fetch_summary(
        async_session,
        date(2025, 1, 1),
        date(2025, 1, 31),
        company_id=1,
        staff_id=2,
    )
    admin_group = next(g for g in r.json()['data']['groups'] if g['category'] == 'administrator')
    admin_cells = {cell['code']: cell for cell in admin_group['metrics']}
    assert admin_cells['cosmo_sum']['calculation_scope'] == 'personal'
    assert admin_cells['clients']['calculation_scope'] == 'administrator_records'
    # No revenue / average check for an administrator; their money metric is cosmo_sum.
    assert 'revenue' not in admin_cells and 'avg_check_total' not in admin_cells
    assert summary['revenue']['total'] == 0.0
    assert admin_cells['clients']['fact'] == 1.0
    assert admin_cells['cosmo_qty']['fact'] == 2.0
    assert admin_cells['cosmo_sum']['fact'] == 300.0


@pytest.mark.asyncio
async def test_plan_fact_admin_barber_clients_check_passes_when_creators_match(async_session, client):
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    async_session.add(Staff(id=1, name='Barber', position='Барбер', company_id=1))
    async_session.add(Staff(id=2, name='Admin', position='Администратор', company_id=1, user_id=500))
    async_session.add(Client(id=1, name='C1', company_id=1))
    async_session.add(Client(id=2, name='C2', company_id=1))
    await async_session.flush()

    async_session.add_all([
        Appointment(
            id=1,
            company_id=1,
            staff_id=1,
            client_id=1,
            date=date(2025, 1, 10),
            datetime=datetime(2025, 1, 10, 12, 0, 0),
            create_date=datetime(2025, 1, 5, 12, 0, 0),
            seance_length=3600,
            attendance=1,
            created_user_id=500,
        ),
        Appointment(
            id=2,
            company_id=1,
            staff_id=1,
            client_id=2,
            date=date(2025, 1, 11),
            datetime=datetime(2025, 1, 11, 12, 0, 0),
            create_date=datetime(2025, 1, 5, 12, 0, 0),
            seance_length=3600,
            attendance=1,
            created_user_id=500,
        ),
    ])
    now = datetime(2025, 1, 1)
    async_session.add_all([
        PlanMetric(
            period_start=date(2025, 1, 1),
            period_end=date(2025, 1, 31),
            company_id=1,
            staff_id=1,
            staff_category='barber',
            metric_code='clients',
            value=2.0,
            updated_at=now,
        ),
        PlanMetric(
            period_start=date(2025, 1, 1),
            period_end=date(2025, 1, 31),
            company_id=1,
            staff_id=2,
            staff_category='administrator',
            metric_code='clients',
            value=2.0,
            updated_at=now,
        ),
        SyncSourceState(
            company_id=1,
            source=dashboard_service.STAFF_SCHEDULE_SOURCE,
            period_start=date(2024, 12, 31),
            period_end=date(2025, 1, 31),
        ),
    ])
    await async_session.commit()

    r = await client.get(
        '/dashboard/widget/plan_fact',
        params={'start_date': '2025-01-01', 'end_date': '2025-01-31', 'company_id': 1},
    )

    assert r.status_code == 200
    data = r.json()['data']
    assert data['diagnostics'] == []
    groups = data['groups']
    admin_group = next(g for g in groups if g['category'] == 'administrator')
    barber_group = next(g for g in groups if g['category'] == 'barber')
    admin_cells = {cell['code']: cell for cell in admin_group['metrics']}
    barber_cells = {cell['code']: cell for cell in barber_group['metrics']}
    assert admin_cells['clients']['fact'] == barber_cells['clients']['fact'] == 2.0


@pytest.mark.asyncio
async def test_plan_fact_admin_clients_include_visits_booked_by_an_unknown_creator(async_session, client):
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    async_session.add(Staff(id=1, name='Barber', position='Барбер', company_id=1))
    async_session.add(Staff(id=2, name='Admin', position='Администратор', company_id=1, user_id=500))
    async_session.add(Client(id=1, name='C1', company_id=1))
    async_session.add(Client(id=2, name='C2', company_id=1))
    await async_session.flush()

    async_session.add_all([
        Appointment(
            id=1,
            company_id=1,
            staff_id=1,
            client_id=1,
            date=date(2025, 1, 10),
            datetime=datetime(2025, 1, 10, 12, 0, 0),
            create_date=datetime(2025, 1, 5, 12, 0, 0),
            seance_length=3600,
            attendance=1,
            created_user_id=500,
        ),
        Appointment(
            id=2,
            company_id=1,
            staff_id=1,
            client_id=2,
            date=date(2025, 1, 11),
            datetime=datetime(2025, 1, 11, 12, 0, 0),
            create_date=datetime(2025, 1, 5, 12, 0, 0),
            seance_length=3600,
            attendance=1,
            created_user_id=999,
        ),
    ])
    async_session.add_all([
        StaffSchedule(staff_id=2, company_id=1, date=date(2025, 1, 10),
                      slot_from=time(10, 0), slot_to=time(22, 0)),
        StaffSchedule(staff_id=2, company_id=1, date=date(2025, 1, 11),
                      slot_from=time(10, 0), slot_to=time(22, 0)),
    ])
    now = datetime(2025, 1, 1)
    async_session.add_all([
        PlanMetric(
            period_start=date(2025, 1, 1),
            period_end=date(2025, 1, 31),
            company_id=1,
            staff_id=1,
            staff_category='barber',
            metric_code='clients',
            value=2.0,
            updated_at=now,
        ),
        PlanMetric(
            period_start=date(2025, 1, 1),
            period_end=date(2025, 1, 31),
            company_id=1,
            staff_id=2,
            staff_category='administrator',
            metric_code='clients',
            value=2.0,
            updated_at=now,
        ),
        SyncSourceState(
            company_id=1,
            source=dashboard_service.STAFF_SCHEDULE_SOURCE,
            period_start=date(2024, 12, 31),
            period_end=date(2025, 1, 31),
        ),
    ])
    await async_session.commit()

    r = await client.get(
        '/dashboard/widget/plan_fact',
        params={'start_date': '2025-01-01', 'end_date': '2025-01-31', 'company_id': 1},
    )

    assert r.status_code == 200
    data = r.json()['data']
    assert data['diagnostics'] == []

    groups = data['groups']
    admin_group = next(g for g in groups if g['category'] == 'administrator')
    admin_clients_cell = next(m for m in admin_group['metrics'] if m['code'] == 'clients')
    assert admin_clients_cell['fact'] == 2.0


@pytest.mark.asyncio
async def test_plan_fact_admin_clients_do_not_duplicate_overlapping_shifts(async_session, client):
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    async_session.add(Staff(id=1, name='Barber', position='Барбер', company_id=1))
    async_session.add(Staff(id=2, name='Admin A', position='Администратор', company_id=1, user_id=500))
    async_session.add(Staff(id=3, name='Admin B', position='Администратор', company_id=1, user_id=501))
    async_session.add_all([
        Client(id=1, name='C1', company_id=1),
        Client(id=2, name='C2', company_id=1),
        Client(id=3, name='C3', company_id=1),
        Client(id=4, name='C4', company_id=1),
    ])
    await async_session.flush()

    async_session.add_all([
        Appointment(
            id=1,
            company_id=1,
            staff_id=1,
            client_id=1,
            date=date(2025, 1, 10),
            datetime=datetime(2025, 1, 10, 12, 0, 0),
            create_date=datetime(2025, 1, 5, 12, 0, 0),
            seance_length=3600,
            attendance=1,
            created_user_id=999,
        ),
        Appointment(
            id=2,
            company_id=1,
            staff_id=1,
            client_id=2,
            date=date(2025, 1, 10),
            datetime=datetime(2025, 1, 10, 13, 0, 0),
            create_date=datetime(2025, 1, 5, 12, 0, 0),
            seance_length=3600,
            attendance=1,
            created_user_id=999,
        ),
        Appointment(
            id=3,
            company_id=1,
            staff_id=1,
            client_id=3,
            date=date(2025, 1, 10),
            datetime=datetime(2025, 1, 10, 14, 0, 0),
            create_date=datetime(2025, 1, 5, 12, 0, 0),
            seance_length=3600,
            attendance=2,
            created_user_id=999,
        ),
        Appointment(
            id=4,
            company_id=1,
            staff_id=1,
            client_id=4,
            date=date(2025, 1, 10),
            datetime=datetime(2025, 1, 10, 15, 0, 0),
            create_date=datetime(2025, 1, 5, 12, 0, 0),
            seance_length=3600,
            attendance=0,
            created_user_id=999,
        ),
        StaffSchedule(staff_id=2, company_id=1, date=date(2025, 1, 10),
                      slot_from=time(10, 0), slot_to=time(22, 0)),
        StaffSchedule(staff_id=3, company_id=1, date=date(2025, 1, 10),
                      slot_from=time(10, 0), slot_to=time(22, 0)),
    ])
    now = datetime(2025, 1, 1)
    async_session.add_all([
        PlanMetric(
            period_start=date(2025, 1, 1),
            period_end=date(2025, 1, 31),
            company_id=1,
            staff_id=1,
            staff_category='barber',
            metric_code='clients',
            value=1.0,
            updated_at=now,
        ),
        SyncSourceState(
            company_id=1,
            source=dashboard_service.STAFF_SCHEDULE_SOURCE,
            period_start=date(2024, 12, 31),
            period_end=date(2025, 1, 31),
        ),
    ])
    await async_session.commit()

    r = await client.get(
        '/dashboard/widget/plan_fact',
        params={'start_date': '2025-01-01', 'end_date': '2025-01-31', 'company_id': 1},
    )

    assert r.status_code == 200
    data = r.json()['data']
    assert data['diagnostics'] == []

    groups = data['groups']
    barber_clients = sum(
        next(m for m in group['metrics'] if m['code'] == 'clients')['fact']
        for group in groups
        if group['category'] == 'barber'
    )
    admin_clients_by_staff = {
        group['staff_id']: next(m for m in group['metrics'] if m['code'] == 'clients')['fact']
        for group in groups
        if group['category'] == 'administrator'
    }
    assert barber_clients == 2.0
    assert sum(admin_clients_by_staff.values()) == barber_clients
    assert admin_clients_by_staff == {2: 1.0, 3: 1.0}


@pytest.mark.asyncio
async def test_opz_period_uses_future_appointment_create_date(async_session, client):
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    async_session.add(Staff(id=1, name='Barber', position='Барбер', company_id=1))
    async_session.add_all([
        Client(id=1, name='Dec Visit', company_id=1, visits_count=1, last_visit_date=date(2024, 12, 31)),
        Client(id=2, name='Jan Visit', company_id=1, visits_count=1, last_visit_date=date(2025, 1, 31)),
        Client(id=3, name='Late Booking', company_id=1, visits_count=1, last_visit_date=date(2025, 1, 1)),
    ])
    await async_session.flush()

    async_session.add_all([
        Appointment(
            id=1,
            company_id=1,
            staff_id=1,
            client_id=1,
            date=date(2024, 12, 31),
            datetime=datetime(2024, 12, 31, 12, 0, 0),
            create_date=datetime(2024, 12, 1, 12, 0, 0),
            seance_length=3600,
            attendance=1,
        ),
        Appointment(
            id=2,
            company_id=1,
            staff_id=1,
            client_id=1,
            date=date(2025, 1, 20),
            datetime=datetime(2025, 1, 20, 12, 0, 0),
            create_date=datetime(2025, 1, 1, 10, 0, 0),
            seance_length=3600,
            attendance=0,
        ),
        Appointment(
            id=3,
            company_id=1,
            staff_id=1,
            client_id=2,
            date=date(2025, 1, 31),
            datetime=datetime(2025, 1, 31, 12, 0, 0),
            create_date=datetime(2025, 1, 1, 12, 0, 0),
            seance_length=3600,
            attendance=1,
        ),
        Appointment(
            id=4,
            company_id=1,
            staff_id=1,
            client_id=2,
            date=date(2025, 2, 20),
            datetime=datetime(2025, 2, 20, 12, 0, 0),
            create_date=datetime(2025, 2, 1, 10, 0, 0),
            seance_length=3600,
            attendance=0,
        ),
        Appointment(
            id=5,
            company_id=1,
            staff_id=1,
            client_id=3,
            date=date(2025, 1, 1),
            datetime=datetime(2025, 1, 1, 12, 0, 0),
            create_date=datetime(2024, 12, 1, 12, 0, 0),
            seance_length=3600,
            attendance=1,
        ),
        Appointment(
            id=6,
            company_id=1,
            staff_id=1,
            client_id=3,
            date=date(2025, 1, 20),
            datetime=datetime(2025, 1, 20, 12, 0, 0),
            create_date=datetime(2025, 1, 3, 10, 0, 0),
            seance_length=3600,
            attendance=0,
        ),
    ])
    await async_session.commit()

    jan = await client.get(
        '/dashboard/widget/plan_fact',
        params={'start_date': '2025-01-01', 'end_date': '2025-01-31'},
    )
    feb = await client.get(
        '/dashboard/widget/plan_fact',
        params={'start_date': '2025-02-01', 'end_date': '2025-02-28'},
    )
    jan_bundle = await client.get(
        '/dashboard/bundle',
        params={'start_date': '2025-01-01', 'end_date': '2025-01-31'},
    )

    assert jan.status_code == 200
    assert feb.status_code == 200

    jan_branch = next(group for group in jan.json()['data']['groups'] if group['scope'] == 'branch')
    feb_branch = next(group for group in feb.json()['data']['groups'] if group['scope'] == 'branch')
    jan_cells = {cell['code']: cell for cell in jan_branch['metrics']}
    feb_cells = {cell['code']: cell for cell in feb_branch['metrics']}
    assert jan_cells['opz_qty']['fact'] == 1.0
    assert feb_cells['opz_qty']['fact'] == 1.0

    bundle = jan_bundle.json()['data']
    assert bundle['summary']['visit_metrics']['opz_qty'] == 1.0
    assert bundle['summary']['visit_metrics']['opz_pct'] == 50.0
    jan_first = next(row for row in bundle['revenue_daily'] if row['date'] == '2025-01-01')
    assert jan_first['appointments'] == 1
    assert jan_first['opz_qty'] == 1
    assert jan_first['opz_pct'] == 100.0
