"""Dashboard JSON API: one factual moment (`factual_at`) shared by every block, report and period of a request."""

from datetime import date, datetime, time, timedelta

import pytest

import dashboard_filters
import dashboard_reports
import dashboard_service
from dashboard_service import fetch_plan_fact
from report_helpers import table_rows
from kpi_helpers import extra_service
from models import (
    Appointment,
    Client,
    Company,
    FinancialTransaction,
    GoodTransaction,
    Group,
    Staff,
    SyncSourceState,
    Transaction,
)


@pytest.mark.asyncio
async def test_factual_cutoff_is_shared_by_overview_plan_fact_daily_and_years(
    async_session,
    monkeypatch,
):
    factual_at = datetime(2026, 8, 1, 12, 0)
    monkeypatch.setattr(dashboard_reports, '_report_now', lambda: factual_at)
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Salon', group_id=1),
        Company(id=2, title='Salon 2', group_id=1),
        Staff(id=1, name='Master', position='Барбер', company_id=1),
        Staff(id=2, name='Master 2', position='Барбер', company_id=2),
        Appointment(
            id=1,
            company_id=1,
            staff_id=1,
            date=date(2025, 1, 10),
            datetime=datetime(2025, 1, 10, 12),
            attendance=1,
        ),
        FinancialTransaction(
            id=1,
            company_id=1,
            master_id=1,
            record_id=1,
            sold_item_id=10,
            sold_item_type='service',
            date=datetime(2025, 1, 10, 12),
            amount=100.0,
        ),
        Appointment(
            id=2,
            company_id=1,
            staff_id=1,
            date=date(2026, 8, 1),
            datetime=datetime(2026, 8, 1, 18),
            attendance=1,
        ),
        FinancialTransaction(
            id=2,
            company_id=1,
            master_id=1,
            record_id=2,
            sold_item_id=10,
            sold_item_type='service',
            date=datetime(2026, 8, 1, 10),
            amount=700.0,
        ),
        Appointment(
            id=3,
            company_id=2,
            staff_id=2,
            date=date(2026, 8, 1),
            datetime=datetime(2026, 8, 1, 18),
            attendance=1,
        ),
        FinancialTransaction(
            id=3,
            company_id=2,
            master_id=None,
            record_id=3,
            sold_item_id=20,
            sold_item_type='goods_transaction',
            date=datetime(2026, 8, 1, 10),
            amount=300.0,
        ),
        FinancialTransaction(
            id=4,
            company_id=1,
            master_id=None,
            record_id=2,
            sold_item_id=30,
            sold_item_type='goods_transaction',
            date=datetime(2026, 8, 1, 10),
            amount=250.0,
        ),
    ])
    for source in (
        'appointments_detail',
        'financial_transactions_detail',
        'goods_transactions_detail',
    ):
        async_session.add(SyncSourceState(
            company_id=1,
            source=source,
            period_start=date(2025, 1, 1),
            period_end=date(2026, 12, 31),
        ))
    await async_session.commit()

    overview = await dashboard_service.fetch_summary(
        async_session,
        date(2026, 1, 1),
        date(2026, 12, 31),
        company_id=1,
        factual_at=factual_at,
    )
    daily = await dashboard_service.fetch_revenue_daily(
        async_session,
        date(2026, 1, 1),
        date(2026, 12, 31),
        company_id=1,
        include_opz=False,
        factual_at=factual_at,
    )
    plan_fact = await fetch_plan_fact(
        async_session,
        date(2026, 1, 1),
        date(2026, 12, 31),
        company_id=1,
        for_ratings=True,
        factual_at=factual_at,
    )
    network_plan_fact = await fetch_plan_fact(
        async_session,
        date(2026, 1, 1),
        date(2026, 12, 31),
        allowed_company_ids=[1, 2],
        for_ratings=True,
        factual_at=factual_at,
    )
    year_report = await dashboard_reports.fetch_report_data(
        async_session,
        'year_over_year',
        date(2026, 1, 1),
        date(2026, 1, 31),
        company_id=1,
    )
    parent_facts = {
        cell['code']: cell['fact']
        for cell in plan_fact['parent_group']['metrics']
    }

    assert overview['revenue']['total'] == 0.0
    assert overview['revenue']['appointments'] == 0
    assert daily == []
    assert parent_facts['revenue'] == 0.0
    assert parent_facts['clients'] == 0.0
    network_parent_facts = {
        cell['code']: cell['fact']
        for cell in next(
            group for group in network_plan_fact['groups'] if group['scope'] == 'network'
        )['metrics']
    }
    assert network_parent_facts['revenue'] == 0.0
    assert all(
        next(cell['fact'] for cell in group['metrics'] if cell['code'] == 'revenue') == 0.0
        for group in network_plan_fact['groups']
        if group['scope'] == 'branch'
    )
    assert year_report['period']['end'] == '2026-08-01'
    assert [row['year'] for row in table_rows(year_report, 'years')] == [2025, 2026]
    years = {row['year']: row for row in table_rows(year_report, 'years')}
    assert years[2025]['revenue'] == 100.0
    assert years[2026]['revenue'] == 0.0
    assert years[2026]['appointments'] == 0
    assert years[2026]['is_partial_year'] is True


