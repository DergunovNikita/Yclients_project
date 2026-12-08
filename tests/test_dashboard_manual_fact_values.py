"""Dashboard JSON API: what manual facts (reviews, extra OPZ) do to report numbers: sums, deltas, window, filter."""

from calendar import monthrange
from datetime import date, datetime

import pytest
from sqlalchemy import select

import reports_year_over_year
from report_helpers import get_summary
from models import Appointment, Client, Company, Group, ManualFactMetric, PlanMetric, Staff


@pytest.mark.asyncio
async def test_manual_review_facts_feed_plan_fact_for_administrators(async_session, client):
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    async_session.add(Staff(id=1, name='Barber', position='Барбер', company_id=1, fired=0))
    async_session.add(Staff(id=2, name='Admin', position='Администратор', company_id=1, fired=0, user_id=500))
    now = datetime(2025, 1, 1, 0, 0, 0)
    async_session.add_all([
        PlanMetric(
            period_start=date(2025, 1, 1),
            period_end=date(2025, 1, 31),
            company_id=1,
            metric_code='reviews_qty',
            value=10.0,
            updated_at=now,
        ),
        PlanMetric(
            period_start=date(2025, 1, 1),
            period_end=date(2025, 1, 31),
            company_id=1,
            staff_id=2,
            staff_category='administrator',
            metric_code='reviews_qty',
            value=10.0,
            updated_at=now,
        ),
    ])
    await async_session.commit()

    save_response = await client.post(
        '/dashboard/plan/reviews_fact',
        json={
            'day': '2025-01-10',
            'company_id': 1,
            'items': [{'company_id': 1, 'staff_id': 2, 'value': 7}],
        },
    )
    editor_response = await client.get(
        '/dashboard/plan/reviews_fact',
        params={'day': '2025-01-10', 'company_id': 1},
    )
    plan_response = await client.get(
        '/dashboard/widget/plan_fact',
        params={'start_date': '2025-01-01', 'end_date': '2025-01-31', 'company_id': 1},
    )
    network_response = await client.get(
        '/dashboard/widget/plan_fact',
        params={'start_date': '2025-01-01', 'end_date': '2025-01-31'},
    )
    mid_month_response = await client.get(
        '/dashboard/widget/plan_fact',
        params={'start_date': '2025-01-10', 'end_date': '2025-01-10', 'company_id': 1},
    )
    other_days_response = await client.get(
        '/dashboard/widget/plan_fact',
        params={'start_date': '2025-01-11', 'end_date': '2025-01-11', 'company_id': 1},
    )

    assert save_response.status_code == 200
    assert editor_response.status_code == 200
    editor_rows = editor_response.json()['data']['rows']
    assert [(row['staff_id'], row['value']) for row in editor_rows] == [(2, 7.0)]

    saved_rows = (
        await async_session.execute(
                select(ManualFactMetric).where(
                    ManualFactMetric.period_start == date(2025, 1, 10),
                    ManualFactMetric.period_end == date(2025, 1, 10),
                ManualFactMetric.company_id == 1,
                ManualFactMetric.staff_id == 2,
                ManualFactMetric.metric_code == 'reviews_qty',
            )
        )
    ).scalars().all()
    assert len(saved_rows) == 1
    assert saved_rows[0].value == 7.0

    assert plan_response.status_code == 200
    plan_data = plan_response.json()['data']
    parent_cells = {cell['code']: cell for cell in plan_data['parent_group']['metrics']}
    assert parent_cells['reviews_qty']['plan'] == 10.0
    assert parent_cells['reviews_qty']['fact'] == 7.0

    admin_group = next(group for group in plan_data['groups'] if group['category'] == 'administrator')
    admin_cells = {cell['code']: cell for cell in admin_group['metrics']}
    assert admin_cells['reviews_qty']['plan'] == 10.0
    assert admin_cells['reviews_qty']['fact'] == 7.0
    assert admin_cells['reviews_qty']['completion_pct'] == 70.0

    assert network_response.status_code == 200
    network_groups = network_response.json()['data']['groups']
    network_cells = {cell['code']: cell for cell in network_groups[0]['metrics']}
    branch_cells = {cell['code']: cell for cell in network_groups[1]['metrics']}
    assert network_cells['reviews_qty']['fact'] == 7.0
    assert branch_cells['reviews_qty']['fact'] == 7.0

    # The value belongs to its day: a window holding that day counts it, a window without it does not.
    assert mid_month_response.status_code == 200
    mid_month_parent = {cell['code']: cell for cell in mid_month_response.json()['data']['parent_group']['metrics']}
    assert mid_month_parent['reviews_qty']['fact'] == 7.0
    assert other_days_response.status_code == 200
    other_days = other_days_response.json()['data']
    other_days_parent = {cell['code']: cell for cell in other_days['parent_group']['metrics']}
    other_days_admin = next(group for group in other_days['groups'] if group['category'] == 'administrator')
    assert other_days_parent['reviews_qty']['fact'] == 0.0
    assert {cell['code']: cell for cell in other_days_admin['metrics']}['reviews_qty']['fact'] == 0.0


