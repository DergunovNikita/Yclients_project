"""Dashboard JSON API: the "Year over year" report: actual history, yearly and monthly OPZ, source coverage."""

from datetime import date, datetime, timedelta

import pytest
from sqlalchemy import event

import config
import dashboard_reports
import dashboard_service
import reports_year_over_year
import sync_pipeline
from dashboard_service import fetch_plan_fact
from report_helpers import (
    REPORT_NOW_2026,
    _branch_plan_fact_facts,
    _opz_appointments,
    _opz_client_fixtures,
    _yoy_source_states,
    table_rows,
)
from models import (
    Appointment,
    Client,
    Company,
    FinancialTransaction,
    GoodTransaction,
    Group,
    ManualFactMetric,
    PortalAccount,
    PortalBranch,
    Staff,
    SyncSourceState,
)


@pytest.mark.asyncio
async def test_dashboard_year_over_year_uses_actual_history_and_overview_formulas(async_session, freeze_now, client):
    freeze_now(datetime(2026, 8, 1, 12, 0))
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    async_session.add(Staff(id=1, name='Master', position='Барбер', company_id=1))
    async_session.add_all([Client(id=value, name=f'Client {value}', company_id=1) for value in range(1, 9)])
    await async_session.flush()
    async_session.add_all(
        [
            Appointment(id=1, company_id=1, staff_id=1, client_id=1, date=date(2023, 5, 10), attendance=1),
            Appointment(id=2, company_id=1, staff_id=1, client_id=2, date=date(2023, 6, 11), attendance=1),
            Appointment(id=3, company_id=1, staff_id=1, client_id=3, date=date(2024, 1, 10), attendance=1),
            Appointment(id=4, company_id=1, staff_id=1, client_id=4, date=date(2024, 12, 11), attendance=1),
            Appointment(id=5, company_id=1, staff_id=1, client_id=5, date=date(2025, 1, 10), attendance=1),
            Appointment(id=6, company_id=1, staff_id=1, client_id=6, date=date(2025, 8, 12), attendance=1),
            # Future visits, including one later today, are not factual boundaries.
            Appointment(id=7, company_id=1, staff_id=1, client_id=7, date=date(2027, 1, 10), attendance=0),
            Appointment(
                id=8,
                company_id=1,
                staff_id=1,
                client_id=8,
                date=date(2026, 8, 1),
                datetime=datetime(2026, 8, 1, 18, 0),
                attendance=1,
            ),
        ]
    )
    await async_session.flush()
    async_session.add_all(
        [
            FinancialTransaction(
                id=1,
                date=datetime(2023, 5, 10, 12, 0),
                amount=1000.0,
                record_id=1,
                sold_item_type='service',
                master_id=1,
                company_id=1,
            ),
            FinancialTransaction(
                id=2,
                date=datetime(2023, 6, 11, 12, 0),
                amount=1200.0,
                record_id=2,
                sold_item_type='service',
                master_id=1,
                company_id=1,
            ),
            FinancialTransaction(
                id=3,
                date=datetime(2023, 5, 15, 12, 0),
                amount=100.0,
                expense_title='Пополнение личного счета',
                sold_item_type='personal_account',
                master_id=1,
                company_id=1,
            ),
            FinancialTransaction(
                id=4,
                date=datetime(2024, 1, 10, 12, 0),
                amount=1500.0,
                record_id=3,
                sold_item_type='service',
                master_id=1,
                company_id=1,
            ),
            FinancialTransaction(
                id=5,
                date=datetime(2024, 12, 11, 12, 0),
                amount=2000.0,
                record_id=4,
                sold_item_type='service',
                master_id=1,
                company_id=1,
            ),
            FinancialTransaction(
                id=6,
                date=datetime(2024, 2, 10, 12, 0),
                amount=400.0,
                sold_item_id=10,
                sold_item_type='goods_transaction',
                master_id=1,
                company_id=1,
            ),
            FinancialTransaction(
                id=7,
                date=datetime(2025, 1, 10, 12, 0),
                amount=2500.0,
                record_id=5,
                sold_item_type='service',
                master_id=1,
                company_id=1,
            ),
            FinancialTransaction(
                id=8,
                date=datetime(2025, 8, 12, 12, 0),
                amount=3000.0,
                record_id=6,
                sold_item_type='service',
                master_id=1,
                company_id=1,
            ),
            # A revenue fact after the last visit must advance actual latest_year.
            FinancialTransaction(
                id=9,
                date=datetime(2026, 7, 20, 12, 0),
                amount=500.0,
                expense_title='Пополнение личного счета',
                sold_item_type='personal_account',
                master_id=1,
                company_id=1,
            ),
            FinancialTransaction(
                id=10,
                date=datetime(2026, 8, 1, 10, 0),
                amount=200.0,
                expense_title='Пополнение личного счета',
                sold_item_type='personal_account',
                master_id=1,
                company_id=1,
            ),
            FinancialTransaction(
                id=11,
                date=datetime(2026, 8, 1, 18, 0),
                amount=999.0,
                expense_title='Пополнение личного счета',
                sold_item_type='personal_account',
                master_id=1,
                company_id=1,
            ),
            SyncSourceState(
                company_id=1,
                source='appointments_detail',
                period_start=date(2023, 1, 1),
                period_end=date(2026, 12, 31),
            ),
            SyncSourceState(
                company_id=1,
                source='financial_transactions_detail',
                period_start=date(2023, 1, 1),
                period_end=date(2026, 12, 31),
            ),
            SyncSourceState(
                company_id=1,
                source='goods_transactions_detail',
                period_start=date(2023, 1, 1),
                period_end=date(2026, 12, 31),
            ),
        ]
    )
    await async_session.commit()

    r = await client.get(
        '/dashboard/reports/data',
        params={
            'report_id': 'year_over_year',
            'start_date': '2025-01-01',
            'end_date': '2025-01-31',
            'company_id': 1,
        },
    )

    assert r.status_code == 200
    data = r.json()['data']
    assert data['report_id'] == 'year_over_year'
    assert data['source_status'] == 'ready'
    assert [row['year'] for row in table_rows(data, 'years')] == [2023, 2024, 2025, 2026]
    assert table_rows(data, 'years')[0]['period_start'] == '2023-05-10'
    years_by_year = {row['year']: row for row in table_rows(data, 'years')}
    assert years_by_year[2023]['period_start'] == '2023-05-10'
    assert years_by_year[2023]['is_partial_year'] is True
    assert years_by_year[2023]['revenue'] == 2300.0
    assert years_by_year[2024]['is_partial_year'] is False
    assert years_by_year[2024]['revenue'] == 3900.0
    assert years_by_year[2024]['appointments'] == 2
    assert years_by_year[2024]['avg_check'] == 1950.0
    assert years_by_year[2025]['period_end'] == '2025-12-31'
    assert years_by_year[2025]['is_partial_year'] is False
    assert years_by_year[2025]['revenue'] == 5500.0
    assert years_by_year[2025]['appointments'] == 2
    assert years_by_year[2025]['avg_check'] == 2750.0
    assert years_by_year[2025]['revenue_change_pct'] == 41.03
    assert years_by_year[2026]['period_end'] == '2026-08-01'
    assert years_by_year[2026]['is_partial_year'] is True
    assert years_by_year[2026]['revenue'] == 700.0
    assert years_by_year[2026]['appointments'] == 0
    assert years_by_year[2026]['revenue_change_pct'] is None
    assert {table['id'] for table in data['tables']} == {'years', 'months'}
    monthly_chart = next(chart for chart in data['charts'] if chart['id'] == 'monthly_revenue_yoy')
    assert monthly_chart['labels'] == [f'{month:02d}' for month in range(1, 13)]
    assert [dataset['label'] for dataset in monthly_chart['datasets']] == ['2023', '2024', '2025', '2026']
    datasets = {dataset['label']: dataset['data'] for dataset in monthly_chart['datasets']}
    assert datasets['2023'][:4] == [None, None, None, None]
    assert datasets['2023'][4:6] == [1100.0, 1200.0]
    assert datasets['2024'][0:2] == [1500.0, 400.0]
    assert datasets['2024'][11] == 2000.0
    assert datasets['2025'][0] == 2500.0
    assert datasets['2025'][7] == 3000.0
    assert datasets['2025'][8:] == [0.0, 0.0, 0.0, 0.0]
    assert datasets['2026'][:6] == [0.0] * 6
    assert datasets['2026'][6] == 500.0
    assert datasets['2026'][7] == 200.0
    assert datasets['2026'][8:] == [None, None, None, None]
    for year, expected in ((2023, 2300.0), (2024, 3900.0), (2025, 5500.0), (2026, 700.0)):
        assert sum(value or 0 for value in datasets[str(year)]) == expected

    overview = await dashboard_service.fetch_summary(
        async_session,
        date(2025, 1, 1),
        date(2025, 12, 31),
        company_id=1,
    )
    plan_fact_facts = await _branch_plan_fact_facts(async_session, date(2025, 1, 1), date(2025, 12, 31))
    assert years_by_year[2025]['revenue'] == overview['revenue']['total']
    assert years_by_year[2025]['revenue'] == plan_fact_facts['revenue'] == 5500.0
    assert years_by_year[2025]['appointments'] == overview['revenue']['appointments']
    assert years_by_year[2025]['avg_check'] == plan_fact_facts['avg_check_total'] == 2750.0