@pytest.mark.asyncio
async def test_dashboard_bundle_cuts_every_metric_block_at_one_moment(async_session, freeze_now, client):
    """A visit that starts after the request began is in no block, even when the clock has moved on by then."""
    day = date(2026, 8, 10)
    ticks = []

    def ticking_clock():
        ticks.append(None)
        return datetime.combine(day, time(12)) + timedelta(minutes=10 * (len(ticks) - 1))

    freeze_now(ticking_clock)

    async_session.add_all([
        Group(id=1, title='G'),
        Company(portal_account_id=1, id=1, title='Salon', group_id=1),
        Staff(id=1, name='Master', position='Барбер', company_id=1),
        *extra_service(1, 10),
    ])
    await async_session.flush()
    started_before = datetime.combine(day, time(11))
    # Five minutes after the first clock reading: the second reading already covers it.
    starts_after = datetime.combine(day, time(12, 5))
    async_session.add_all([
        Appointment(id=1, company_id=1, staff_id=1, date=day, datetime=started_before, attendance=1),
        Appointment(id=2, company_id=1, staff_id=1, date=day, datetime=starts_after, attendance=1),
    ])
    await async_session.flush()
    async_session.add_all([
        Transaction(id=1, appointment_id=1, service_id=10, service_title='Haircut', cost=100.0, amount=1, company_id=1),
        Transaction(id=2, appointment_id=2, service_id=10, service_title='Haircut', cost=900.0, amount=1, company_id=1),
        FinancialTransaction(
            id=1, company_id=1, master_id=1, record_id=1, sold_item_id=10, sold_item_type='service',
            date=started_before, amount=100.0,
        ),
        FinancialTransaction(
            id=2, company_id=1, master_id=1, record_id=2, sold_item_id=10, sold_item_type='service',
            date=starts_after, amount=900.0,
        ),
    ])
    await async_session.commit()

    response = await client.get(
        '/dashboard/bundle',
        params={'start_date': day.isoformat(), 'end_date': day.isoformat()},
    )

    assert response.status_code == 200
    data = response.json()['data']
    assert data['summary']['revenue']['total'] == 100.0
    assert data['summary']['revenue']['appointments'] == 1
    assert [(row['date'], row['appointments']) for row in data['revenue_daily']] == [(day.isoformat(), 1)]
    assert {row['title']: row['revenue'] for row in data['top_services']} == {'Haircut': 100.0}
    assert {row['title']: row['revenue'] for row in data['extra_services']} == {'Haircut': 100.0}


def test_factual_now_follows_the_clock_it_is_called_with(freeze_now):
    """The dashboard's 'now' reads `clock.utcnow` at call time, so a test freezes it once for every module.

    Bound by name at import, the clock would ignore the freeze and tests would quietly run on the real date.
    """
    freeze_now(datetime(2026, 3, 1, 9, 0))
    assert dashboard_filters.factual_now() == datetime(2026, 3, 1, 9, 0)

    freeze_now(lambda: datetime(2026, 3, 2, 10, 30))
    assert dashboard_filters.factual_now() == datetime(2026, 3, 2, 10, 30)