@pytest.mark.asyncio
async def test_manual_opz_facts_add_to_calculated_opz(async_session, client):
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    async_session.add_all([
        Staff(id=1, name='Barber', position='Барбер', company_id=1, fired=0),
        Staff(id=2, name='Admin', position='Администратор', company_id=1, fired=0, user_id=500),
        Client(id=1, name='Returning client', company_id=1),
    ])
    await async_session.flush()
    async_session.add_all([
        Appointment(
            id=1,
            company_id=1,
            staff_id=1,
            client_id=1,
            date=date(2025, 1, 10),
            datetime=datetime(2025, 1, 10, 10),
            attendance=1,
        ),
        # Booked on the way out — one calculated OPZ, created by the administrator.
        Appointment(
            id=2,
            company_id=1,
            staff_id=1,
            client_id=1,
            date=date(2025, 2, 1),
            create_date=datetime(2025, 1, 10, 12),
            created_user_id=500,
            attendance=0,
        ),
    ])
    now = datetime(2025, 1, 1, 0, 0, 0)
    async_session.add_all([
        PlanMetric(
            period_start=date(2025, 1, 1),
            period_end=date(2025, 1, 31),
            company_id=1,
            metric_code='opz_qty',
            value=10.0,
            updated_at=now,
        ),
        PlanMetric(
            period_start=date(2025, 1, 1),
            period_end=date(2025, 1, 31),
            company_id=1,
            staff_id=2,
            staff_category='administrator',
            metric_code='opz_qty',
            value=10.0,
            updated_at=now,
        ),
    ])
    await async_session.commit()

    baseline_plan = await client.get(
        '/dashboard/widget/plan_fact',
        params={'start_date': '2025-01-01', 'end_date': '2025-01-31', 'company_id': 1},
    )
    baseline_editor = await client.get(
        '/dashboard/plan/opz_fact',
        params={'day': '2025-01-10', 'company_id': 1},
    )
    save_response = await client.post(
        '/dashboard/plan/opz_fact',
        json={
            'day': '2025-01-10',
            'company_id': 1,
            'items': [{'company_id': 1, 'staff_id': 2, 'value': 3}],
        },
    )
    editor_response = await client.get(
        '/dashboard/plan/opz_fact',
        params={'day': '2025-01-10', 'company_id': 1},
    )
    plan_response = await client.get(
        '/dashboard/widget/plan_fact',
        params={'start_date': '2025-01-01', 'end_date': '2025-01-31', 'company_id': 1},
    )
    network_response = await client.get(
        '/dashboard/widget/plan_fact',
        params={'start_date': '2025-01-01', 'end_date': '2025-01-31'},
    )
    summary_response = await get_summary(
        client,
        params={'start_date': '2025-01-01', 'end_date': '2025-01-31', 'company_id': 1},
    )
    after_day_response = await client.get(
        '/dashboard/widget/plan_fact',
        params={'start_date': '2025-01-11', 'end_date': '2025-01-13', 'company_id': 1},
    )
    after_day_summary = await get_summary(
        client,
        params={'start_date': '2025-01-11', 'end_date': '2025-01-13', 'company_id': 1},
    )

    # Without a manual value the editor and Plan/fact show the calculated OPZ alone. The manual
    # cell comes back empty, not zero — nothing entered is not a value.
    assert baseline_editor.status_code == 200
    baseline_rows = baseline_editor.json()['data']['rows']
    assert [(row['staff_id'], row['current_value'], row['value'], row['total_value']) for row in baseline_rows] == [
        (2, 1.0, None, 1.0)
    ]
    baseline_cells = {
        cell['code']: cell
        for cell in baseline_plan.json()['data']['parent_group']['metrics']
    }
    assert baseline_cells['opz_qty']['fact'] == 1.0

    assert save_response.status_code == 200
    assert editor_response.status_code == 200
    editor_data = editor_response.json()['data']
    assert [
        (row['staff_id'], row['current_value'], row['value'], row['total_value']) for row in editor_data['rows']
    ] == [(2, 1.0, 3.0, 4.0)]
    assert editor_data['current_total'] == 1.0
    assert editor_data['manual_total'] == 3.0
    # `total_value` keeps the meaning it has for the reviews editor — the manual sum — and
    # the combined number this editor renders has its own field.
    assert editor_data['total_value'] == 3.0
    assert editor_data['combined_total'] == 4.0

    saved_rows = (
        await async_session.execute(
            select(ManualFactMetric).where(
                ManualFactMetric.period_start == date(2025, 1, 10),
                ManualFactMetric.period_end == date(2025, 1, 10),
                ManualFactMetric.company_id == 1,
                ManualFactMetric.staff_id == 2,
                ManualFactMetric.metric_code == 'opz_qty',
            )
        )
    ).scalars().all()
    assert [row.value for row in saved_rows] == [3.0]

    assert plan_response.status_code == 200
    plan_data = plan_response.json()['data']
    branch_cells = {cell['code']: cell for cell in plan_data['parent_group']['metrics']}
    assert branch_cells['opz_qty']['fact'] == 4.0
    # The percentage has to follow the summed numerator, not the calculated part alone.
    branch_clients = branch_cells['clients']['fact']
    assert branch_clients == 1.0
    assert branch_cells['opz_pct']['fact'] == pytest.approx(400.0)

    admin_group = next(group for group in plan_data['groups'] if group['category'] == 'administrator')
    admin_cells = {cell['code']: cell for cell in admin_group['metrics']}
    assert admin_cells['opz_qty']['fact'] == 4.0
    assert admin_cells['opz_qty']['completion_pct'] == 40.0

    assert network_response.status_code == 200
    network_groups = network_response.json()['data']['groups']
    network_cells = {cell['code']: cell for cell in network_groups[0]['metrics']}
    assert network_cells['opz_qty']['fact'] == 4.0

    assert summary_response.status_code == 200
    summary_data = summary_response.json()['data']
    assert summary_data['visit_metrics']['opz_qty'] == 4.0
    # The overview derives its own percentage, so the summed numerator has to reach it too.
    assert summary_data['revenue']['appointments'] == 1
    assert summary_data['visit_metrics']['opz_pct'] == pytest.approx(400.0)

    # The top-up belongs to its day: a window that does not hold the day counts neither it nor the event.
    assert after_day_response.status_code == 200
    after_day_cells = {
        cell['code']: cell
        for cell in after_day_response.json()['data']['parent_group']['metrics']
    }
    assert after_day_cells['opz_qty']['fact'] == 0.0
    assert after_day_summary.json()['data']['visit_metrics']['opz_qty'] == 0.0