@pytest.mark.asyncio
async def test_year_over_year_charts_render_values_after_full_historical_sync(async_session, freeze_now, client):
    """Charts must carry numbers, not an all-None series, once a full sync certifies coverage.

    The coverage window is derived from sync_pipeline rather than hardcoded, so a change
    that stops a full sync from certifying the history fails here instead of silently
    rendering empty charts.
    """
    report_now = datetime(2026, 8, 1, 12, 0)
    freeze_now(report_now)
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    async_session.add(Staff(id=1, name='Master', position='Барбер', company_id=1))
    async_session.add_all([Client(id=value, name=f'Client {value}', company_id=1) for value in range(1, 5)])
    await async_session.flush()
    async_session.add_all([
        Appointment(id=1, company_id=1, staff_id=1, client_id=1, date=date(2023, 5, 10), attendance=1),
        Appointment(id=2, company_id=1, staff_id=1, client_id=2, date=date(2024, 6, 11), attendance=1),
        Appointment(id=3, company_id=1, staff_id=1, client_id=3, date=date(2025, 7, 12), attendance=1),
        Appointment(id=4, company_id=1, staff_id=1, client_id=4, date=date(2026, 2, 13), attendance=1),
    ])
    await async_session.flush()
    async_session.add_all(
        [
            FinancialTransaction(
                id=1,
                date=datetime(2023, 5, 10, 12, 0),
                amount=1000.0,
                record_id=1,
                sold_item_type='service',
                master_id=1,
                company_id=1,
            ),
            FinancialTransaction(
                id=2,
                date=datetime(2024, 6, 11, 12, 0),
                amount=2000.0,
                record_id=2,
                sold_item_type='service',
                master_id=1,
                company_id=1,
            ),
            FinancialTransaction(
                id=3,
                date=datetime(2025, 7, 12, 12, 0),
                amount=3000.0,
                record_id=3,
                sold_item_type='service',
                master_id=1,
                company_id=1,
            ),
            FinancialTransaction(
                id=4,
                date=datetime(2026, 2, 13, 12, 0),
                amount=4000.0,
                record_id=4,
                sold_item_type='service',
                master_id=1,
                company_id=1,
            ),
        ]
    )

    # Exactly what execute_sync() persists after one forced full historical pass.
    sync_end = report_now.date()
    sync_start = sync_pipeline.historical_sync_start_date(sync_end)
    schedule_end = sync_end + timedelta(days=config.SCHEDULE_DAYS)
    async_session.add_all(
        [
            SyncSourceState(
                company_id=1,
                source='appointments_detail',
                period_start=sync_start,
                period_end=schedule_end,
            ),
            SyncSourceState(
                company_id=1,
                source='financial_transactions_detail',
                period_start=sync_start,
                period_end=sync_end,
            ),
            SyncSourceState(
                company_id=1,
                source='goods_transactions_detail',
                period_start=sync_start,
                period_end=sync_end,
            ),
        ]
    )
    await async_session.commit()

    r = await client.get(
        '/dashboard/reports/data',
        # year_over_year ignores the range, but the endpoint still requires it
        # and the frontend keeps sending it from its hidden date inputs.
        params={
            'report_id': 'year_over_year',
            'start_date': '2026-07-01',
            'end_date': '2026-07-31',
            'company_id': 1,
        },
    )

    assert r.status_code == 200
    data = r.json()['data']
    assert data['source_status'] == 'ready'
    assert data['missing_sources'] == []

    charts = {chart['id']: chart for chart in data['charts']}
    assert 'year_revenue' in charts

    revenue_series = charts['year_revenue']['datasets'][0]['data']
    assert None not in revenue_series
    assert revenue_series == [1000.0, 2000.0, 3000.0, 4000.0]

    appointments_series = charts['year_appointments']['datasets'][0]['data']
    assert None not in appointments_series
    assert appointments_series == [1, 1, 1, 1]

    avg_check_series = charts['year_avg_check']['datasets'][0]['data']
    assert avg_check_series == [1000.0, 2000.0, 3000.0, 4000.0]

    monthly_avg_check = {
        dataset['label']: dataset['data']
        for dataset in charts['monthly_avg_check_yoy']['datasets']
    }
    assert monthly_avg_check['2023'][4] == 1000.0
    assert monthly_avg_check['2024'][5] == 2000.0
    assert monthly_avg_check['2025'][6] == 3000.0
    assert monthly_avg_check['2026'][1] == 4000.0
    # A month without completed visits has no average check rather than a zero one.
    assert monthly_avg_check['2025'][0] is None

    # This tenant has no personal-account top-ups, so the permanently zero column
    # is dropped rather than shown as a wall of nulls.
    for table_id in ('years', 'months'):
        table = next(item for item in data['tables'] if item['id'] == table_id)
        assert 'topup_revenue' not in {column['key'] for column in table['columns']}
        assert 'revenue' in {column['key'] for column in table['columns']}

    # Every visit here is a client's first, so the repeat part has no rate in any year and no charts at all.
    assert 'year_opz_first_visit_pct' in charts
    assert 'year_opz_repeat_visit_pct' not in charts
    assert 'monthly_opz_repeat_visit_pct_yoy' not in charts

    # Every chart must plot at least one real point; an all-None series reads as an empty chart.
    for chart_id, chart in charts.items():
        for dataset in chart['datasets']:
            assert any(
                value is not None for value in dataset['data']
            ), f'chart {chart_id} dataset {dataset.get("label")!r} has no plottable value'


@pytest.mark.asyncio
async def test_year_over_year_current_december_31_remains_partial(
    async_session,
    freeze_now,
):
    freeze_now(datetime(2026, 12, 31, 12, 0))
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Salon', group_id=1),
        Staff(id=1, name='Master', position='Барбер', company_id=1),
        Appointment(
            id=1,
            company_id=1,
            staff_id=1,
            date=date(2025, 1, 1),
            datetime=datetime(2025, 1, 1, 10),
            attendance=1,
        ),
        Appointment(
            id=2,
            company_id=1,
            staff_id=1,
            date=date(2025, 12, 31),
            datetime=datetime(2025, 12, 31, 10),
            attendance=1,
        ),
        Appointment(
            id=3,
            company_id=1,
            staff_id=1,
            date=date(2026, 1, 1),
            datetime=datetime(2026, 1, 1, 10),
            attendance=1,
        ),
        Appointment(
            id=4,
            company_id=1,
            staff_id=1,
            date=date(2026, 12, 31),
            datetime=datetime(2026, 12, 31, 10),
            attendance=1,
        ),
        FinancialTransaction(
            id=1,
            company_id=1,
            master_id=1,
            record_id=1,
            sold_item_type='service',
            date=datetime(2025, 1, 1, 10),
            amount=100.0,
        ),
        FinancialTransaction(
            id=2,
            company_id=1,
            master_id=1,
            record_id=3,
            sold_item_type='service',
            date=datetime(2026, 1, 1, 10),
            amount=200.0,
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

    report = await dashboard_reports.fetch_report_data(
        async_session,
        'year_over_year',
        date(2026, 12, 1),
        date(2026, 12, 31),
        allowed_company_ids=[1],
    )
    years = {row['year']: row for row in table_rows(report, 'years')}

    assert years[2025]['is_partial_year'] is False
    assert years[2026]['is_partial_year'] is True
    assert years[2026]['revenue_change_pct'] is None


@pytest.mark.asyncio
async def test_dashboard_year_over_year_empty_scope_returns_empty_actual_history(client):
    response = await client.get(
        '/dashboard/reports/data',
        params={
            'report_id': 'year_over_year',
            'start_date': '2024-12-01',
            'end_date': '2025-01-31',
        },
    )

    assert response.status_code == 200
    data = response.json()['data']
    assert data['source_status'] == 'partial'
    assert data['tables'] == []


@pytest.mark.asyncio
async def test_year_over_year_history_can_start_with_direct_revenue_only(
    async_session,
    freeze_now,
):
    freeze_now(datetime(2026, 8, 1, 12, 0))
    fact_day = date(2021, 4, 5)
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Salon', group_id=1),
        Staff(id=1, name='Master', position='Барбер', company_id=1),
        FinancialTransaction(
            id=1,
            company_id=1,
            master_id=1,
            sold_item_id=10,
            sold_item_type='goods_transaction',
            date=datetime(2021, 4, 5, 12),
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
            period_start=fact_day,
            period_end=date(2026, 8, 1),
        ))
    await async_session.commit()

    report = await dashboard_reports.fetch_report_data(
        async_session,
        'year_over_year',
        date(2026, 1, 1),
        date(2026, 1, 31),
        allowed_company_ids=[1],
    )

    assert table_rows(report, 'years')[0]['period_start'] == fact_day.isoformat()
    assert table_rows(report, 'years')[0]['revenue'] == 250.0
    assert table_rows(report, 'years')[0]['goods_revenue'] == 250.0
    assert table_rows(report, 'years')[0]['appointments'] == 0
    # No completed visits means no average check, matching the monthly rows and leaving
    # the average-check chart without a misleading zero bar.
    assert table_rows(report, 'years')[0]['avg_check'] is None