@pytest.mark.asyncio
async def test_goods_report_uses_shared_factual_cutoff_for_units_and_revenue(
    async_session,
    monkeypatch,
):
    factual_at = datetime(2026, 8, 1, 12)
    monkeypatch.setattr(dashboard_reports, '_report_now', lambda: factual_at)
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Salon', group_id=1),
        Staff(id=1, name='Master', position='Барбер', company_id=1),
        GoodTransaction(
            id=1,
            company_id=1,
            master_id=1,
            good_id=10,
            good_title='Wax',
            type_id=1,
            date=datetime(2026, 8, 1, 10),
            amount=-1.0,
        ),
        GoodTransaction(
            id=2,
            company_id=1,
            master_id=1,
            good_id=20,
            good_title='Future care',
            type_id=1,
            date=datetime(2026, 8, 1, 18),
            amount=-4.0,
        ),
        FinancialTransaction(
            id=1,
            company_id=1,
            master_id=1,
            sold_item_id=10,
            sold_item_type='goods_transaction',
            date=datetime(2026, 8, 1, 10),
            amount=100.0,
        ),
        FinancialTransaction(
            id=2,
            company_id=1,
            master_id=1,
            sold_item_id=20,
            sold_item_type='goods_transaction',
            date=datetime(2026, 8, 1, 18),
            amount=900.0,
        ),
    ])
    await async_session.commit()

    report = await dashboard_reports.fetch_report_data(
        async_session,
        'goods_dynamics',
        date(2026, 8, 1),
        date(2026, 8, 1),
        company_id=1,
    )
    overview = await dashboard_service.fetch_summary(
        async_session,
        date(2026, 8, 1),
        date(2026, 8, 1),
        company_id=1,
        factual_at=factual_at,
    )
    cards = {card['label']: card['value'] for card in report['cards']}

    assert cards['Выручка товаров'] == 100.0
    assert cards['Выручка товаров'] == overview['revenue']['goods_revenue']
    assert cards['Единиц продано'] == 1.0
    periods = next(table for table in report['tables'] if table['id'] == 'periods')
    assert periods['rows'] == [{
        'period': '2026-08-01',
        'revenue': 100.0,
        'units': 1.0,
        'sales_count': 1,
        'completed_visits': 0,
        'goods_visits': 0,
        'goods_share': None,
    }]