@pytest.mark.asyncio
async def test_manual_opz_facts_cleared_value_restores_calculated_fact(async_session, client):
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    async_session.add_all([
        Staff(id=1, name='Barber', position='Барбер', company_id=1, fired=0),
        Staff(id=2, name='Admin', position='Администратор', company_id=1, fired=0, user_id=500),
        Client(id=1, name='Returning client', company_id=1),
    ])
    await async_session.flush()
    async_session.add_all([
        Appointment(
            id=1,
            company_id=1,
            staff_id=1,
            client_id=1,
            date=date(2025, 1, 10),
            datetime=datetime(2025, 1, 10, 10),
            attendance=1,
        ),
        Appointment(
            id=2,
            company_id=1,
            staff_id=1,
            client_id=1,
            date=date(2025, 2, 1),
            create_date=datetime(2025, 1, 10, 12),
            created_user_id=500,
            attendance=0,
        ),
        ManualFactMetric(
            period_start=date(2025, 1, 10),
            period_end=date(2025, 1, 10),
            company_id=1,
            staff_id=2,
            metric_code='opz_qty',
            value=5.0,
            updated_at=datetime(2025, 1, 20, 10, 0, 0),
        ),
    ])
    await async_session.commit()

    negative_response = await client.post(
        '/dashboard/plan/opz_fact',
        json={
            'day': '2025-01-10',
            'company_id': 1,
            'items': [{'company_id': 1, 'staff_id': 2, 'value': -1}],
        },
    )
    invalid_day_response = await client.get(
        '/dashboard/plan/opz_fact',
        params={'day': '2025-01', 'company_id': 1},
    )
    # A non-finite number passes `value < 0`, so it needs its own guard to stay a 400.
    not_a_number_response = await client.post(
        '/dashboard/plan/opz_fact',
        content='{"day": "2025-01-10", "company_id": 1, "items": '
                '[{"company_id": 1, "staff_id": 2, "value": NaN}]}',
        headers={'Content-Type': 'application/json'},
    )
    cleared_response = await client.post(
        '/dashboard/plan/opz_fact',
        json={
            'day': '2025-01-10',
            'company_id': 1,
            'items': [{'company_id': 1, 'staff_id': 2, 'value': None, 'previous_value': 5}],
        },
    )
    summary_response = await get_summary(
        client,
        params={'start_date': '2025-01-01', 'end_date': '2025-01-31', 'company_id': 1},
    )

    assert negative_response.status_code == 400
    assert invalid_day_response.status_code == 400
    assert not_a_number_response.status_code == 400
    assert cleared_response.status_code == 200
    cleared_row = cleared_response.json()['data']['rows'][0]
    # Cleared means the row is gone, so the cell is empty again — as if nothing was ever typed.
    assert (cleared_row['current_value'], cleared_row['value'], cleared_row['total_value']) == (1.0, None, 1.0)
    assert summary_response.json()['data']['visit_metrics']['opz_qty'] == 1.0

    remaining = (
        await async_session.execute(
            select(ManualFactMetric).where(ManualFactMetric.metric_code == 'opz_qty')
        )
    ).scalars().all()
    assert remaining == []


@pytest.mark.asyncio
async def test_manual_opz_facts_reach_year_facts(async_session):
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    async_session.add_all([
        Staff(id=2, name='Admin', position='Администратор', company_id=1, fired=0, user_id=500),
        ManualFactMetric(
            period_start=date(2025, 3, 1),
            period_end=date(2025, 3, 31),
            company_id=1,
            staff_id=2,
            metric_code='opz_qty',
            value=4.0,
            updated_at=datetime(2025, 4, 1, 10, 0, 0),
        ),
        ManualFactMetric(
            period_start=date(2024, 3, 1),
            period_end=date(2024, 3, 31),
            company_id=1,
            staff_id=2,
            metric_code='opz_qty',
            value=2.0,
            updated_at=datetime(2024, 4, 1, 10, 0, 0),
        ),
    ])
    await async_session.commit()

    facts = await reports_year_over_year.fetch_opz_year_facts(
        async_session,
        date(2024, 1, 1),
        date(2025, 12, 31),
        1,
        None,
    )
    assert facts['counts'] == {2024: 2.0, 2025: 4.0}