@pytest.mark.asyncio
async def test_year_over_year_history_includes_payment_before_completed_visit(
    async_session,
    freeze_now,
):
    freeze_now(datetime(2026, 8, 1, 12, 0))
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Salon', group_id=1),
        Staff(id=1, name='Master', position='Барбер', company_id=1),
        Appointment(
            id=1,
            company_id=1,
            staff_id=1,
            date=date(2024, 1, 2),
            attendance=1,
        ),
        FinancialTransaction(
            id=1,
            company_id=1,
            master_id=1,
            record_id=1,
            sold_item_id=10,
            sold_item_type='service',
            date=datetime(2023, 12, 30, 12),
            amount=100.0,
        ),
    ])
    appointment_state = SyncSourceState(
        company_id=1,
        source='appointments_detail',
        period_start=date(2023, 12, 30),
        period_end=date(2023, 12, 31),
    )
    async_session.add(appointment_state)
    for source in ('financial_transactions_detail', 'goods_transactions_detail'):
        async_session.add(SyncSourceState(
            company_id=1,
            source=source,
            period_start=date(2023, 12, 30),
            period_end=date(2026, 8, 1),
        ))
    await async_session.commit()

    report = await dashboard_reports.fetch_report_data(
        async_session,
        'year_over_year',
        date(2026, 1, 1),
        date(2026, 1, 31),
        allowed_company_ids=[1],
    )
    years = {row['year']: row for row in table_rows(report, 'years')}

    assert table_rows(report, 'years')[0]['period_start'] == '2023-12-30'
    december = next(
        row
        for row in table_rows(report, 'months')
        if row['year'] == 2023 and row['month'] == 12
    )
    assert years[2023]['source_status'] == 'partial'
    assert years[2023]['revenue'] is None
    assert december['revenue'] is None

    appointment_state.period_end = date(2026, 8, 1)
    await async_session.commit()
    covered_report = await dashboard_reports.fetch_report_data(
        async_session,
        'year_over_year',
        date(2026, 1, 1),
        date(2026, 1, 31),
        allowed_company_ids=[1],
    )
    covered_years = {row['year']: row for row in table_rows(covered_report, 'years')}
    assert covered_years[2023]['revenue'] == 100.0
    assert covered_years[2024]['appointments'] == 1


@pytest.mark.asyncio
async def test_year_over_year_masks_linked_direct_revenue_without_appointment_coverage(
    async_session,
    freeze_now,
):
    freeze_now(datetime(2026, 8, 1, 12, 0))
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Salon', group_id=1),
        Staff(id=1, name='Master', position='Барбер', company_id=1),
        Appointment(
            id=1,
            company_id=1,
            staff_id=1,
            date=date(2024, 1, 10),
            attendance=1,
        ),
        FinancialTransaction(
            id=1,
            company_id=1,
            master_id=None,
            record_id=1,
            sold_item_id=10,
            sold_item_type='goods_transaction',
            date=datetime(2024, 1, 10, 12),
            amount=100.0,
        ),
        FinancialTransaction(
            id=2,
            company_id=1,
            master_id=None,
            record_id=1,
            expense_title='Пополнение личного счета',
            sold_item_type='personal_account',
            date=datetime(2024, 1, 10, 13),
            amount=50.0,
        ),
        SyncSourceState(
            company_id=1,
            source='financial_transactions_detail',
            period_start=date(2024, 1, 10),
            period_end=date(2024, 1, 10),
        ),
        SyncSourceState(
            company_id=1,
            source='goods_transactions_detail',
            period_start=date(2024, 1, 10),
            period_end=date(2024, 1, 10),
        ),
    ])
    await async_session.commit()

    report = await dashboard_reports.fetch_report_data(
        async_session,
        'year_over_year',
        date(2026, 1, 1),
        date(2026, 1, 31),
        allowed_company_ids=[1],
    )
    annual = table_rows(report, 'years')[0]
    january = next(row for row in table_rows(report, 'months') if row['month'] == 1)

    assert annual['source_status'] == 'partial'
    assert annual['goods_revenue'] is None
    assert annual['topup_revenue'] is None
    assert annual['revenue'] is None
    assert january['goods_revenue'] is None
    assert january['topup_revenue'] is None
    assert january['revenue'] is None


@pytest.mark.asyncio
async def test_year_over_year_uses_configured_branch_scope_when_access_is_unrestricted(
    async_session,
    freeze_now,
):
    freeze_now(datetime(2026, 8, 1, 12, 0))
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Configured salon', group_id=1),
        Company(id=2, title='Unconfigured salon', group_id=1),
        Staff(id=1, name='Configured master', position='Барбер', company_id=1),
        Staff(id=2, name='Unconfigured master', position='Барбер', company_id=2),
        PortalAccount(id=1, label='Tenant', created_at=datetime(2024, 1, 1)),
        PortalBranch(portal_account_id=1, company_id=1),
        Appointment(
            id=1,
            company_id=1,
            staff_id=1,
            date=date(2024, 1, 1),
            attendance=1,
        ),
        Appointment(
            id=2,
            company_id=2,
            staff_id=2,
            date=date(2025, 1, 1),
            attendance=1,
        ),
        FinancialTransaction(
            id=1,
            company_id=1,
            master_id=1,
            record_id=1,
            sold_item_id=10,
            sold_item_type='service',
            date=datetime(2024, 1, 1, 12),
            amount=100.0,
        ),
        FinancialTransaction(
            id=2,
            company_id=2,
            master_id=2,
            record_id=2,
            sold_item_id=20,
            sold_item_type='service',
            date=datetime(2025, 1, 1, 12),
            amount=900.0,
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
            period_start=date(2024, 1, 1),
            period_end=date(2024, 12, 31),
        ))
    await async_session.commit()

    report = await dashboard_reports.fetch_report_data(
        async_session,
        'year_over_year',
        date(2025, 1, 1),
        date(2025, 1, 31),
    )

    assert [row['year'] for row in table_rows(report, 'years')] == [2024, 2025, 2026]
    years = {row['year']: row for row in table_rows(report, 'years')}
    assert years[2024]['revenue'] == 100.0
    assert years[2025]['revenue'] is None
    assert years[2026]['revenue'] is None

    overview = await dashboard_service.fetch_summary(
        async_session,
        date(2024, 1, 1),
        date(2025, 12, 31),
    )
    daily = await dashboard_service.fetch_revenue_daily(
        async_session,
        date(2024, 1, 1),
        date(2025, 12, 31),
        include_opz=False,
    )
    top_services = await dashboard_service.fetch_top_services(
        async_session,
        date(2024, 1, 1),
        date(2025, 12, 31),
    )

    assert overview['revenue']['total'] == 100.0
    assert overview['revenue']['appointments'] == 1
    assert sum(row['revenue'] for row in daily) == 100.0
    assert sum(row['appointments'] for row in daily) == 1
    assert [row['date'] for row in daily] == ['2024-01-01']
    assert [row['revenue'] for row in top_services] == [100.0]


@pytest.mark.asyncio
async def test_dashboard_year_over_year_keeps_partial_multi_company_year(async_session, freeze_now, client):
    freeze_now(datetime(2026, 8, 1, 12))
    async_session.add(Group(id=1, title='G1'))
    async_session.add_all(
        [
            Company(id=1, title='Salon 1', group_id=1),
            Company(id=2, title='Salon 2', group_id=1),
            Company(id=3, title='Unsynced salon', group_id=1),
            Staff(id=1, name='Master 1', position='Барбер', company_id=1),
            Staff(id=2, name='Master 2', position='Барбер', company_id=2),
            Appointment(id=1, company_id=1, staff_id=1, date=date(2023, 1, 1), attendance=1),
            Appointment(id=2, company_id=2, staff_id=2, date=date(2023, 1, 1), attendance=1),
            Appointment(id=3, company_id=1, staff_id=1, date=date(2024, 12, 31), attendance=1),
            Appointment(id=4, company_id=2, staff_id=2, date=date(2024, 12, 31), attendance=1),
            FinancialTransaction(
                id=1,
                company_id=1,
                master_id=1,
                record_id=1,
                sold_item_type='service',
                date=datetime(2023, 1, 1, 12),
                amount=100.0,
            ),
            FinancialTransaction(
                id=2,
                company_id=2,
                master_id=2,
                record_id=2,
                sold_item_type='service',
                date=datetime(2023, 1, 1, 12),
                amount=200.0,
            ),
            FinancialTransaction(
                id=3,
                company_id=1,
                master_id=1,
                record_id=3,
                sold_item_type='service',
                date=datetime(2024, 12, 31, 12),
                amount=300.0,
            ),
            FinancialTransaction(
                id=4,
                company_id=2,
                master_id=2,
                record_id=4,
                sold_item_type='service',
                date=datetime(2024, 12, 31, 12),
                amount=400.0,
            ),
            SyncSourceState(
                company_id=1,
                source='appointments_detail',
                period_start=date(2023, 1, 1),
                period_end=date(2024, 12, 31),
            ),
            SyncSourceState(
                company_id=1,
                source='financial_transactions_detail',
                period_start=date(2023, 1, 1),
                period_end=date(2024, 12, 31),
            ),
            SyncSourceState(
                company_id=2,
                source='appointments_detail',
                period_start=date(2023, 1, 1),
                period_end=date(2024, 12, 31),
            ),
            SyncSourceState(
                company_id=2,
                source='financial_transactions_detail',
                period_start=date(2023, 1, 1),
                period_end=date(2023, 12, 31),
            ),
            SyncSourceState(
                company_id=1,
                source='goods_transactions_detail',
                period_start=date(2023, 1, 1),
                period_end=date(2024, 12, 31),
            ),
            SyncSourceState(
                company_id=2,
                source='goods_transactions_detail',
                period_start=date(2023, 1, 1),
                period_end=date(2024, 12, 31),
            ),
        ]
    )
    await async_session.commit()

    response = await client.get(
        '/dashboard/reports/data',
        params={
            'report_id': 'year_over_year',
            'start_date': '2024-01-01',
            'end_date': '2024-12-31',
        },
    )

    assert response.status_code == 200
    data = response.json()['data']
    assert data['source_status'] == 'partial'
    assert 'financial_transactions_detail' in data['missing_sources']
    assert [row['year'] for row in table_rows(data, 'years')] == [2023, 2024, 2025, 2026]
    years = {row['year']: row for row in table_rows(data, 'years')}
    # Company 3 has no local facts or coverage and still participates in scope.
    assert years[2023]['source_status'] == 'partial'
    assert 'appointments_detail' in years[2023]['missing_components']
    assert years[2024]['revenue'] is None
    assert years[2024]['appointments'] is None
    assert years[2024]['avg_check'] is None
    assert years[2024]['source_status'] == 'partial'
    assert years[2024]['revenue_change_pct'] is None
    assert years[2025]['revenue'] is None
    assert years[2026]['revenue'] is None
    charts = {chart['id']: chart for chart in data['charts']}
    assert charts['year_revenue']['datasets'][0]['data'] == [None, None, None, None]
    assert charts['year_appointments']['datasets'][0]['data'] == [None, None, None, None]
    december_2024 = next(
        row
        for row in table_rows(data, 'months')
        if row['year'] == 2024 and row['month'] == 12
    )
    assert december_2024['revenue'] is None
    assert december_2024['appointments'] is None
    assert december_2024['source_status'] == 'partial'