@pytest.mark.asyncio
async def test_ready_report_slices_share_one_factual_cutoff(
    async_session,
    monkeypatch,
):
    factual_at = datetime(2026, 8, 1, 12)
    monkeypatch.setattr(dashboard_reports, '_report_now', lambda: factual_at)
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Salon', group_id=1),
        Staff(id=1, name='Master', position='Барбер', company_id=1),
        Client(id=1, name='Current client', company_id=1),
        Client(id=2, name='At-risk client', company_id=1),
        Appointment(
            id=1,
            company_id=1,
            staff_id=1,
            client_id=1,
            date=date(2026, 5, 1),
            datetime=datetime(2026, 5, 1, 10),
            attendance=1,
        ),
        Appointment(
            id=2,
            company_id=1,
            staff_id=1,
            client_id=1,
            date=date(2026, 8, 1),
            datetime=datetime(2026, 8, 1, 10),
            attendance=1,
        ),
        Appointment(
            id=3,
            company_id=1,
            staff_id=1,
            client_id=1,
            date=date(2026, 8, 1),
            datetime=datetime(2026, 8, 1, 18),
            attendance=1,
        ),
        Appointment(
            id=4,
            company_id=1,
            staff_id=1,
            client_id=2,
            date=date(2026, 5, 1),
            datetime=datetime(2026, 5, 1, 11),
            attendance=1,
        ),
        Appointment(
            id=5,
            company_id=1,
            staff_id=1,
            client_id=2,
            date=date(2026, 8, 1),
            datetime=datetime(2026, 8, 1, 19),
            attendance=1,
        ),
    ])
    for appointment_id, amount, moment in (
        (1, 50.0, datetime(2026, 5, 1, 10)),
        (2, 100.0, datetime(2026, 8, 1, 10)),
        (3, 900.0, datetime(2026, 8, 1, 11)),
        (4, 60.0, datetime(2026, 5, 1, 11)),
        (5, 800.0, datetime(2026, 8, 1, 11, 30)),
    ):
        async_session.add(FinancialTransaction(
            id=appointment_id,
            company_id=1,
            master_id=1,
            record_id=appointment_id,
            sold_item_id=10,
            sold_item_type='service',
            date=moment,
            amount=amount,
        ))
    await async_session.commit()

    staff_report = await dashboard_reports.fetch_report_data(
        async_session,
        'staff_efficiency',
        date(2026, 8, 1),
        date(2026, 8, 1),
        company_id=1,
    )
    client_report = await dashboard_reports.fetch_report_data(
        async_session,
        'top_clients_pareto',
        date(2026, 8, 1),
        date(2026, 8, 1),
        company_id=1,
    )
    recency_report = await dashboard_reports.fetch_report_data(
        async_session,
        'new_vs_returning_cross',
        date(2026, 8, 1),
        date(2026, 8, 1),
        company_id=1,
    )
    # Client 2's August visit is after the cutoff, so as of "now" their last visit is on 1 May.
    churn_report = await dashboard_reports.fetch_report_data(
        async_session,
        'revenue_at_risk',
        date(2026, 5, 1),
        date(2026, 5, 1),
        company_id=1,
    )
    booking_report = await dashboard_reports.fetch_report_data(
        async_session,
        'peak_load',
        date(2026, 8, 1),
        date(2026, 8, 1),
        company_id=1,
    )

    staff_cards = {card['label']: card['value'] for card in staff_report['cards']}
    client_cards = {card['label']: card['value'] for card in client_report['cards']}
    churn_cards = {card['label']: card['value'] for card in churn_report['cards']}
    booking_cards = {card['label']: card['value'] for card in booking_report['cards']}
    assert staff_cards['Завершено записей'] == 1
    assert staff_cards['Выручка услуг'] == 100.0
    assert client_cards['Визитов'] == 1
    assert client_cards['Выручка клиентов'] == 100.0
    assert {card['label']: card['value'] for card in recency_report['cards']}['Уникальные клиенты'] == 1
    assert churn_cards['Ушедших клиентов'] == 1
    assert churn_cards['Ежемесячная выручка под риском'] == pytest.approx(60.0 / 12)
    assert booking_cards['Визитов'] == 1


@pytest.mark.asyncio
async def test_future_ended_client_reports_measure_recency_at_factual_cutoff(
    async_session,
    monkeypatch,
):
    factual_at = datetime(2026, 8, 1, 12)
    monkeypatch.setattr(dashboard_reports, '_report_now', lambda: factual_at)
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Salon', group_id=1),
        Staff(id=1, name='Master', position='Барбер', company_id=1),
        Client(id=1, name='Recent client', company_id=1),
        Appointment(
            id=1,
            company_id=1,
            staff_id=1,
            client_id=1,
            date=date(2026, 7, 1),
            datetime=datetime(2026, 7, 1, 10),
            attendance=1,
        ),
        FinancialTransaction(
            id=1,
            company_id=1,
            master_id=1,
            record_id=1,
            sold_item_type='service',
            date=datetime(2026, 7, 1, 10),
            amount=100.0,
        ),
    ])
    await async_session.commit()

    churn = await dashboard_reports.fetch_report_data(
        async_session,
        'revenue_at_risk',
        date(2026, 1, 1),
        date(2026, 12, 31),
        company_id=1,
    )
    cards = {card['label']: card['value'] for card in churn['cards']}

    # 31 days after the last visit is far from the 90 the report waits for.
    assert cards['Ушедших клиентов'] == 0
    assert cards['Ежемесячная выручка под риском'] == 0.0