@pytest.mark.asyncio
async def test_manual_opz_facts_can_filter_by_staff(async_session, client):
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    async_session.add_all([
        Staff(id=2, name='Admin one', position='Администратор', company_id=1, fired=0),
        Staff(id=3, name='Admin two', position='Администратор', company_id=1, fired=0),
        ManualFactMetric(
            period_start=date(2025, 1, 10),
            period_end=date(2025, 1, 10),
            company_id=1,
            staff_id=3,
            metric_code='opz_qty',
            value=2.0,
            updated_at=datetime(2025, 1, 20, 10, 0, 0),
        ),
    ])
    await async_session.commit()

    all_staff = await client.get(
        '/dashboard/plan/opz_fact',
        params={'day': '2025-01-10', 'company_id': 1},
    )
    single_staff = await client.get(
        '/dashboard/plan/opz_fact',
        params={'day': '2025-01-10', 'company_id': 1, 'staff_id': 3},
    )
    foreign_staff_save = await client.post(
        '/dashboard/plan/opz_fact',
        json={
            'day': '2025-01-10',
            'company_id': 1,
            'staff_id': 3,
            'items': [{'company_id': 1, 'staff_id': 2, 'value': 1}],
        },
    )

    assert {row['staff_id'] for row in all_staff.json()['data']['rows']} == {2, 3}
    filtered = single_staff.json()['data']
    assert [(row['staff_id'], row['value']) for row in filtered['rows']] == [(3, 2.0)]
    assert filtered['manual_total'] == 2.0
    # A row outside the selected staff member must not slip through the payload.
    assert foreign_staff_save.status_code == 400


@pytest.mark.asyncio
async def test_manual_opz_overview_sums_values_across_branches(async_session, client):
    async_session.add(Group(id=1, title='G1'))
    async_session.add_all([
        Company(id=1, title='Salon one', group_id=1),
        Company(id=2, title='Salon two', group_id=1),
        Company(id=3, title='Salon three', group_id=1),
    ])
    async_session.add_all([
        Staff(id=2, name='Admin one', position='Администратор', company_id=1, fired=0),
        Staff(id=3, name='Admin two', position='Администратор', company_id=2, fired=0),
        Staff(id=4, name='Admin three', position='Администратор', company_id=3, fired=0),
    ])
    await async_session.flush()
    async_session.add_all([
        ManualFactMetric(
            period_start=date(2025, 1, 1),
            period_end=date(2025, 1, 31),
            company_id=company_id,
            staff_id=staff_id,
            metric_code='opz_qty',
            value=value,
            updated_at=datetime(2025, 1, 20, 10, 0, 0),
        )
        for company_id, staff_id, value in ((1, 2, 4.0), (2, 3, 2.0))
    ])
    await async_session.commit()

    network = await get_summary(client, params={'start_date': '2025-01-01', 'end_date': '2025-01-31'})
    one_branch = await get_summary(
        client,
        params={'start_date': '2025-01-01', 'end_date': '2025-01-31', 'company_id': 1},
    )

    # Branch three holds no value and adds nothing; the network is the sum of the branches that do.
    assert network.json()['data']['visit_metrics']['opz_qty'] == 6.0
    assert one_branch.json()['data']['visit_metrics']['opz_qty'] == 4.0


@pytest.mark.asyncio
async def test_manual_opz_ignores_months_when_the_staff_was_not_an_administrator(async_session, client):
    """A stored value only counts for the months the person actually was an administrator."""
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    async_session.add(Staff(id=2, name='Barber then', position='Барбер', company_id=1, fired=0))
    await async_session.flush()
    async_session.add(ManualFactMetric(
        period_start=date(2025, 1, 1),
        period_end=date(2025, 1, 31),
        company_id=1,
        staff_id=2,
        metric_code='opz_qty',
        value=9.0,
        updated_at=datetime(2025, 1, 20, 10, 0, 0),
    ))
    await async_session.commit()

    summary_response = await get_summary(
        client,
        params={'start_date': '2025-01-01', 'end_date': '2025-01-31', 'company_id': 1},
    )

    assert summary_response.json()['data']['visit_metrics']['opz_qty'] == 0.0

    year_facts = await reports_year_over_year.fetch_opz_year_facts(
        async_session,
        date(2025, 1, 1),
        date(2025, 12, 31),
        1,
        None,
    )
    assert year_facts['counts'] == {}