@pytest.mark.asyncio
async def test_year_over_year_query_count_does_not_grow_with_history_years(
    async_session,
    freeze_now,
):
    freeze_now(datetime(2026, 8, 1, 12, 0))
    async_session.add(Group(id=1, title='G1'))
    async_session.add_all(
        [
            Company(id=1, title='Salon 1', group_id=1),
            Company(id=2, title='Salon 2', group_id=1),
            Staff(id=1, name='Master 1', position='Барбер', company_id=1),
            Staff(id=2, name='Master 2', position='Барбер', company_id=2),
            Appointment(id=1, company_id=1, staff_id=1, date=date(2025, 1, 1), attendance=1),
            Appointment(id=2, company_id=2, staff_id=2, date=date(2026, 7, 1), attendance=1),
            FinancialTransaction(
                id=1,
                company_id=1,
                master_id=1,
                record_id=1,
                sold_item_type='service',
                date=datetime(2025, 1, 1, 12),
                amount=100.0,
            ),
            FinancialTransaction(
                id=2,
                company_id=2,
                master_id=2,
                record_id=2,
                sold_item_type='service',
                date=datetime(2026, 7, 1, 12),
                amount=200.0,
            ),
        ]
    )
    for company_id in (1, 2):
        for source in (
            'appointments_detail',
            'financial_transactions_detail',
            'goods_transactions_detail',
        ):
            async_session.add(SyncSourceState(
                company_id=company_id,
                source=source,
                period_start=date(2015, 1, 1),
                period_end=date(2026, 12, 31),
            ))
    await async_session.commit()

    async def report_statements():
        count = 0

        def count_statements(*_args):
            nonlocal count
            count += 1

        event.listen(async_session.bind.sync_engine, 'before_cursor_execute', count_statements)
        try:
            data = await dashboard_reports.fetch_report_data(
                async_session,
                'year_over_year',
                date(2026, 1, 1),
                date(2026, 1, 31),
                allowed_company_ids=[1, 2],
            )
        finally:
            event.remove(async_session.bind.sync_engine, 'before_cursor_execute', count_statements)
        return count, [row['year'] for row in table_rows(data, 'years')]

    short_count, short_years = await report_statements()
    assert short_years == [2025, 2026]

    # Ten more years of history must not cost more statements. The per-request caches are
    # dropped because the data under the session changed.
    async_session.add_all([
        Appointment(id=3, company_id=1, staff_id=1, date=date(2015, 1, 1), attendance=1),
        FinancialTransaction(
            id=3,
            company_id=1,
            master_id=1,
            record_id=3,
            sold_item_type='service',
            date=datetime(2015, 1, 1, 12),
            amount=100.0,
        ),
    ])
    await async_session.commit()
    async_session.info.clear()
    long_count, long_years = await report_statements()

    assert long_years == list(range(2015, 2027))
    assert long_count == short_count


@pytest.mark.asyncio
async def test_year_over_year_opz_counts_a_returning_client_in_each_year(
    async_session,
    freeze_now,
):
    freeze_now(datetime(2026, 8, 1, 12, 0))
    async_session.add(Group(id=1, title='G1'))
    async_session.add_all([
        Company(id=1, title='Salon', group_id=1),
        Staff(id=1, name='Master', position='Барбер', company_id=1),
        Client(id=1, name='Returning client', company_id=1),
    ])
    await async_session.flush()
    async_session.add_all([
        Appointment(
            id=1,
            company_id=1,
            staff_id=1,
            client_id=1,
            date=date(2024, 1, 10),
            datetime=datetime(2024, 1, 10, 10),
            attendance=1,
        ),
        Appointment(
            id=2,
            company_id=1,
            staff_id=1,
            client_id=1,
            date=date(2024, 2, 1),
            create_date=datetime(2024, 1, 10, 12),
            attendance=0,
        ),
        Appointment(
            id=3,
            company_id=1,
            staff_id=1,
            client_id=1,
            date=date(2025, 1, 10),
            datetime=datetime(2025, 1, 10, 10),
            attendance=1,
        ),
        Appointment(
            id=4,
            company_id=1,
            staff_id=1,
            client_id=1,
            date=date(2025, 2, 1),
            create_date=datetime(2025, 1, 10, 12),
            attendance=0,
        ),
        SyncSourceState(
            company_id=1,
            source='appointments_detail',
            period_start=date(2024, 1, 1),
            period_end=date(2025, 12, 31),
        ),
        SyncSourceState(
            company_id=1,
            source='financial_transactions_detail',
            period_start=date(2024, 1, 1),
            period_end=date(2025, 12, 31),
        ),
        SyncSourceState(
            company_id=1,
            source='goods_transactions_detail',
            period_start=date(2024, 1, 1),
            period_end=date(2025, 12, 31),
        ),
    ])
    await async_session.commit()

    report = await dashboard_reports.fetch_report_data(
        async_session,
        'year_over_year',
        date(2025, 1, 1),
        date(2025, 1, 31),
        allowed_company_ids=[1],
    )
    years = {row['year']: row for row in table_rows(report, 'years')}
    overview_2024 = await dashboard_service.fetch_summary(
        async_session,
        date(2024, 1, 10),
        date(2024, 12, 31),
        company_id=1,
    )
    overview_2025 = await dashboard_service.fetch_summary(
        async_session,
        date(2025, 1, 1),
        date(2025, 2, 1),
        company_id=1,
    )

    assert years[2024]['opz_qty'] == overview_2024['visit_metrics']['opz_qty'] == 1.0
    assert years[2025]['opz_qty'] == overview_2025['visit_metrics']['opz_qty'] == 1.0
    # The 2024 visit was the client's first, the 2025 one a repeat.
    assert (years[2024]['opz_first_visit_qty'], years[2024]['opz_repeat_visit_qty']) == (1.0, 0.0)
    assert (years[2025]['opz_first_visit_qty'], years[2025]['opz_repeat_visit_qty']) == (0.0, 1.0)


@pytest.mark.asyncio
async def test_year_over_year_counts_an_opz_event_booked_on_new_years_day_in_the_new_year(
    async_session,
    freeze_now,
):
    freeze_now(datetime(2026, 8, 1, 12, 0))
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Salon', group_id=1),
        Staff(id=1, name='Master', position='Барбер', company_id=1),
        Client(id=1, name='Client', company_id=1),
        Appointment(
            id=1,
            company_id=1,
            staff_id=1,
            client_id=1,
            date=date(2024, 12, 31),
            datetime=datetime(2024, 12, 31, 10),
            attendance=1,
        ),
        Appointment(
            id=2,
            company_id=1,
            staff_id=1,
            client_id=1,
            date=date(2025, 2, 1),
            create_date=datetime(2025, 1, 1, 12),
            attendance=0,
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
            period_start=date(2024, 1, 1),
            period_end=date(2025, 12, 31),
        ))
    await async_session.commit()

    report = await dashboard_reports.fetch_report_data(
        async_session,
        'year_over_year',
        date(2025, 1, 1),
        date(2025, 1, 1),
        allowed_company_ids=[1],
    )
    years = {row['year']: row for row in table_rows(report, 'years')}
    overview = await dashboard_service.fetch_summary(
        async_session,
        date(2025, 1, 1),
        date(2025, 1, 1),
        company_id=1,
    )
    plan_fact = await _branch_plan_fact_facts(async_session, date(2025, 1, 1), date(2025, 1, 1))

    assert years[2025]['opz_qty'] == overview['visit_metrics']['opz_qty'] == 1.0
    assert years[2025]['opz_qty'] == plan_fact['opz_qty']


async def _seed_opz_history(async_session):
    async_session.add_all(_opz_client_fixtures())
    await async_session.flush()
    async_session.add_all([
        *_opz_appointments(),
        *_yoy_source_states(1, date(2024, 1, 1), date(2025, 12, 31)),
    ])
    await async_session.commit()


@pytest.mark.asyncio
async def test_year_over_year_opz_counts_each_rebooked_visit_so_months_add_up_to_the_year(
    async_session,
    freeze_now,
):
    freeze_now(REPORT_NOW_2026)
    await _seed_opz_history(async_session)

    report = await dashboard_reports.fetch_report_data(
        async_session,
        'year_over_year',
        date(2026, 1, 1),
        date(2026, 1, 31),
        allowed_company_ids=[1],
    )
    years = {row['year']: row for row in table_rows(report, 'years')}
    months = {(row['year'], row['month']): row for row in table_rows(report, 'months')}

    # The client was rebooked after two visits of 2025: two events, in their months and in the year.
    assert months[(2025, 1)]['opz_qty'] == 1.0
    assert months[(2025, 2)]['opz_qty'] == 1.0
    assert years[2025]['opz_qty'] == 2.0
    # January's anchor is the client's first visit, February's the second one.
    assert months[(2025, 1)]['opz_first_visit_qty'] == 1.0
    assert months[(2025, 1)]['opz_first_visit_pct'] == 100.0
    assert months[(2025, 1)]['opz_repeat_visit_qty'] == 0.0
    assert months[(2025, 1)]['opz_repeat_visit_pct'] is None
    assert months[(2025, 2)]['opz_repeat_visit_qty'] == 1.0
    assert months[(2025, 2)]['opz_repeat_visit_pct'] == 100.0
    assert months[(2025, 2)]['opz_first_visit_pct'] is None
    assert years[2025]['opz_first_visit_pct'] == years[2025]['opz_repeat_visit_pct'] == 100.0
    assert months[(2024, 3)]['opz_qty'] == 1.0
    assert years[2024]['opz_qty'] == 1.0
    assert months[(2025, 3)]['opz_qty'] == 0.0

    assert months[(2025, 1)]['appointments'] == 1.0
    assert months[(2025, 1)]['opz_pct'] == 100.0
    # A month without completed visits has no rate rather than a zero one.
    assert months[(2025, 3)]['opz_pct'] is None

    for year, month, first_day, last_day in (
        (2025, 1, date(2025, 1, 1), date(2025, 1, 31)),
        (2025, 2, date(2025, 2, 1), date(2025, 2, 28)),
        (2024, 3, date(2024, 3, 1), date(2024, 3, 31)),
    ):
        overview = await dashboard_service.fetch_summary(
            async_session,
            first_day,
            last_day,
            company_id=1,
        )
        assert months[(year, month)]['opz_qty'] == overview['visit_metrics']['opz_qty']
        assert months[(year, month)]['opz_pct'] == overview['visit_metrics']['opz_pct']
        for key in ('opz_first_visit_qty', 'opz_repeat_visit_qty', 'opz_first_visit_pct', 'opz_repeat_visit_pct'):
            assert months[(year, month)][key] == overview['visit_metrics'][key]


@pytest.mark.asyncio
async def test_year_over_year_masks_opz_in_year_and_month_without_hiding_revenue_and_visits(
    async_session,
    freeze_now,
):
    freeze_now(REPORT_NOW_2026)
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Salon', group_id=1),
        Staff(id=1, name='Master', position='Барбер', company_id=1),
        Client(id=1, name='Client', company_id=1),
        Client(id=2, name='Other client', company_id=1),
        Appointment(
            id=1, company_id=1, staff_id=1, client_id=1,
            date=date(2024, 12, 31), datetime=datetime(2024, 12, 31, 12), attendance=1,
        ),
        Appointment(
            id=2, company_id=1, staff_id=1, client_id=1,
            date=date(2025, 2, 1), create_date=datetime(2025, 1, 1, 10), attendance=0,
        ),
        Appointment(
            id=3, company_id=1, staff_id=1, client_id=2,
            date=date(2025, 1, 15), datetime=datetime(2025, 1, 15, 12), attendance=1,
        ),
    ])
    appointment_state = SyncSourceState(
        company_id=1,
        source='appointments_detail',
        period_start=date(2025, 1, 1),
        period_end=date(2025, 12, 31),
    )
    async_session.add(appointment_state)
    for source in ('financial_transactions_detail', 'goods_transactions_detail'):
        async_session.add(SyncSourceState(
            company_id=1,
            source=source,
            period_start=date(2025, 1, 1),
            period_end=date(2025, 12, 31),
        ))
    await async_session.commit()

    async def rows():
        report = await dashboard_reports.fetch_report_data(
            async_session,
            'year_over_year',
            date(2026, 1, 1),
            date(2026, 1, 31),
            allowed_company_ids=[1],
        )
        years = {row['year']: row for row in table_rows(report, 'years')}
        return years, {(row['year'], row['month']): row for row in table_rows(report, 'months')}

    years, months = await rows()
    # The event rests on the December 31 visit, which the appointment sync does not cover.
    january = months[(2025, 1)]
    assert january['opz_qty'] is None
    assert january['opz_pct'] is None
    for metric in reports_year_over_year.OPZ_SPLIT_METRICS:
        assert january[metric] is None, metric
    assert january['appointments'] == 1.0
    assert january['revenue'] == 0.0
    assert january['missing_components'] == ['appointments_detail']
    assert january['source_status'] == 'partial'
    assert years[2025]['opz_qty'] is None
    assert years[2025]['opz_pct'] is None
    assert years[2025]['missing_components'] == ['appointments_detail']
    assert years[2025]['source_status'] == 'partial'
    # February has no OPZ dependency of its own, so it stays complete.
    assert months[(2025, 2)]['opz_qty'] == 0.0
    assert months[(2025, 2)]['source_status'] == 'ready'

    appointment_state.period_start = date(2024, 12, 31)
    await async_session.commit()
    years, months = await rows()
    assert years[2025]['opz_qty'] == 1.0
    assert years[2025]['source_status'] == 'ready'
    assert months[(2025, 1)]['opz_qty'] == 1.0
    assert months[(2025, 1)]['opz_pct'] == 100.0
    assert months[(2025, 1)]['source_status'] == 'ready'
    # Covered, but no visits to divide by.
    assert months[(2025, 2)]['appointments'] == 0.0
    assert months[(2025, 2)]['opz_pct'] is None


@pytest.mark.asyncio
async def test_year_over_year_masks_opz_when_the_rebooked_visit_lies_beyond_the_synced_range(
    async_session,
    freeze_now,
):
    """An event is only knowable if the visit it was booked for is covered too, not just its anchor."""
    freeze_now(REPORT_NOW_2026)
    async_session.add_all([
        *_opz_client_fixtures(),
    ])
    await async_session.flush()
    async_session.add_all([
        Appointment(
            id=1, company_id=1, staff_id=1, client_id=1,
            date=date(2025, 12, 20), datetime=datetime(2025, 12, 20, 10), attendance=1,
        ),
        Appointment(
            id=2, company_id=1, staff_id=1, client_id=1,
            date=date(2026, 2, 10), create_date=datetime(2025, 12, 20, 12), attendance=0,
        ),
    ])
    states = _yoy_source_states(1, date(2025, 1, 1), date(2025, 12, 31))
    async_session.add_all(states)
    await async_session.commit()

    async def december_2025():
        report = await dashboard_reports.fetch_report_data(
            async_session, 'year_over_year', date(2026, 1, 1), date(2026, 1, 31), allowed_company_ids=[1],
        )
        year = next(row for row in table_rows(report, 'years') if row['year'] == 2025)
        month = next(
            row for row in table_rows(report, 'months') if (row['year'], row['month']) == (2025, 12)
        )
        return year, month

    year, month = await december_2025()
    for row in (year, month):
        assert row['opz_qty'] is None
        assert row['missing_components'] == ['appointments_detail']
    assert month['appointments'] == 1.0

    for state in states:
        state.period_end = date(2026, 2, 10)
    await async_session.commit()
    year, month = await december_2025()
    assert (year['opz_qty'], month['opz_qty']) == (1.0, 1.0)


@pytest.mark.asyncio
async def test_year_over_year_monthly_opz_carries_manual_top_up_except_under_staff_filter(
    async_session,
    freeze_now,
):
    freeze_now(REPORT_NOW_2026)
    await _seed_opz_history(async_session)
    async_session.add(Staff(id=2, name='Admin', position='Администратор', company_id=1, fired=0))
    await async_session.flush()
    async_session.add(ManualFactMetric(
        period_start=date(2025, 2, 1),
        period_end=date(2025, 2, 28),
        company_id=1,
        staff_id=2,
        metric_code='opz_qty',
        value=4.0,
        updated_at=datetime(2025, 2, 20, 10, 0, 0),
    ))
    await async_session.commit()

    report = await dashboard_reports.fetch_report_data(
        async_session,
        'year_over_year',
        date(2026, 1, 1),
        date(2026, 1, 31),
        allowed_company_ids=[1],
    )
    months = {(row['year'], row['month']): row for row in table_rows(report, 'months')}
    years = {row['year']: row for row in table_rows(report, 'years')}
    assert months[(2025, 1)]['opz_qty'] == 1.0
    assert months[(2025, 2)]['opz_qty'] == 5.0
    assert years[2025]['opz_qty'] == 6.0
    # The top-up belongs to neither part of the split.
    assert months[(2025, 2)]['opz_repeat_visit_qty'] == 1.0
    overview = await dashboard_service.fetch_summary(
        async_session, date(2025, 2, 1), date(2025, 2, 28), company_id=1,
    )
    assert months[(2025, 2)]['opz_qty'] == overview['visit_metrics']['opz_qty']

    # A staff filter counts by one attribution, so the barber's figures carry no top-up.
    barber_report = await dashboard_reports.fetch_report_data(
        async_session,
        'year_over_year',
        date(2026, 1, 1),
        date(2026, 1, 31),
        allowed_company_ids=[1],
        company_id=1,
        staff_id=1,
    )
    barber_months = {(row['year'], row['month']): row for row in table_rows(barber_report, 'months')}
    barber_years = {row['year']: row for row in table_rows(barber_report, 'years')}
    assert barber_months[(2025, 2)]['opz_qty'] == 1.0
    assert barber_years[2025]['opz_qty'] == 2.0
    # The administrator has no visits of their own, so a staff-filtered report has nothing to show.
    admin_report = await dashboard_reports.fetch_report_data(
        async_session,
        'year_over_year',
        date(2026, 1, 1),
        date(2026, 1, 31),
        allowed_company_ids=[1],
        company_id=1,
        staff_id=2,
    )
    assert admin_report['tables'] == []