@pytest.mark.asyncio
async def test_manual_opz_counts_only_whole_or_running_months(async_session, client, freeze_now):
    """A monthly value is indivisible, so only whole months and the running month count.

    The overview ships "today" and "week" presets; without this rule a single day would
    carry the entire month of top-ups, and a week across a month boundary two of them.
    """
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    async_session.add(Staff(id=2, name='Admin', position='Администратор', company_id=1, fired=0))
    await async_session.flush()
    async_session.add_all([
        ManualFactMetric(
            period_start=date(2025, 1, 1),
            period_end=date(2025, 1, 31),
            company_id=1,
            staff_id=2,
            metric_code='opz_qty',
            value=3.0,
            updated_at=datetime(2025, 1, 20, 10, 0, 0),
        ),
        ManualFactMetric(
            period_start=date(2025, 2, 1),
            period_end=date(2025, 2, 28),
            company_id=1,
            staff_id=2,
            metric_code='opz_qty',
            value=2.0,
            updated_at=datetime(2025, 2, 20, 10, 0, 0),
        ),
    ])
    await async_session.commit()

    metrics_by_period = {}

    async def opz_qty(start_date, end_date):
        summary = await get_summary(
            client,
            params={'start_date': start_date, 'end_date': end_date, 'company_id': 1},
        )
        plan = await client.get(
            '/dashboard/widget/plan_fact',
            params={'start_date': start_date, 'end_date': end_date, 'company_id': 1},
        )
        plan_cells = {
            cell['code']: cell
            for cell in plan.json()['data']['parent_group']['metrics']
        }
        visit_metrics = summary.json()['data']['visit_metrics']
        metrics_by_period[(start_date, end_date)] = visit_metrics
        summary_value = visit_metrics['opz_qty']
        # The overview and Plan/fact must never disagree about the same period.
        assert plan_cells['opz_qty']['fact'] == summary_value
        return summary_value

    assert await opz_qty('2025-01-05', '2025-01-12') == 0.0
    assert await opz_qty('2025-01-28', '2025-02-03') == 0.0
    assert await opz_qty('2025-01-01', '2025-01-31') == 3.0
    assert await opz_qty('2025-01-01', '2025-02-28') == 5.0

    # The month-to-date view the dashboard opens with keeps the running month whole:
    # a monthly plan would otherwise stand against a fact that is missing on purpose.
    freeze_now(datetime(2025, 1, 20, 12, 0))
    assert await opz_qty('2025-01-01', '2025-01-20') == 3.0
    assert await opz_qty('2025-01-05', '2025-01-20') == 0.0

    # Early in a month the running month IS a couple of days, and a period that reaches
    # today from before the 1st still covers this month from its start.
    freeze_now(datetime(2025, 2, 2, 12, 0))
    assert await opz_qty('2025-02-02', '2025-02-02') == 0.0
    assert await opz_qty('2025-02-01', '2025-02-02') == 2.0
    assert await opz_qty('2025-01-27', '2025-02-02') == 2.0

    # The baseline is the previous window itself: for 1-2 February that is the tail of January,
    # which holds no whole month, so the legacy value of January is not weighed against it.
    month_to_date = metrics_by_period[('2025-02-01', '2025-02-02')]
    assert month_to_date['opz_qty'] == 2.0
    assert month_to_date['opz_qty_change_pct'] is None


@pytest.mark.asyncio
async def test_manual_opz_daily_series_stays_calculated(async_session, client):
    """The chart under the tile cannot carry a monthly value, so it must not try."""
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    async_session.add_all([
        Staff(id=1, name='Barber', position='Барбер', company_id=1, fired=0),
        Staff(id=2, name='Admin', position='Администратор', company_id=1, fired=0, user_id=500),
        Client(id=1, name='Returning client', company_id=1),
    ])
    await async_session.flush()
    async_session.add_all([
        Appointment(
            id=1,
            company_id=1,
            staff_id=1,
            client_id=1,
            date=date(2025, 1, 10),
            datetime=datetime(2025, 1, 10, 10),
            attendance=1,
        ),
        Appointment(
            id=2,
            company_id=1,
            staff_id=1,
            client_id=1,
            date=date(2025, 2, 1),
            create_date=datetime(2025, 1, 10, 12),
            created_user_id=500,
            attendance=0,
        ),
        ManualFactMetric(
            period_start=date(2025, 1, 1),
            period_end=date(2025, 1, 31),
            company_id=1,
            staff_id=2,
            metric_code='opz_qty',
            value=7.0,
            updated_at=datetime(2025, 1, 20, 10, 0, 0),
        ),
    ])
    await async_session.commit()

    bundle_response = await client.get(
        '/dashboard/bundle',
        params={'start_date': '2025-01-01', 'end_date': '2025-01-31', 'company_id': 1},
    )

    bundle = bundle_response.json()['data']
    assert sum(row['opz_qty'] for row in bundle['revenue_daily']) == 1.0
    assert bundle['summary']['visit_metrics']['opz_qty'] == 8.0


@pytest.mark.asyncio
async def test_manual_opz_overview_staff_filter_stays_on_one_attribution(async_session, client):
    """The top-up reaches an overview filtered to the administrator it belongs to, as in their Plan/fact row.

    The year facts of the reports still leave it out under a staff filter.
    """
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    async_session.add(Staff(id=2, name='Admin', position='Администратор', company_id=1, fired=0))
    await async_session.flush()
    async_session.add(ManualFactMetric(
        period_start=date(2025, 1, 1),
        period_end=date(2025, 1, 31),
        company_id=1,
        staff_id=2,
        metric_code='opz_qty',
        value=5.0,
        updated_at=datetime(2025, 1, 20, 10, 0, 0),
    ))
    await async_session.commit()

    branch_summary = await get_summary(
        client,
        params={'start_date': '2025-01-01', 'end_date': '2025-01-31', 'company_id': 1},
    )
    staff_summary = await get_summary(
        client,
        params={
            'start_date': '2025-01-01',
            'end_date': '2025-01-31',
            'company_id': 1,
            'staff_id': 2,
        },
    )

    assert branch_summary.json()['data']['visit_metrics']['opz_qty'] == 5.0
    staff_data = staff_summary.json()['data']
    staff_metrics = staff_data['visit_metrics']
    assert staff_metrics['opz_qty'] == 5.0
    # No visits credited to them: nothing to divide by.
    assert staff_metrics['opz_pct'] == 0.0
    assert staff_data['administrator_personal']['opz_manual_qty'] == 5.0

    # The year facts answer a staff filter the same way, for the same reason.
    branch_year = await reports_year_over_year.fetch_opz_year_facts(
        async_session, date(2025, 1, 1), date(2025, 12, 31), 1, None
    )
    staff_year = await reports_year_over_year.fetch_opz_year_facts(
        async_session, date(2025, 1, 1), date(2025, 12, 31), 1, 2
    )
    assert branch_year['counts'] == {2025: 5.0}
    assert staff_year['counts'] == {}


@pytest.mark.asyncio
async def test_manual_opz_delta_compares_like_periods(async_session, client, monkeypatch):
    """A flat top-up every month must read as no growth, whatever the period length."""
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    async_session.add(Staff(id=2, name='Admin', position='Администратор', company_id=1, fired=0))
    await async_session.flush()
    async_session.add_all([
        ManualFactMetric(
            period_start=date(year, month, 1),
            period_end=date(year, month, monthrange(year, month)[1]),
            company_id=1,
            staff_id=2,
            metric_code='opz_qty',
            value=10.0,
            updated_at=datetime(year, month, 20, 10, 0, 0),
        )
        for year in (2024, 2025)
        for month in range(1, 13)
    ])
    await async_session.commit()

    async def metrics(start_date, end_date, preset=None):
        params = {'start_date': start_date, 'end_date': end_date, 'company_id': 1}
        if preset:
            params['period_preset'] = preset
        response = await get_summary(client, params=params)
        return response.json()['data']['visit_metrics']

    # The baseline is the previous window itself, so a month row counts there only when that
    # window covers the whole month: the month preset steps back by whole months.
    for short_month, days in (('02', 28), ('04', 30), ('09', 30), ('11', 30)):
        selected = await metrics(f'2025-{short_month}-01', f'2025-{short_month}-{days}', 'month')
        assert (selected['opz_qty'], selected['opz_qty_change_pct']) == (10.0, 0.0)

    year = await metrics('2025-01-01', '2025-12-31', 'year')
    assert (year['opz_qty'], year['opz_qty_change_pct']) == (120.0, 0.0)

    # Without a preset the equal-length window before February is 4-31 January: no whole
    # month, so the baseline has no top-up and the delta reads as a zero base, not as growth.
    unanchored = await metrics('2025-02-01', '2025-02-28')
    assert (unanchored['opz_qty'], unanchored['opz_qty_change_pct']) == (10.0, None)


@pytest.mark.asyncio
async def test_manual_opz_delta_uses_the_matching_previous_months(async_session, client):
    """A quarter is compared with the quarter before it, not with its own months."""
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    async_session.add(Staff(id=2, name='Admin', position='Администратор', company_id=1, fired=0))
    await async_session.flush()
    async_session.add_all([
        ManualFactMetric(
            period_start=date(2025, month, 1),
            period_end=date(2025, month, monthrange(2025, month)[1]),
            company_id=1,
            staff_id=2,
            metric_code='opz_qty',
            value=10.0,
            updated_at=datetime(2025, month, 20, 10, 0, 0),
        )
        for month in (10, 11, 12)
    ])
    await async_session.commit()

    async def metrics(start_date, end_date):
        response = await get_summary(
            client,
            params={'start_date': start_date, 'end_date': end_date, 'company_id': 1},
        )
        return response.json()['data']['visit_metrics']

    # The quarter that holds every top-up is compared with the empty quarter before it: no base, no percent.
    fourth_quarter = await metrics('2025-10-01', '2025-12-31')
    assert (fourth_quarter['opz_qty'], fourth_quarter['opz_qty_change_pct']) == (30.0, None)

    # An empty quarter stays empty — the following one must not leak into its base.
    third_quarter = await metrics('2025-07-01', '2025-09-30')
    assert third_quarter['opz_qty'] == 0.0

    year = await metrics('2025-01-01', '2025-12-31')
    assert (year['opz_qty'], year['opz_qty_change_pct']) == (30.0, None)


@pytest.mark.asyncio
async def test_manual_opz_respects_the_branch_reporting_start(async_session, client):
    """A month before the branch opened counts nowhere, and the editor says so up front."""
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1, reporting_start_date=date(2025, 6, 1)))
    async_session.add(Staff(id=2, name='Admin', position='Администратор', company_id=1, fired=0))
    await async_session.flush()
    async_session.add_all([
        ManualFactMetric(
            period_start=date(2025, 1, 15),
            period_end=date(2025, 1, 15),
            company_id=1,
            staff_id=2,
            metric_code='opz_qty',
            value=5.0,
            updated_at=datetime(2025, 1, 20, 10, 0, 0),
        ),
        ManualFactMetric(
            period_start=date(2025, 7, 15),
            period_end=date(2025, 7, 15),
            company_id=1,
            staff_id=2,
            metric_code='opz_qty',
            value=4.0,
            updated_at=datetime(2025, 7, 20, 10, 0, 0),
        ),
    ])
    await async_session.commit()

    before_opening = await get_summary(
        client,
        params={'start_date': '2025-01-01', 'end_date': '2025-01-31', 'company_id': 1},
    )
    after_opening = await get_summary(
        client,
        params={'start_date': '2025-07-01', 'end_date': '2025-07-31', 'company_id': 1},
    )
    editor_before = await client.get(
        '/dashboard/plan/opz_fact',
        params={'day': '2025-01-15', 'company_id': 1},
    )
    editor_after = await client.get(
        '/dashboard/plan/opz_fact',
        params={'day': '2025-07-15', 'company_id': 1},
    )
    plan_before = await client.get(
        '/dashboard/widget/plan_fact',
        params={'start_date': '2025-01-01', 'end_date': '2025-01-31', 'company_id': 1},
    )

    assert before_opening.json()['data']['visit_metrics']['opz_qty'] == 0.0
    assert after_opening.json()['data']['visit_metrics']['opz_qty'] == 4.0

    before_rows = editor_before.json()['data']
    assert before_rows['rows'][0]['counted'] is False
    assert before_rows['manual_total'] == 0.0
    assert editor_after.json()['data']['manual_total'] == 4.0

    plan_cells = {
        cell['code']: cell
        for cell in plan_before.json()['data']['parent_group']['metrics']
    }
    assert plan_cells['opz_qty']['fact'] == 0.0