@pytest.mark.asyncio
async def test_year_over_year_opz_charts_plot_the_yearly_and_monthly_figures(
    async_session,
    freeze_now,
):
    freeze_now(REPORT_NOW_2026)
    await _seed_opz_history(async_session)

    report = await dashboard_reports.fetch_report_data(
        async_session,
        'year_over_year',
        date(2026, 1, 1),
        date(2026, 1, 31),
        allowed_company_ids=[1],
    )
    charts = {chart['id']: chart for chart in report['charts']}
    years = [str(row['year']) for row in table_rows(report, 'years')]

    assert charts['year_opz']['labels'] == years
    assert charts['year_opz']['datasets'][0]['data'][:2] == [1.0, 2.0]
    # 2024 had no repeat visit, so it has no rate and no line on the monthly repeat chart.
    assert charts['year_opz_repeat_visit_pct']['datasets'][0]['data'][:2] == [None, 100.0]
    repeat_datasets = charts['monthly_opz_repeat_visit_pct_yoy']['datasets']
    assert [dataset['label'] for dataset in repeat_datasets] == ['2025']
    for chart_id in ('monthly_opz_yoy', 'monthly_opz_pct_yoy'):
        assert [dataset['label'] for dataset in charts[chart_id]['datasets']] == years
        assert all(len(dataset['data']) == 12 for dataset in charts[chart_id]['datasets'])
    assert charts['monthly_opz_yoy']['datasets'][1]['data'][:3] == [1.0, 1.0, 0.0]


@pytest.mark.asyncio
async def test_year_over_year_compares_opz_of_two_complete_years(async_session, freeze_now):
    freeze_now(datetime(2026, 8, 1, 12, 0))
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Salon', group_id=1),
        Staff(id=1, name='Master', position='Барбер', company_id=1),
        *[Client(id=client_id, name=f'Client {client_id}', company_id=1) for client_id in (1, 2, 3)],
    ])
    await async_session.flush()
    # (visit day, client, rebooked on the day of the visit): 2024 has 1 of 2 visits rebooked, 2025 has 2 of 3.
    visits = [
        (date(2024, 1, 1), 1, True), (date(2024, 6, 1), 2, False),
        (date(2025, 1, 1), 1, True), (date(2025, 2, 1), 1, True), (date(2025, 3, 1), 3, False),
    ]
    for number, (day, client_id, rebooked) in enumerate(visits, start=1):
        visit_at = datetime.combine(day, datetime.min.time()).replace(hour=10)
        async_session.add(Appointment(
            id=number, company_id=1, staff_id=1, client_id=client_id, date=day, datetime=visit_at, attendance=1,
        ))
        if rebooked:
            async_session.add(Appointment(
                id=100 + number, company_id=1, staff_id=1, client_id=client_id, date=date(2025, 11, number),
                create_date=visit_at.replace(hour=12), attendance=0,
            ))
    async_session.add_all(_yoy_source_states(1, date(2024, 1, 1), date(2025, 12, 31)))
    await async_session.commit()

    report = await dashboard_reports.fetch_report_data(
        async_session, 'year_over_year', date(2026, 1, 1), date(2026, 1, 31), allowed_company_ids=[1],
    )
    years = {row['year']: row for row in table_rows(report, 'years')}

    assert (years[2024]['opz_qty'], years[2024]['opz_pct']) == (1.0, 50.0)
    assert (years[2025]['opz_qty'], round(years[2025]['opz_pct'], 2)) == (2.0, 66.67)
    assert years[2024]['opz_qty_change_pct'] is None
    assert years[2025]['opz_qty_change_pct'] == 100.0  # 2 against 1
    assert years[2025]['opz_pct_change_pct'] == 33.33  # 66.67 % against 50 %
    assert years[2025]['opz_first_visit_pct_change_pct'] == -100.0  # 0 % against 50 %
    assert years[2025]['opz_repeat_visit_pct_change_pct'] is None  # 2024 had no repeat visit to compare with


@pytest.mark.asyncio
async def test_year_over_year_does_not_require_goods_movements_coverage(
    async_session,
    freeze_now,
):
    freeze_now(datetime(2026, 8, 1, 12, 0))
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Salon', group_id=1),
        Staff(id=1, name='Master', position='Барбер', company_id=1),
        Appointment(
            id=1,
            company_id=1,
            staff_id=1,
            date=date(2024, 1, 10),
            attendance=1,
        ),
        GoodTransaction(
            id=1,
            company_id=1,
            master_id=1,
            type_id=1,
            document_id=1,
            amount=-2.0,
            date=datetime(2026, 7, 20, 12),
        ),
        SyncSourceState(
            company_id=1,
            source='appointments_detail',
            period_start=date(2024, 1, 1),
            period_end=date(2026, 12, 31),
        ),
        SyncSourceState(
            company_id=1,
            source='financial_transactions_detail',
            period_start=date(2024, 1, 1),
            period_end=date(2026, 12, 31),
        ),
    ])
    await async_session.commit()

    report = await dashboard_reports.fetch_report_data(
        async_session,
        'year_over_year',
        date(2026, 1, 1),
        date(2026, 1, 31),
        allowed_company_ids=[1],
    )
    years = {row['year']: row for row in table_rows(report, 'years')}
    july_2026 = next(
        row
        for row in table_rows(report, 'months')
        if row['year'] == 2026 and row['month'] == 7
    )
    # Goods movements feed no visible figure, so a branch without that source is still fully certified.
    assert years[2026]['source_status'] == 'ready'
    assert years[2026]['missing_components'] == []
    assert july_2026['revenue'] == 0.0
    assert july_2026['source_status'] == 'ready'


@pytest.mark.asyncio
async def test_year_over_year_nonfactual_visits_do_not_advance_latest_year(
    async_session,
    freeze_now,
):
    freeze_now(datetime(2026, 8, 1, 12, 0))
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Salon', group_id=1),
        Staff(id=1, name='Master', position='Барбер', company_id=1),
        Appointment(
            id=1,
            company_id=1,
            staff_id=1,
            date=date(2024, 1, 10),
            attendance=1,
        ),
        Appointment(
            id=2,
            company_id=1,
            staff_id=1,
            date=date(2026, 6, 20),
            attendance=-1,
        ),
        Appointment(
            id=3,
            company_id=1,
            staff_id=1,
            date=date(2026, 8, 1),
            datetime=datetime(2026, 8, 1, 18),
            attendance=1,
        ),
        FinancialTransaction(
            id=1,
            company_id=1,
            master_id=1,
            record_id=3,
            sold_item_type='service',
            # The payment date is inside the retained historical window, but
            # the linked visit itself is still later than report_now.
            date=datetime(2024, 1, 10, 10),
            amount=700.0,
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
            period_start=date(2024, 1, 1),
            period_end=date(2026, 12, 31),
        ))
    await async_session.commit()

    report = await dashboard_reports.fetch_report_data(
        async_session,
        'year_over_year',
        date(2026, 1, 1),
        date(2026, 1, 31),
        allowed_company_ids=[1],
    )

    assert [row['year'] for row in table_rows(report, 'years')] == [2024, 2025, 2026]
    years = {row['year']: row for row in table_rows(report, 'years')}
    assert years[2024]['revenue'] == 0.0
    assert years[2024]['appointments'] == 1
    assert years[2025]['revenue'] == 0.0
    assert years[2026]['revenue'] == 0.0
    assert years[2026]['is_partial_year'] is True
    current_months = [
        row
        for row in table_rows(report, 'months')
        if row['year'] == 2026
    ]
    assert [row['revenue'] for row in current_months[:8]] == [0.0] * 8
    assert [row['revenue'] for row in current_months[8:]] == [None] * 4


@pytest.mark.asyncio
async def test_yoy_changes_remain_available_for_metrics_with_complete_sources(
    async_session,
    freeze_now,
):
    freeze_now(datetime(2026, 8, 1, 12))
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Salon', group_id=1),
        Staff(id=1, name='Master', position='Барбер', company_id=1),
        Appointment(id=1, company_id=1, staff_id=1, date=date(2024, 1, 1), attendance=1),
        Appointment(id=2, company_id=1, staff_id=1, date=date(2024, 12, 31), attendance=1),
        Appointment(id=3, company_id=1, staff_id=1, date=date(2025, 1, 1), attendance=1),
        Appointment(id=4, company_id=1, staff_id=1, date=date(2025, 12, 31), attendance=1),
        FinancialTransaction(
            id=1,
            company_id=1,
            master_id=1,
            record_id=1,
            sold_item_type='service',
            date=datetime(2024, 1, 1, 12),
            amount=100.0,
        ),
        FinancialTransaction(
            id=2,
            company_id=1,
            master_id=1,
            record_id=3,
            sold_item_type='service',
            date=datetime(2025, 1, 1, 12),
            amount=200.0,
        ),
        SyncSourceState(
            company_id=1,
            source='appointments_detail',
            period_start=date(2024, 1, 1),
            period_end=date(2025, 12, 31),
        ),
        SyncSourceState(
            company_id=1,
            source='financial_transactions_detail',
            period_start=date(2024, 1, 1),
            period_end=date(2024, 12, 31),
        ),
    ])
    await async_session.commit()

    report = await dashboard_reports.fetch_report_data(
        async_session,
        'year_over_year',
        date(2026, 1, 1),
        date(2026, 1, 31),
        company_id=1,
    )
    years = {row['year']: row for row in table_rows(report, 'years')}

    assert years[2024]['source_status'] == 'ready'
    assert years[2025]['source_status'] == 'partial'
    # The page prints the coverage cell as it is, so it cannot be the internal status code.
    columns = next(item for item in report['tables'] if item['id'] == 'years')['columns']
    assert 'coverage' in [column['key'] for column in columns]
    assert years[2024]['coverage'] != years[2025]['coverage']
    assert {years[2024]['coverage'], years[2025]['coverage']}.isdisjoint({'ready', 'partial'})
    # 2025 payments are not certified, so money is hidden while the visit counts stay comparable.
    assert years[2025]['revenue'] is None
    assert years[2025]['revenue_change_pct'] is None
    assert years[2025]['appointments_change_pct'] == 0.0
    assert years[2025]['avg_check_change_pct'] is None