@pytest.mark.asyncio
async def test_manual_facts_respect_the_branch_reporting_end(async_session, client):
    """A month after the branch left counts nowhere, and the editor says so up front.

    The stored value stays visible and editable: the branch was still ours when somebody
    typed it, and hiding it would leave a number nobody can see or correct.
    """
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(
        id=1,
        title='Salon',
        group_id=1,
        reporting_end_date=date(2025, 8, 31),
    ))
    async_session.add(Staff(id=2, name='Admin', position='Администратор', company_id=1, fired=0))
    await async_session.flush()
    async_session.add_all([
        ManualFactMetric(
            period_start=date(2025, 7, 15),
            period_end=date(2025, 7, 15),
            company_id=1,
            staff_id=2,
            metric_code='opz_qty',
            value=4.0,
            updated_at=datetime(2025, 7, 20, 10, 0, 0),
        ),
        ManualFactMetric(
            period_start=date(2025, 9, 15),
            period_end=date(2025, 9, 15),
            company_id=1,
            staff_id=2,
            metric_code='opz_qty',
            value=6.0,
            updated_at=datetime(2025, 9, 20, 10, 0, 0),
        ),
    ])
    await async_session.commit()

    before_handover = await get_summary(
        client,
        params={'start_date': '2025-07-01', 'end_date': '2025-07-31', 'company_id': 1},
    )
    after_handover = await get_summary(
        client,
        params={'start_date': '2025-09-01', 'end_date': '2025-09-30', 'company_id': 1},
    )
    editor_before = await client.get(
        '/dashboard/plan/opz_fact',
        params={'day': '2025-07-15', 'company_id': 1},
    )
    editor_after = await client.get(
        '/dashboard/plan/opz_fact',
        params={'day': '2025-09-15', 'company_id': 1},
    )

    assert before_handover.json()['data']['visit_metrics']['opz_qty'] == 4.0
    assert after_handover.json()['data']['visit_metrics']['opz_qty'] == 0.0

    assert editor_before.json()['data']['manual_total'] == 4.0
    # The branch is gone from the editor: months after the handover are not ours to enter.
    # Unlike a month before the opening, which stays editable with `counted: false`.
    after_rows = editor_after.json()['data']
    assert after_rows['rows'] == []
    assert after_rows['manual_total'] == 0.0


@pytest.mark.asyncio
async def test_manual_review_facts_can_filter_by_staff(async_session, client):
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    async_session.add(Staff(id=2, name='Admin 1', position='Администратор', company_id=1, fired=0))
    async_session.add(Staff(id=3, name='Admin 2', position='Администратор', company_id=1, fired=0))
    async_session.add(ManualFactMetric(
        period_start=date(2025, 1, 15),
        period_end=date(2025, 1, 15),
        company_id=1,
        staff_id=2,
        metric_code='reviews_qty',
        value=4.0,
        source='dashboard',
        updated_at=datetime(2025, 1, 2, 0, 0, 0),
    ))
    await async_session.commit()

    filtered_response = await client.get(
        '/dashboard/plan/reviews_fact',
        params={
            'day': '2025-01-15',
            'company_id': 1,
            'staff_id': 2,
        },
    )
    save_response = await client.post(
        '/dashboard/plan/reviews_fact',
        json={
            'day': '2025-01-15',
            'company_id': 1,
            'staff_id': 3,
            'items': [{'company_id': 1, 'staff_id': 3, 'value': 9}],
        },
    )

    assert filtered_response.status_code == 200
    filtered_rows = filtered_response.json()['data']['rows']
    assert [(row['staff_id'], row['value']) for row in filtered_rows] == [(2, 4.0)]

    assert save_response.status_code == 200
    saved_rows = save_response.json()['data']['rows']
    assert [(row['staff_id'], row['value']) for row in saved_rows] == [(3, 9.0)]