@pytest.mark.asyncio
async def test_yoy_keeps_uncovered_current_year_unknown_after_last_fact(
    async_session,
    freeze_now,
):
    freeze_now(datetime(2026, 8, 1, 12))
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Salon', group_id=1),
        Staff(id=1, name='Master', position='Барбер', company_id=1),
        Appointment(
            id=1,
            company_id=1,
            staff_id=1,
            date=date(2025, 6, 1),
            attendance=1,
        ),
        FinancialTransaction(
            id=1,
            company_id=1,
            master_id=1,
            record_id=1,
            sold_item_type='service',
            date=datetime(2025, 6, 1, 12),
            amount=100.0,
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
            period_end=date(2025, 12, 31),
        ))
    await async_session.commit()

    report = await dashboard_reports.fetch_report_data(
        async_session,
        'year_over_year',
        date(2026, 1, 1),
        date(2026, 1, 31),
        company_id=1,
    )
    years = {row['year']: row for row in table_rows(report, 'years')}

    assert report['source_status'] == 'partial'
    assert set(years) == {2025, 2026}
    assert years[2025]['revenue'] == 100.0
    assert years[2026]['is_partial_year'] is True
    assert years[2026]['source_status'] == 'partial'
    assert years[2026]['revenue'] is None
    assert years[2026]['appointments'] is None
    assert all(
        row['revenue'] is None
        for row in table_rows(report, 'months')
        if row['year'] == 2026
    )


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_yoy_admin_scope_matches_personal_overview_and_plan_fact(
    async_session,
    freeze_now,
):
    factual_at = datetime(2026, 8, 1, 12)
    freeze_now(factual_at)
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Salon', group_id=1),
        Staff(id=1, name='Barber', position='Барбер', company_id=1),
        Staff(
            id=2,
            name='Admin',
            position='Администратор',
            company_id=1,
            user_id=500,
        ),
        Appointment(
            id=1,
            company_id=1,
            staff_id=1,
            created_user_id=500,
            date=date(2025, 1, 10),
            datetime=datetime(2025, 1, 10, 10),
            attendance=1,
        ),
        FinancialTransaction(
            id=1,
            company_id=1,
            master_id=1,
            record_id=1,
            sold_item_type='service',
            date=datetime(2025, 1, 10, 10),
            amount=500.0,
        ),
        FinancialTransaction(
            id=2,
            company_id=1,
            master_id=None,
            record_id=None,
            sold_item_type='personal_account',
            expense_title='Пополнение личного счета',
            date=datetime(2025, 2, 10, 10),
            amount=250.0,
        ),
        Appointment(
            id=2,
            company_id=1,
            staff_id=2,
            date=date(2025, 3, 10),
            datetime=datetime(2025, 3, 10, 10),
            attendance=1,
        ),
        GoodTransaction(
            id=1,
            external_id=700,
            company_id=1,
            master_id=2,
            type_id=1,
            document_id=1,
            date=datetime(2025, 3, 10, 10),
            amount=-1,
            cost=300.0,
        ),
        FinancialTransaction(
            id=3,
            company_id=1,
            master_id=None,
            sold_item_id=700,
            sold_item_type='goods_transaction',
            date=datetime(2025, 3, 10, 10),
            amount=300.0,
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

    plan_fact = await fetch_plan_fact(
        async_session,
        date(2025, 1, 1),
        date(2025, 12, 31),
        company_id=1,
        for_ratings=True,
        factual_at=factual_at,
    )
    yoy = await dashboard_reports.fetch_report_data(
        async_session,
        'year_over_year',
        date(2025, 1, 1),
        date(2025, 12, 31),
        company_id=1,
        staff_id=2,
    )

    admin_group = next(group for group in plan_fact['groups'] if group['staff_id'] == 2)
    admin_cells = {cell['code']: cell for cell in admin_group['metrics']}
    yoy_2025 = next(row for row in table_rows(yoy, 'years') if row['year'] == 2025)
    overview = await dashboard_service.fetch_summary(
        async_session,
        date(2025, 1, 1),
        date(2025, 12, 31),
        company_id=1,
        staff_id=2,
        factual_at=factual_at,
    )
    leaderboard = await dashboard_reports.fetch_report_data(
        async_session,
        'staff_leaderboard',
        date(2025, 1, 1),
        date(2025, 12, 31),
        company_id=1,
        staff_id=2,
    )

    assert 'revenue' not in admin_cells
    assert overview['revenue']['total'] == 300.0
    assert admin_cells['clients']['fact'] == 1.0
    assert yoy['calculation_scope']['mode'] == 'personal'
    assert yoy_2025['revenue'] == overview['revenue']['total'] == 300.0
    assert yoy_2025['service_revenue'] == 0.0
    assert yoy_2025['goods_revenue'] == 300.0
    assert yoy_2025['topup_revenue'] == 0.0
    assert yoy_2025['appointments'] == 1
    assert yoy_2025['avg_check'] == overview['average_check']['total'] == 300.0
    assert 'calculation_scope' not in leaderboard
    # A selected administrator has no revenue metric: no revenue card instead of a zero.
    assert leaderboard['cards'] == []


@pytest.mark.asyncio
@pytest.mark.parametrize('external_id', [900, None], ids=['matched_by_yclients_id', 'matched_by_internal_id'])
async def test_year_over_year_history_opens_at_a_service_payment_in_the_last_minute_before_the_first_visit(
    async_session,
    freeze_now,
    external_id,
):
    """The first visit is on 1 January; its payment a minute before midnight opens the year before.

    Catches a history bound that loses the payment's day at the edge, or one of the two ways a payment finds its visit.
    """
    freeze_now(REPORT_NOW_2026)
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Salon', group_id=1),
        Staff(id=1, name='Master', position='Барбер', company_id=1),
        Appointment(
            id=500, external_id=external_id, company_id=1, staff_id=1, date=date(2025, 1, 1),
            datetime=datetime(2025, 1, 1, 10), attendance=1,
        ),
        FinancialTransaction(
            id=1, company_id=1, master_id=1, record_id=external_id or 500, sold_item_id=10, sold_item_type='service',
            date=datetime(2024, 12, 31, 23, 59), amount=100.0,
        ),
        *_yoy_source_states(1, date(2024, 12, 31), date(2026, 12, 31)),
    ])
    await async_session.commit()

    report = await dashboard_reports.fetch_report_data(
        async_session, 'year_over_year', date(2026, 1, 1), date(2026, 1, 31), allowed_company_ids=[1],
    )
    years = {row['year']: row for row in table_rows(report, 'years')}

    assert report['period']['start'] == '2024-12-31'
    assert (years[2024]['revenue'], years[2024]['appointments']) == (100.0, 0)
    assert years[2025]['appointments'] == 1


async def _year_and_its_months(async_session, year):
    report = await dashboard_reports.fetch_report_data(
        async_session, 'year_over_year', date(2026, 1, 1), date(2026, 1, 31), allowed_company_ids=[1],
    )
    year_row = next(row for row in table_rows(report, 'years') if row['year'] == year)
    return year_row, {row['month']: row for row in table_rows(report, 'months') if row['year'] == year}


def _hidden_by_the_gap(row, covered_row):
    """Metrics a coverage gap blanked: known when every source is covered, `None` without it."""
    return {metric for metric, value in row.items() if value is None and covered_row.get(metric) is not None}


VISIT_FIGURES = {'appointments', 'extra_service_count', 'unique_clients', 'visits_per_client'}
MONEY_FIGURES = {'revenue', 'service_revenue', 'goods_revenue', 'topup_revenue', 'avg_check'}
# Every OPZ figure the world below has a value for: both of its visits are first visits, so "after a repeat visit"
# has no rate to hide.
OPZ_FIGURES = {'opz_qty', 'opz_pct', 'opz_first_visit_qty', 'opz_first_visit_pct', 'opz_repeat_visit_qty'}