@pytest.mark.asyncio
async def test_manual_review_facts_follow_the_plan_staff_category(async_session, client):
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    # Position says barber, the plan says administrator — Plan/fact goes by the plan, so the
    # reviews editor has to list the same person.
    async_session.add(Staff(id=5, name='Planned Admin', position='Барбер', company_id=1, fired=0))
    async_session.add(PlanMetric(
        period_start=date(2025, 3, 1),
        period_end=date(2025, 3, 31),
        company_id=1,
        staff_id=5,
        staff_category='administrator',
        metric_code='reviews_qty',
        value=8.0,
        updated_at=datetime(2025, 3, 1, 0, 0, 0),
    ))
    await async_session.commit()

    editor_response = await client.get(
        '/dashboard/plan/reviews_fact',
        params={'day': '2025-03-15', 'company_id': 1},
    )
    save_response = await client.post(
        '/dashboard/plan/reviews_fact',
        json={
            'day': '2025-03-15',
            'company_id': 1,
            'items': [{'company_id': 1, 'staff_id': 5, 'value': 6}],
        },
    )
    plan_response = await client.get(
        '/dashboard/widget/plan_fact',
        params={'start_date': '2025-03-01', 'end_date': '2025-03-31', 'company_id': 1},
    )

    assert editor_response.status_code == 200
    editor_rows = editor_response.json()['data']['rows']
    assert [(row['staff_id'], row['is_active']) for row in editor_rows] == [(5, True)]
    assert save_response.status_code == 200

    plan_data = plan_response.json()['data']
    staff_group = next(group for group in plan_data['groups'] if group['staff_id'] == 5)
    staff_cells = {cell['code']: cell for cell in staff_group['metrics']}
    branch_cells = {cell['code']: cell for cell in plan_data['parent_group']['metrics']}
    assert staff_group['category'] == 'administrator'
    assert staff_cells['reviews_qty']['fact'] == 6.0
    assert branch_cells['reviews_qty']['fact'] == 6.0


@pytest.mark.asyncio
async def test_manual_review_facts_keep_branch_total_equal_to_staff_rows(async_session, client):
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    async_session.add(Staff(id=2, name='Admin', position='Администратор', company_id=1, fired=0))
    async_session.add(Staff(id=3, name='Ex Admin', position='Барбер', company_id=1, fired=0))
    async_session.add_all([
        ManualFactMetric(
            period_start=date(2025, 4, 15),
            period_end=date(2025, 4, 15),
            company_id=1,
            staff_id=staff_id,
            metric_code='reviews_qty',
            value=value,
            source='dashboard',
            updated_at=datetime(2025, 4, 30, 0, 0, 0),
        )
        for staff_id, value in ((2, 5.0), (3, 4.0))
    ])
    await async_session.commit()

    editor_response = await client.get(
        '/dashboard/plan/reviews_fact',
        params={'day': '2025-04-15', 'company_id': 1},
    )
    plan_response = await client.get(
        '/dashboard/widget/plan_fact',
        params={'start_date': '2025-04-01', 'end_date': '2025-04-30', 'company_id': 1},
    )
    clear_response = await client.post(
        '/dashboard/plan/reviews_fact',
        json={
            'day': '2025-04-15',
            'company_id': 1,
            'items': [{'company_id': 1, 'staff_id': 3, 'value': None, 'previous_value': 4}],
        },
    )

    # A value left behind by someone who is no longer an administrator stays visible and
    # editable, but does not inflate the branch total the staff rows have to add up to.
    editor_rows = {row['staff_id']: row for row in editor_response.json()['data']['rows']}
    assert editor_rows[3]['is_active'] is False
    assert editor_rows[3]['value'] == 4.0
    assert editor_rows[2]['is_active'] is True

    plan_data = plan_response.json()['data']
    branch_cells = {cell['code']: cell for cell in plan_data['parent_group']['metrics']}
    staff_facts = sum(
        cell['fact']
        for group in plan_data['groups']
        for cell in group['metrics']
        if cell['code'] == 'reviews_qty'
    )
    assert branch_cells['reviews_qty']['fact'] == 5.0
    assert staff_facts == 5.0

    assert clear_response.status_code == 200
    assert [row['staff_id'] for row in clear_response.json()['data']['rows']] == [2]


@pytest.mark.asyncio
async def test_manual_review_facts_respect_reporting_start_date(async_session, client):
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(
        id=1,
        title='Salon',
        group_id=1,
        reporting_start_date=date(2025, 5, 1),
    ))
    async_session.add(Staff(id=2, name='Admin', position='Администратор', company_id=1, fired=0))
    async_session.add_all([
        ManualFactMetric(
            period_start=date(2025, month, 15),
            period_end=date(2025, month, 15),
            company_id=1,
            staff_id=2,
            metric_code='reviews_qty',
            value=value,
            source='dashboard',
            updated_at=datetime(2025, month, 1, 0, 0, 0),
        )
        for month, value in ((4, 9.0), (5, 3.0))
    ])
    await async_session.commit()

    before_start_response = await client.get(
        '/dashboard/widget/plan_fact',
        params={'start_date': '2025-04-01', 'end_date': '2025-04-30', 'company_id': 1},
    )
    after_start_response = await client.get(
        '/dashboard/widget/plan_fact',
        params={'start_date': '2025-05-01', 'end_date': '2025-05-31', 'company_id': 1},
    )
    editor_response = await client.get(
        '/dashboard/plan/reviews_fact',
        params={'day': '2025-04-15', 'company_id': 1},
    )

    before_cells = {
        cell['code']: cell
        for cell in before_start_response.json()['data']['parent_group']['metrics']
    }
    after_cells = {
        cell['code']: cell
        for cell in after_start_response.json()['data']['parent_group']['metrics']
    }
    assert before_cells['reviews_qty']['fact'] == 0.0
    assert after_cells['reviews_qty']['fact'] == 3.0
    # The editor still shows the uncounted value so it can be corrected.
    assert editor_response.json()['data']['rows'][0]['value'] == 9.0