@pytest.mark.asyncio
@pytest.mark.parametrize('gap, hidden_in_the_year, months_in_the_gap', [
    ('no_visits_source', VISIT_FIGURES | OPZ_FIGURES | MONEY_FIGURES, range(1, 13)),
    ('no_payments_source', MONEY_FIGURES, range(1, 13)),
    ('rebooked_visits_beyond_coverage', OPZ_FIGURES, (1, 2)),
])
async def test_year_over_year_hides_the_same_metrics_in_a_year_and_in_its_months(
    async_session,
    freeze_now,
    gap,
    hidden_in_the_year,
    months_in_the_gap,
):
    """What a coverage gap blanks in the yearly row it blanks in every month it reaches, and nothing more.

    Catches a metric masked for the year and forgotten for the month (the month would show a false zero), or the
    reverse.
    """
    freeze_now(REPORT_NOW_2026)
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Salon', group_id=1),
        Staff(id=1, name='Master', position='Барбер', company_id=1),
        Client(id=1, name='January', company_id=1),
        Client(id=2, name='February', company_id=1),
    ])
    await async_session.flush()
    for visit_id, client_id, month in ((1, 1, 1), (3, 2, 2)):
        visit_day = date(2025, month, 10)
        async_session.add_all([
            Appointment(
                id=visit_id, company_id=1, staff_id=1, client_id=client_id, date=visit_day,
                datetime=datetime(2025, month, 10, 10), attendance=1,
            ),
            # Rebooked on the day of the visit for a day of 2026, so the event rests on a visit of the next year.
            Appointment(
                id=visit_id + 1, company_id=1, staff_id=1, client_id=client_id, date=date(2026, month + 1, 10),
                create_date=datetime(2025, month, 10, 12), attendance=0,
            ),
            FinancialTransaction(
                id=visit_id, company_id=1, master_id=1, record_id=visit_id, sold_item_id=10,
                sold_item_type='service', date=datetime(2025, month, 10, 12), amount=1000.0,
            ),
        ])
    states = {state.source: state for state in _yoy_source_states(1, date(2025, 1, 1), date(2026, 12, 31))}
    async_session.add_all(states.values())
    await async_session.commit()
    covered_year, covered_months = await _year_and_its_months(async_session, 2025)

    if gap == 'no_visits_source':
        await async_session.delete(states['appointments_detail'])
    elif gap == 'no_payments_source':
        await async_session.delete(states['financial_transactions_detail'])
    else:
        for state in states.values():
            state.period_end = date(2025, 12, 31)
    await async_session.commit()
    year, months = await _year_and_its_months(async_session, 2025)

    assert _hidden_by_the_gap(year, covered_year) == hidden_in_the_year
    for month in range(1, 13):
        reached = hidden_in_the_year if month in months_in_the_gap else set()
        known_before = {metric for metric in reached if covered_months[month].get(metric) is not None}
        assert _hidden_by_the_gap(months[month], covered_months[month]) == known_before, month


@pytest.mark.asyncio
async def test_year_over_year_month_outside_the_history_has_no_figures_and_names_no_missing_source(
    async_session,
    freeze_now,
):
    """A month before the first record or after today is not a hole in the sync: no figures, nothing "missing"."""
    freeze_now(REPORT_NOW_2026)
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Salon', group_id=1),
        Staff(id=1, name='Master', position='Барбер', company_id=1),
        Client(id=1, name='Client', company_id=1),
    ])
    await async_session.flush()
    async_session.add_all([
        Appointment(
            id=1, company_id=1, staff_id=1, client_id=1, date=date(2025, 3, 10),
            datetime=datetime(2025, 3, 10, 10), attendance=1,
        ),
        FinancialTransaction(
            id=1, company_id=1, master_id=1, record_id=1, sold_item_id=10, sold_item_type='service',
            date=datetime(2025, 3, 10, 12), amount=1000.0,
        ),
        *_yoy_source_states(1, date(2025, 1, 1), date(2026, 12, 31)),
    ])
    await async_session.commit()

    report = await dashboard_reports.fetch_report_data(
        async_session, 'year_over_year', date(2026, 1, 1), date(2026, 1, 31), allowed_company_ids=[1],
    )
    months = {(row['year'], row['month']): row for row in table_rows(report, 'months')}
    not_figures = {'year', 'month', 'month_label', 'source_status', 'missing_components'}

    for outside in ((2025, 1), (2025, 2), (2026, 9), (2026, 12)):
        row = months[outside]
        assert {key for key, value in row.items() if key not in not_figures and value is not None} == set(), outside
        # The same columns as a month with figures: an empty month must not drop one of them.
        assert set(row) == set(months[(2025, 3)]), outside
        assert (row['source_status'], row['missing_components']) == ('partial', []), outside
    first_month = months[(2025, 3)]
    assert (first_month['revenue'], first_month['appointments'], first_month['source_status']) == (1000.0, 1.0, 'ready')


def _running_year_with_payments(async_session, payments_loaded_to: date) -> None:
    """A branch with a paid visit in 2025 and in 2026, whose payments are loaded to the given day."""
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Salon', group_id=1),
        Staff(id=1, name='Master', position='Барбер', company_id=1),
        Appointment(id=1, company_id=1, staff_id=1, date=date(2025, 3, 10), attendance=1),
        Appointment(id=2, company_id=1, staff_id=1, date=date(2026, 7, 20), attendance=1),
        FinancialTransaction(
            id=1, company_id=1, master_id=1, record_id=1, sold_item_id=10, sold_item_type='service',
            date=datetime(2025, 3, 10, 12), amount=1000.0,
        ),
        FinancialTransaction(
            id=2, company_id=1, master_id=1, record_id=2, sold_item_id=10, sold_item_type='service',
            date=datetime(2026, 7, 20, 12), amount=3000.0,
        ),
        SyncSourceState(
            company_id=1, source='appointments_detail',
            period_start=date(2025, 1, 1), period_end=date(2026, 12, 31),
        ),
        SyncSourceState(
            company_id=1, source='financial_transactions_detail',
            period_start=date(2025, 1, 1), period_end=payments_loaded_to,
        ),
    ])


async def _year_over_year(async_session) -> dict:
    return await dashboard_reports.fetch_report_data(
        async_session, 'year_over_year', date(2026, 1, 1), date(2026, 1, 31), allowed_company_ids=[1]
    )


@pytest.mark.asyncio
async def test_running_year_keeps_its_figures_while_today_is_not_loaded_yet(async_session, freeze_now):
    """Every night until the first sync of the day the sources end yesterday; the year must not go blank."""
    freeze_now(datetime(2026, 8, 2, 12, 0))
    _running_year_with_payments(async_session, payments_loaded_to=date(2026, 8, 1))
    await async_session.commit()

    report = await _year_over_year(async_session)
    years = {row['year']: row for row in table_rows(report, 'years')}
    august = next(row for row in table_rows(report, 'months') if (row['year'], row['month']) == (2026, 8))
    by_year = next(chart for chart in report['charts'] if chart['id'] == 'year_revenue')

    assert years[2026]['revenue'] == 3000.0
    assert years[2026]['avg_check'] == 3000.0
    assert by_year['datasets'][0]['data'] == [1000.0, 3000.0]
    # The row and the caption of every chart name the day the figures actually reach.
    assert years[2026]['period_end'] == '2026-08-01'
    assert all('01.08' in chart['note'] for chart in report['charts'])
    assert august['revenue'] == 0.0
    assert report['source_status'] == 'ready'


@pytest.mark.asyncio
@pytest.mark.parametrize('payments_loaded_to', [date(2025, 12, 31), date(2026, 7, 20)])
async def test_running_year_is_still_blank_when_its_payments_stopped(async_session, freeze_now, payments_loaded_to):
    """Payments that never reached the year, or stopped weeks ago, are a hole: no sum of visits without money."""
    freeze_now(datetime(2026, 8, 2, 12, 0))
    _running_year_with_payments(async_session, payments_loaded_to=payments_loaded_to)
    await async_session.commit()

    report = await _year_over_year(async_session)
    years = {row['year']: row for row in table_rows(report, 'years')}

    assert years[2025]['revenue'] == 1000.0
    assert years[2026]['revenue'] is None
    assert years[2026]['missing_components'] == ['financial_transactions_detail']
    assert report['source_status'] == 'partial'


@pytest.mark.asyncio
async def test_past_year_with_payments_cut_short_stays_blank(async_session, freeze_now):
    """Only the running year may end early: a finished year whose payments stop in June is a hole."""
    freeze_now(datetime(2027, 2, 1, 12, 0))
    _running_year_with_payments(async_session, payments_loaded_to=date(2026, 6, 30))
    await async_session.commit()

    report = await _year_over_year(async_session)
    years = {row['year']: row for row in table_rows(report, 'years')}

    assert years[2026]['revenue'] is None
    assert years[2026]['missing_components'] == ['financial_transactions_detail']


@pytest.mark.asyncio
async def test_branch_that_left_does_not_pull_back_the_day_the_running_year_reaches(async_session, freeze_now):
    """A closed branch stops syncing for good; its last loaded day must not become the year's last day."""
    freeze_now(datetime(2026, 8, 2, 12, 0))
    _running_year_with_payments(async_session, payments_loaded_to=date(2026, 8, 2))
    async_session.add_all([
        Company(id=2, title='Left', group_id=1, reporting_end_date=date(2026, 3, 31)),
        SyncSourceState(
            company_id=2, source='appointments_detail',
            period_start=date(2025, 1, 1), period_end=date(2026, 4, 10),
        ),
        SyncSourceState(
            company_id=2, source='financial_transactions_detail',
            period_start=date(2025, 1, 1), period_end=date(2026, 4, 10),
        ),
    ])
    await async_session.commit()

    report = await dashboard_reports.fetch_report_data(
        async_session, 'year_over_year', date(2026, 1, 1), date(2026, 1, 31), allowed_company_ids=[1, 2]
    )
    years = {row['year']: row for row in table_rows(report, 'years')}

    assert years[2026]['revenue'] == 3000.0
    assert years[2026]['period_end'] == '2026-08-02'
