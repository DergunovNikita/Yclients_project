"""Dashboard JSON API: the branch reporting window (`reporting_start_date` / `reporting_end_date`) on every path."""

from calendar import monthrange
from datetime import date, datetime, time

import pytest
from sqlalchemy import select

import dashboard_reports
import dashboard_service
from dashboard_service import fetch_plan_fact
from report_helpers import _yoy_source_states, table_rows
from kpi_group_admin import fetch_dashboard_services
from models import (
    AccountCatalog,
    Appointment,
    Client,
    Comment,
    Company,
    FinancialTransaction,
    GoodTransaction,
    Group,
    PlanMetric,
    ServiceCatalog,
    Staff,
    StaffSchedule,
    SyncSourceState,
)


async def _top_up_coverage(db, start, end, company_id=1):
    """`(source_status, missing_components)` the Overview reports for the period."""
    block = (await dashboard_service.fetch_summary(db, start, end, company_id=company_id))['average_check']
    return block['source_status'], block['missing_components']


@pytest.mark.asyncio
async def test_reporting_start_keeps_overview_and_year_over_year_in_agreement(
    async_session,
    monkeypatch,
):
    """The report claims one formula with Обзор and План/факт, so the cutoff must reach both.

    A cutoff applied only inside the year-over-year report would make the opening year
    contradict the main dashboard by whatever the pre-opening records sum to.
    """
    report_now = datetime(2026, 8, 1, 12, 0)
    monkeypatch.setattr(dashboard_reports, '_report_now', lambda: report_now)
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Salon', group_id=1, reporting_start_date=date(2025, 5, 1)),
        Staff(id=1, name='Master', position='Барбер', company_id=1),
    ])
    await async_session.flush()
    async_session.add_all([
        Appointment(id=1, company_id=1, staff_id=1, date=date(2025, 4, 30), attendance=1),
        Appointment(id=2, company_id=1, staff_id=1, date=date(2025, 6, 10), attendance=1),
    ])
    await async_session.flush()
    async_session.add_all(
        [
            FinancialTransaction(
                id=1,
                date=datetime(2025, 4, 30, 12),
                amount=800.0,
                record_id=1,
                sold_item_type='service',
                master_id=1,
                company_id=1,
            ),
            FinancialTransaction(
                id=2,
                date=datetime(2025, 6, 10, 12),
                amount=700.0,
                record_id=2,
                sold_item_type='service',
                master_id=1,
                company_id=1,
            ),
        ]
    )
    async_session.add_all(_yoy_source_states(1, date(2023, 1, 1), report_now.date()))
    await async_session.commit()

    summary = await dashboard_service.fetch_summary(
        async_session,
        date(2025, 1, 1),
        date(2025, 12, 31),
        company_id=1,
    )
    report = await dashboard_reports.fetch_report_data(
        async_session,
        'year_over_year',
        date(2026, 1, 1),
        date(2026, 1, 31),
        allowed_company_ids=[1],
    )
    year_2025 = next(row for row in table_rows(report, 'years') if row['year'] == 2025)

    assert summary['revenue']['total'] == 700.0
    assert summary['revenue']['appointments'] == 1
    assert year_2025['revenue'] == summary['revenue']['total']
    assert year_2025['appointments'] == summary['revenue']['appointments']
    assert year_2025['avg_check'] == summary['average_check']['total']


@pytest.mark.asyncio
async def test_reporting_start_keeps_topup_kpi_and_trend_chart_in_agreement(
    async_session,
    monkeypatch,
):
    """The revenue KPI and the trend chart under it come from different queries.

    Both are returned in one payload, so a cutoff missing from either one renders a
    headline number that contradicts the chart directly beneath it.
    """
    report_now = datetime(2026, 8, 1, 12, 0)
    monkeypatch.setattr(dashboard_reports, '_report_now', lambda: report_now)
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Salon', group_id=1, reporting_start_date=date(2025, 5, 1)),
        Staff(id=1, name='Master', position='Барбер', company_id=1),
        AccountCatalog(
            company_id=1,
            account_id=7,
            title='Личный счет клиента',
            updated_at=datetime(2025, 1, 1),
        ),
    ])
    await async_session.flush()
    async_session.add_all(
        [
            FinancialTransaction(
                id=1,
                date=datetime(2025, 4, 30, 12),
                amount=5000.0,
                account_id=7,
                master_id=1,
                sold_item_id=1,
                sold_item_type='account_replenishment',
                company_id=1,
            ),
            FinancialTransaction(
                id=2,
                date=datetime(2025, 6, 10, 12),
                amount=1000.0,
                account_id=7,
                master_id=1,
                sold_item_id=2,
                sold_item_type='account_replenishment',
                company_id=1,
            ),
        ]
    )
    await async_session.commit()

    summary = await dashboard_service.fetch_summary(
        async_session,
        date(2025, 1, 1),
        date(2025, 12, 31),
        company_id=1,
    )
    daily = await dashboard_service.fetch_revenue_daily(
        async_session,
        date(2025, 1, 1),
        date(2025, 12, 31),
        company_id=1,
    )

    assert summary['revenue']['topup_revenue'] == 1000.0
    assert summary['revenue']['total'] == 1000.0
    assert sum(float(row.get('revenue') or 0) for row in daily) == summary['revenue']['total']


@pytest.mark.asyncio
async def test_reporting_start_cuts_service_revenue_paid_across_the_boundary(
    async_session,
    monkeypatch,
):
    """A service fact needs both its visit and its payment on or after the opening.

    Revenue is bucketed by payment date but the average check is divided by visits, so
    the two anchors have to agree or the paths that sum service revenue diverge.
    """
    report_now = datetime(2026, 8, 1, 12, 0)
    monkeypatch.setattr(dashboard_reports, '_report_now', lambda: report_now)
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Salon', group_id=1, reporting_start_date=date(2025, 5, 1)),
        Staff(id=1, name='Master', position='Барбер', company_id=1),
    ])
    await async_session.flush()
    async_session.add_all([
        # Visit before the opening, settled after it — only the visit anchor drops this.
        Appointment(id=1, company_id=1, staff_id=1, date=date(2025, 4, 20), attendance=1),
        # Visit after the opening, prepaid before it — only the payment anchor drops this.
        Appointment(id=2, company_id=1, staff_id=1, date=date(2025, 6, 10), attendance=1),
        Appointment(id=3, company_id=1, staff_id=1, date=date(2025, 7, 10), attendance=1),
    ])
    await async_session.flush()
    async_session.add_all(
        [
            FinancialTransaction(
                id=1,
                date=datetime(2025, 5, 20, 12),
                amount=300.0,
                record_id=1,
                sold_item_type='service',
                master_id=1,
                company_id=1,
            ),
            FinancialTransaction(
                id=2,
                date=datetime(2025, 3, 15, 12),
                amount=500.0,
                record_id=2,
                sold_item_type='service',
                master_id=1,
                company_id=1,
            ),
            FinancialTransaction(
                id=3,
                date=datetime(2025, 7, 10, 12),
                amount=700.0,
                record_id=3,
                sold_item_type='service',
                master_id=1,
                company_id=1,
            ),
        ]
    )
    async_session.add_all(_yoy_source_states(1, date(2023, 1, 1), report_now.date()))
    await async_session.commit()

    summary = await dashboard_service.fetch_summary(
        async_session,
        date(2025, 1, 1),
        date(2025, 12, 31),
        company_id=1,
    )
    daily = await dashboard_service.fetch_revenue_daily(
        async_session,
        date(2025, 1, 1),
        date(2025, 12, 31),
        company_id=1,
    )
    report = await dashboard_reports.fetch_report_data(
        async_session,
        'year_over_year',
        date(2026, 1, 1),
        date(2026, 1, 31),
        allowed_company_ids=[1],
    )

    # Both boundary rows are dropped; only the fully post-opening 700 survives.
    assert summary['revenue']['total'] == 700.0
    assert sum(float(row.get('revenue') or 0) for row in daily) == 700.0
    # Visits follow the same rule, so the average check divides 700 by one visit.
    assert summary['revenue']['appointments'] == 2
    assert summary['average_check']['services'] == 350.0
    assert table_rows(report, 'years')[0]['period_start'] == '2025-06-10'
    assert [row['year'] for row in table_rows(report, 'years')] == [2025, 2026]
    year_2025 = table_rows(report, 'years')[0]
    assert year_2025['revenue'] == summary['revenue']['total']
    assert year_2025['source_status'] == 'ready'


@pytest.mark.asyncio
async def test_reporting_start_keeps_coverage_status_consistent_across_reports(
    async_session,
    monkeypatch,
):
    """A branch synced only from its opening must not read as degraded coverage.

    The year-over-year and Overview coverage checks are separate; if only one of them
    respects the cutoff, the same year is trustworthy in one report and partial in the other.
    """
    report_now = datetime(2026, 8, 1, 12, 0)
    monkeypatch.setattr(dashboard_reports, '_report_now', lambda: report_now)
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Salon', group_id=1, reporting_start_date=date(2025, 5, 1)),
        Staff(id=1, name='Master', position='Барбер', company_id=1),
    ])
    await async_session.flush()
    async_session.add(
        Appointment(id=1, company_id=1, staff_id=1, date=date(2025, 6, 10), attendance=1)
    )
    await async_session.flush()
    async_session.add(FinancialTransaction(
        id=1,
        date=datetime(2025, 6, 10, 12),
        amount=700.0,
        record_id=1,
        sold_item_type='service',
        master_id=1,
        company_id=1,
    ))
    # Synced only from the opening date, never from before it.
    async_session.add(SyncSourceState(
        company_id=1,
        source=dashboard_service.PERSONAL_ACCOUNT_SOURCE,
        period_start=date(2025, 5, 1),
        period_end=report_now.date(),
    ))
    await async_session.commit()

    assert await _top_up_coverage(async_session, date(2025, 1, 1), date(2025, 12, 31)) == ('ready', [])

    # A period the branch entirely predates is not certified either.
    assert await _top_up_coverage(async_session, date(2024, 1, 1), date(2024, 12, 31)) == (
        'partial', ['personal_account_topups'],
    )

    # The clamp must not degenerate into "always ready": a gap that starts after the
    # reporting start is still a gap.
    state = (await async_session.execute(
        select(SyncSourceState).where(SyncSourceState.company_id == 1)
    )).scalars().one()
    state.period_start = date(2025, 8, 1)
    await async_session.commit()
    assert await _top_up_coverage(async_session, date(2025, 1, 1), date(2025, 12, 31)) == (
        'partial', ['personal_account_topups'],
    )


@pytest.mark.asyncio
async def test_reporting_start_keeps_pre_opening_direct_revenue_out_of_years_and_bounds(
    async_session,
    monkeypatch,
):
    """Goods and top-up revenue carry no visit, so they are cut on their payment date.

    They are also what the report derives its own start from, so a missed cutoff here
    both invents whole pre-opening years and fills them with revenue.
    """
    report_now = datetime(2026, 8, 1, 12, 0)
    monkeypatch.setattr(dashboard_reports, '_report_now', lambda: report_now)
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Old branch', group_id=1),
        Company(id=2, title='New branch', group_id=1, reporting_start_date=date(2025, 5, 1)),
        Staff(id=1, name='Master 1', position='Барбер', company_id=1),
        Staff(id=2, name='Master 2', position='Барбер', company_id=2),
        AccountCatalog(company_id=2, account_id=7, title='Личный счет клиента', updated_at=datetime(2025, 1, 1)),
    ])
    await async_session.flush()
    async_session.add_all([
        Appointment(id=1, company_id=1, staff_id=1, date=date(2024, 2, 1), attendance=1),
        Appointment(id=2, company_id=2, staff_id=2, date=date(2025, 6, 10), attendance=1),
    ])
    await async_session.flush()
    async_session.add_all(
        [
            FinancialTransaction(
                id=1,
                date=datetime(2024, 2, 1, 12),
                amount=100.0,
                record_id=1,
                sold_item_type='service',
                master_id=1,
                company_id=1,
            ),
            FinancialTransaction(
                id=3,
                date=datetime(2025, 6, 10, 12),
                amount=700.0,
                record_id=2,
                sold_item_type='service',
                master_id=2,
                company_id=2,
            ),
            # The older branch keeps 2024 in the report, so these pre-opening direct payments
            # of the newer branch fall inside a reported year and only the cutoff removes them.
            FinancialTransaction(
                id=4,
                date=datetime(2025, 3, 1, 12),
                amount=900.0,
                account_id=7,
                master_id=2,
                sold_item_id=4,
                sold_item_type='account_replenishment',
                company_id=2,
            ),
            FinancialTransaction(
                id=5,
                date=datetime(2025, 4, 1, 12),
                amount=600.0,
                master_id=2,
                sold_item_id=5,
                sold_item_type='goods_transaction',
                company_id=2,
            ),
        ]
    )
    async_session.add(
        GoodTransaction(
            id=1,
            company_id=2,
            master_id=2,
            type_id=1,
            document_id=1,
            date=datetime(2025, 4, 1, 12),
            amount=3.0,
            cost=300.0,
        )
    )
    for company_id in (1, 2):
        async_session.add_all(
            _yoy_source_states(company_id, date(2023, 1, 1), report_now.date())
        )
    await async_session.commit()

    report = await dashboard_reports.fetch_report_data(
        async_session,
        'year_over_year',
        date(2026, 1, 1),
        date(2026, 1, 31),
        allowed_company_ids=[1, 2],
    )

    # The scope opens with the older branch, not with the newer branch's pre-opening money.
    assert table_rows(report, 'years')[0]['period_start'] == '2024-02-01'
    assert sum(row['revenue'] or 0 for row in table_rows(report, 'years')) == 800.0
    year_2025 = next(row for row in table_rows(report, 'years') if row['year'] == 2025)
    assert year_2025['revenue'] == 700.0
    assert year_2025['topup_revenue'] == 0.0
    assert year_2025['goods_revenue'] == 0.0


@pytest.mark.asyncio
async def test_reporting_start_certifies_the_opening_year_of_a_branch_synced_from_it(
    async_session,
    monkeypatch,
):
    """A branch synced from exactly its opening must have its opening year certified.

    The year is only partly covered by sync, and a payment settled after the opening for
    a pre-opening visit must not widen the appointment coverage the year demands.
    """
    report_now = datetime(2026, 8, 1, 12, 0)
    monkeypatch.setattr(dashboard_reports, '_report_now', lambda: report_now)
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Salon', group_id=1, reporting_start_date=date(2025, 5, 1)),
        Staff(id=1, name='Master', position='Барбер', company_id=1),
    ])
    await async_session.flush()
    async_session.add_all([
        Appointment(id=1, company_id=1, staff_id=1, date=date(2025, 4, 20), attendance=1),
        Appointment(id=2, company_id=1, staff_id=1, date=date(2025, 6, 10), attendance=1),
    ])
    await async_session.flush()
    async_session.add_all(
        [
            FinancialTransaction(
                id=1,
                date=datetime(2025, 7, 5, 12),
                amount=400.0,
                record_id=1,
                sold_item_type='service',
                master_id=1,
                company_id=1,
            ),
            FinancialTransaction(
                id=2,
                date=datetime(2025, 6, 10, 12),
                amount=700.0,
                record_id=2,
                sold_item_type='service',
                master_id=1,
                company_id=1,
            ),
        ]
    )
    # Synced from the opening date only — never from the start of 2025.
    async_session.add_all(
        _yoy_source_states(1, date(2025, 5, 1), report_now.date())
    )
    await async_session.commit()

    report = await dashboard_reports.fetch_report_data(
        async_session,
        'year_over_year',
        date(2026, 1, 1),
        date(2026, 1, 31),
        allowed_company_ids=[1],
    )
    year_2025 = next(row for row in table_rows(report, 'years') if row['year'] == 2025)

    assert year_2025['source_status'] == 'ready'
    assert year_2025['missing_components'] == []
    assert year_2025['revenue'] == 700.0
    assert year_2025['appointments'] == 1


@pytest.mark.asyncio
async def test_reporting_start_clamps_coverage_for_a_branch_opened_mid_year(
    async_session,
    monkeypatch,
):
    """A branch opening inside a reported year is only asked for coverage from its opening.

    The year's period start comes from the older branch, so without a per-branch clamp
    the newer branch would look under-synced and blank the year for the whole tenant.
    """
    report_now = datetime(2026, 8, 1, 12, 0)
    monkeypatch.setattr(dashboard_reports, '_report_now', lambda: report_now)
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Old branch', group_id=1),
        Company(id=2, title='New branch', group_id=1, reporting_start_date=date(2025, 6, 1)),
        Staff(id=1, name='Master 1', position='Барбер', company_id=1),
        Staff(id=2, name='Master 2', position='Барбер', company_id=2),
    ])
    await async_session.flush()
    async_session.add_all([
        Appointment(id=1, company_id=1, staff_id=1, date=date(2025, 2, 4), attendance=1),
        Appointment(id=2, company_id=2, staff_id=2, date=date(2025, 7, 4), attendance=1),
    ])
    await async_session.flush()
    async_session.add_all(
        [
            FinancialTransaction(
                id=1,
                date=datetime(2025, 2, 4, 12),
                amount=100.0,
                record_id=1,
                sold_item_type='service',
                master_id=1,
                company_id=1,
            ),
            FinancialTransaction(
                id=2,
                date=datetime(2025, 7, 4, 12),
                amount=300.0,
                record_id=2,
                sold_item_type='service',
                master_id=2,
                company_id=2,
            ),
        ]
    )
    async_session.add_all(_yoy_source_states(1, date(2025, 1, 1), report_now.date()))
    # Branch 2 synced from its opening, which is inside the reported year.
    async_session.add_all(_yoy_source_states(2, date(2025, 6, 1), report_now.date()))
    await async_session.commit()

    report = await dashboard_reports.fetch_report_data(
        async_session,
        'year_over_year',
        date(2026, 1, 1),
        date(2026, 1, 31),
        allowed_company_ids=[1, 2],
    )
    year_2025 = next(row for row in table_rows(report, 'years') if row['year'] == 2025)

    assert year_2025['source_status'] == 'ready'
    assert year_2025['missing_components'] == []
    assert year_2025['revenue'] == 400.0
    assert year_2025['appointments'] == 2


@pytest.mark.asyncio
async def test_reporting_start_trims_breakdown_cards_client_blocks_and_staff_facts(
    async_session,
    monkeypatch,
):
    """Cards and blocks rendered beside the trimmed KPIs must be trimmed as well.

    The record-count cards, the client blocks and the per-staff plan/fact revenue each
    come from their own query, so any one of them missing the cutoff shows a number that
    contradicts the panel next to it.
    """
    report_now = datetime(2026, 8, 1, 12, 0)
    monkeypatch.setattr(dashboard_reports, '_report_now', lambda: report_now)
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Salon', group_id=1, reporting_start_date=date(2025, 5, 1)),
        Staff(id=1, name='Master', position='Барбер', company_id=1),
        Staff(id=2, name='Admin', position='Администратор', company_id=1, user_id=500),
        Client(id=1, name='Before', company_id=1),
        Client(id=2, name='After', company_id=1),
        AccountCatalog(company_id=1, account_id=7, title='Личный счет клиента', updated_at=datetime(2025, 1, 1)),
    ])
    await async_session.flush()
    async_session.add_all([
        Appointment(
            id=1, company_id=1, staff_id=1, client_id=1, date=date(2025, 4, 20), attendance=1, created_user_id=500,
        ),
        Appointment(
            id=2, company_id=1, staff_id=1, client_id=2, date=date(2025, 6, 10), attendance=1, created_user_id=500,
        ),
    ])
    await async_session.flush()
    async_session.add_all(
        [
            FinancialTransaction(
                id=1,
                date=datetime(2025, 4, 20, 12),
                amount=900.0,
                account_id=7,
                master_id=1,
                sold_item_id=1,
                sold_item_type='account_replenishment',
                company_id=1,
            ),
            FinancialTransaction(
                id=2,
                date=datetime(2025, 6, 10, 12),
                amount=300.0,
                account_id=7,
                master_id=1,
                sold_item_id=2,
                sold_item_type='account_replenishment',
                company_id=1,
            ),
            FinancialTransaction(
                id=3,
                date=datetime(2025, 4, 20, 14),
                amount=800.0,
                master_id=1,
                sold_item_id=3,
                sold_item_type='goods_transaction',
                company_id=1,
            ),
            FinancialTransaction(
                id=4,
                date=datetime(2025, 6, 10, 14),
                amount=200.0,
                master_id=1,
                sold_item_id=4,
                sold_item_type='goods_transaction',
                company_id=1,
            ),
            Comment(id=1, company_id=1, master_id=1, date=datetime(2025, 4, 20, 13), rating=5.0, text='before'),
            Comment(id=2, company_id=1, master_id=1, date=datetime(2025, 6, 10, 13), rating=4.0, text='after'),
        ]
    )
    async_session.add_all(
        [
            GoodTransaction(
                id=1,
                company_id=1,
                master_id=1,
                type_id=1,
                document_id=1,
                date=datetime(2025, 4, 20, 15),
                amount=2.0,
                cost=200.0,
            ),
            GoodTransaction(
                id=2,
                company_id=1,
                master_id=1,
                type_id=1,
                document_id=2,
                date=datetime(2025, 6, 10, 15),
                amount=1.0,
                cost=100.0,
            ),
        ]
    )
    await async_session.commit()

    # Upstream would happily return untrimmed counts; a period reaching behind the
    # cutoff must not use them.
    async def untrimmed_record_stats(*args, **kwargs):
        return {'total': 2, 'cancelled': 0, 'completed': 2, 'incomplete': 0}

    monkeypatch.setattr(
        dashboard_service.yclients_analytics, 'fetch_record_stats', untrimmed_record_stats
    )
    breakdown = await dashboard_service.fetch_appointments_breakdown(
        async_session, date(2025, 1, 1), date(2025, 12, 31), company_id=1, factual_at=report_now,
    )
    assert breakdown['completed'] == 1
    assert breakdown['total'] == 1
    # Once a scope has a cutoff every period of that scope counts the same way, so a
    # subset period can never report more records than the period containing it.
    subset = await dashboard_service.fetch_appointments_breakdown(
        async_session, date(2025, 6, 1), date(2025, 12, 31), company_id=1, factual_at=report_now,
    )
    assert subset['total'] <= breakdown['total']
    assert subset['completed'] <= breakdown['completed']

    summary = await dashboard_service.fetch_summary(
        async_session,
        date(2025, 1, 1),
        date(2025, 12, 31),
        company_id=1,
    )
    assert summary['visit_metrics']['unique_clients'] == 1
    assert summary['revenue']['topup_revenue'] == 300.0
    assert summary['revenue']['goods_revenue'] == 200.0
    # The client blocks are separate queries from the visit KPI above.
    assert summary['visit_metrics']['client_visit_frequency']['total_clients'] == 1
    # A client whose only visit predates the opening is not a new client of this branch.
    assert summary['visit_metrics']['new_clients'] == 1

    operations = await dashboard_reports.fetch_report_data(
        async_session,
        'bookings_dynamics',
        date(2025, 1, 1),
        date(2025, 12, 31),
        allowed_company_ids=[1],
    )
    assert sum(row['records'] for row in table_rows(operations, 'staff_records')) == 1
    assert sum(row['records'] for row in table_rows(operations, 'periods')) == 1

    # Plan/fact must not credit a barber with revenue the branch does not report:
    # the 200 goods sale plus the 300 top-up, never the pre-opening 800 and 900.
    plan_fact = await fetch_plan_fact(async_session, date(2025, 1, 1), date(2025, 12, 31), company_id=1)
    staff_cells = {
        group['title']: {cell['code']: cell['fact'] for cell in group['metrics']} for group in plan_fact['groups']
    }
    assert staff_cells['Master']['revenue'] == 500.0
    # The administrator is credited only with the visit the branch reports.
    assert staff_cells['Admin']['clients'] == 1.0

    nps = await dashboard_reports.fetch_report_data(
        async_session,
        'nps_dashboard',
        date(2025, 1, 1),
        date(2025, 12, 31),
        allowed_company_ids=[1],
    )
    reviews = next(card for card in nps['cards'] if card['label'] == 'Отзывов')
    assert reviews['value'] == 1

    # Churn counts lost clients from the same trimmed visit history, so a client whose
    # only visit predates the opening is not a client of this branch at all.
    churn = await dashboard_reports.fetch_report_data(
        async_session,
        'losses_by_staff',
        date(2025, 1, 1),
        date(2025, 12, 31),
        allowed_company_ids=[1],
    )
    assert sum(row['clients'] for row in table_rows(churn, 'churn_by_staff')) == 1


@pytest.mark.asyncio
async def test_reporting_start_excludes_pre_opening_goods_and_opz(
    async_session,
    monkeypatch,
):
    """Goods sales and OPZ rebooking anchors respect the cutoff too.

    OPZ counts a rebooking against the visit that anchors it; anchoring on an excluded
    visit would inflate opz_pct, whose denominator is the trimmed visit count.
    """
    report_now = datetime(2026, 8, 1, 12, 0)
    monkeypatch.setattr(dashboard_reports, '_report_now', lambda: report_now)
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Salon', group_id=1, reporting_start_date=date(2025, 5, 1)),
        Staff(id=1, name='Master', position='Барбер', company_id=1),
        Client(id=1, name='Cut off', company_id=1),
        Client(id=2, name='Counted', company_id=1),
    ])
    await async_session.flush()
    async_session.add_all(
        [
            # An OPZ event needs the rebooking created on the visit day or the day after.
            # Client 1's anchor visit sits before the cutoff, so the rebooking loses its
            # anchor; client 2 is the control that proves the fixture can produce an event.
            Appointment(
                id=1,
                company_id=1,
                staff_id=1,
                client_id=1,
                date=date(2025, 4, 30),
                attendance=1,
                create_date=datetime(2025, 4, 1, 10),
            ),
            Appointment(
                id=2,
                company_id=1,
                staff_id=1,
                client_id=1,
                date=date(2025, 7, 1),
                attendance=1,
                create_date=datetime(2025, 5, 1, 10),
            ),
            Appointment(
                id=3,
                company_id=1,
                staff_id=1,
                client_id=2,
                date=date(2025, 6, 10),
                attendance=1,
                create_date=datetime(2025, 6, 1, 10),
            ),
            Appointment(
                id=4,
                company_id=1,
                staff_id=1,
                client_id=2,
                date=date(2025, 8, 1),
                attendance=1,
                create_date=datetime(2025, 6, 11, 10),
            ),
        ]
    )
    async_session.add_all(
        [
            GoodTransaction(
                id=1,
                company_id=1,
                master_id=1,
                type_id=1,
                document_id=1,
                date=datetime(2025, 4, 20, 12),
                amount=3.0,
                cost=300.0,
            ),
            GoodTransaction(
                id=2,
                company_id=1,
                master_id=1,
                type_id=1,
                document_id=2,
                date=datetime(2025, 6, 20, 12),
                amount=2.0,
                cost=200.0,
            ),
        ]
    )
    async_session.add_all(_yoy_source_states(1, date(2023, 1, 1), report_now.date()))
    await async_session.commit()

    year_report = await dashboard_reports.fetch_report_data(
        async_session,
        'year_over_year',
        date(2026, 1, 1),
        date(2026, 1, 31),
        allowed_company_ids=[1],
    )
    year_2025 = next(row for row in table_rows(year_report, 'years') if row['year'] == 2025)
    # Only client 2's rebooking survives; client 1's anchor visit is before the cutoff.
    assert year_2025['opz_qty'] == 1.0
    overview = await dashboard_service.fetch_summary(
        async_session, date(2025, 1, 1), date(2025, 12, 31), allowed_company_ids=[1], factual_at=report_now,
    )
    assert overview['visit_metrics']['opz_qty'] == 1.0

    goods_report = await dashboard_reports.fetch_report_data(
        async_session,
        'goods_dynamics',
        date(2025, 1, 1),
        date(2025, 12, 31),
        allowed_company_ids=[1],
    )
    units = next(card for card in goods_report['cards'] if card['label'] == 'Единиц продано')
    assert units['value'] == 2.0


@pytest.mark.asyncio
async def test_reporting_start_does_not_blank_years_a_branch_predates(
    async_session,
    monkeypatch,
):
    """A later-opened branch must not drag earlier years of the whole tenant to partial.

    The branch contributes no facts before its reporting start, so demanding sync
    coverage from before it would blank a year it simply did not exist for.
    """
    report_now = datetime(2026, 8, 1, 12, 0)
    monkeypatch.setattr(dashboard_reports, '_report_now', lambda: report_now)
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Old branch', group_id=1),
        Company(id=2, title='New branch', group_id=1, reporting_start_date=date(2025, 1, 1)),
        Staff(id=1, name='Master 1', position='Барбер', company_id=1),
        Staff(id=2, name='Master 2', position='Барбер', company_id=2),
    ])
    await async_session.flush()
    async_session.add_all([
        Appointment(id=1, company_id=1, staff_id=1, date=date(2024, 3, 4), attendance=1),
        Appointment(id=2, company_id=2, staff_id=2, date=date(2025, 3, 4), attendance=1),
    ])
    await async_session.flush()
    async_session.add_all(
        [
            FinancialTransaction(
                id=1,
                date=datetime(2024, 3, 4, 12),
                amount=100.0,
                record_id=1,
                sold_item_type='service',
                master_id=1,
                company_id=1,
            ),
            FinancialTransaction(
                id=2,
                date=datetime(2025, 3, 4, 12),
                amount=300.0,
                record_id=2,
                sold_item_type='service',
                master_id=2,
                company_id=2,
            ),
        ]
    )
    async_session.add_all(_yoy_source_states(1, date(2024, 1, 1), report_now.date()))
    # Branch 2 opened in 2025 and is deliberately left with no sync state at all: a year
    # the branch did not exist for must not be read as missing coverage.
    await async_session.commit()

    report = await dashboard_reports.fetch_report_data(
        async_session,
        'year_over_year',
        date(2026, 1, 1),
        date(2026, 1, 31),
        allowed_company_ids=[1, 2],
    )
    years = {row['year']: row for row in table_rows(report, 'years')}

    assert years[2024]['source_status'] == 'ready'
    assert years[2024]['missing_components'] == []
    assert years[2024]['revenue'] == 100.0
    assert years[2024]['appointments'] == 1


@pytest.mark.asyncio
async def test_year_over_year_reporting_start_trims_pre_opening_history(
    async_session,
    monkeypatch,
):
    """A branch carrying upstream records from before it opened starts at its opening.

    Upstream keeps bookings from a previous location on the same YClients id, so
    without the cutoff the report would open years before the branch existed.
    """
    report_now = datetime(2026, 8, 1, 12, 0)
    monkeypatch.setattr(dashboard_reports, '_report_now', lambda: report_now)
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Salon', group_id=1, reporting_start_date=date(2025, 5, 1)),
        Staff(id=1, name='Master', position='Барбер', company_id=1),
    ])
    await async_session.flush()
    async_session.add_all([
        Appointment(id=1, company_id=1, staff_id=1, date=date(2023, 3, 4), attendance=1),
        Appointment(id=2, company_id=1, staff_id=1, date=date(2025, 4, 30), attendance=1),
        Appointment(id=3, company_id=1, staff_id=1, date=date(2025, 6, 10), attendance=1),
    ])
    await async_session.flush()
    async_session.add_all(
        [
            FinancialTransaction(
                id=1,
                date=datetime(2023, 3, 4, 12),
                amount=900.0,
                record_id=1,
                sold_item_type='service',
                master_id=1,
                company_id=1,
            ),
            FinancialTransaction(
                id=2,
                date=datetime(2025, 4, 30, 12),
                amount=800.0,
                record_id=2,
                sold_item_type='service',
                master_id=1,
                company_id=1,
            ),
            FinancialTransaction(
                id=3,
                date=datetime(2025, 6, 10, 12),
                amount=700.0,
                record_id=3,
                sold_item_type='service',
                master_id=1,
                company_id=1,
            ),
        ]
    )
    async_session.add_all(_yoy_source_states(1, date(2023, 1, 1), report_now.date()))
    await async_session.commit()

    report = await dashboard_reports.fetch_report_data(
        async_session,
        'year_over_year',
        date(2026, 1, 1),
        date(2026, 1, 31),
        allowed_company_ids=[1],
    )

    assert table_rows(report, 'years')[0]['period_start'] == '2025-06-10'
    assert [row['year'] for row in table_rows(report, 'years')] == [2025, 2026]
    year_2025 = table_rows(report, 'years')[0]
    assert year_2025['revenue'] == 700.0
    assert year_2025['appointments'] == 1
    assert year_2025['avg_check'] == 700.0

    months_2025 = {
        row['month']: row
        for row in table_rows(report, 'months')
        if row['year'] == 2025
    }
    assert months_2025[4]['revenue'] is None
    assert months_2025[6]['revenue'] == 700.0


@pytest.mark.asyncio
async def test_year_over_year_reporting_start_cuts_each_branch_separately(
    async_session,
    monkeypatch,
):
    """In a multi-branch scope every branch is cut at its own opening, not the earliest one."""
    report_now = datetime(2026, 8, 1, 12, 0)
    monkeypatch.setattr(dashboard_reports, '_report_now', lambda: report_now)
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Old branch', group_id=1, reporting_start_date=date(2024, 1, 1)),
        Company(id=2, title='New branch', group_id=1, reporting_start_date=date(2025, 1, 1)),
        Staff(id=1, name='Master 1', position='Барбер', company_id=1),
        Staff(id=2, name='Master 2', position='Барбер', company_id=2),
    ])
    await async_session.flush()
    async_session.add_all([
        Appointment(id=1, company_id=1, staff_id=1, date=date(2024, 3, 4), attendance=1),
        Appointment(id=2, company_id=2, staff_id=2, date=date(2024, 3, 4), attendance=1),
        Appointment(id=3, company_id=2, staff_id=2, date=date(2025, 3, 4), attendance=1),
    ])
    await async_session.flush()
    async_session.add_all(
        [
            FinancialTransaction(
                id=1,
                date=datetime(2024, 3, 4, 12),
                amount=100.0,
                record_id=1,
                sold_item_type='service',
                master_id=1,
                company_id=1,
            ),
            FinancialTransaction(
                id=2,
                date=datetime(2024, 3, 4, 12),
                amount=500.0,
                record_id=2,
                sold_item_type='service',
                master_id=2,
                company_id=2,
            ),
            FinancialTransaction(
                id=3,
                date=datetime(2025, 3, 4, 12),
                amount=300.0,
                record_id=3,
                sold_item_type='service',
                master_id=2,
                company_id=2,
            ),
        ]
    )
    for company_id in (1, 2):
        async_session.add_all(
            _yoy_source_states(company_id, date(2024, 1, 1), report_now.date())
        )
    await async_session.commit()

    report = await dashboard_reports.fetch_report_data(
        async_session,
        'year_over_year',
        date(2026, 1, 1),
        date(2026, 1, 31),
        allowed_company_ids=[1, 2],
    )

    years = {row['year']: row for row in table_rows(report, 'years')}
    assert table_rows(report, 'years')[0]['period_start'] == '2024-03-04'
    # Branch 2 opened in 2025, so its 2024 payment stays out of the shared 2024 row.
    assert years[2024]['revenue'] == 100.0
    assert years[2024]['appointments'] == 1
    assert years[2025]['revenue'] == 300.0
    assert years[2025]['appointments'] == 1


@pytest.mark.asyncio
async def test_year_over_year_without_reporting_start_keeps_full_history(
    async_session,
    monkeypatch,
):
    report_now = datetime(2026, 8, 1, 12, 0)
    monkeypatch.setattr(dashboard_reports, '_report_now', lambda: report_now)
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Salon', group_id=1),
        Staff(id=1, name='Master', position='Барбер', company_id=1),
    ])
    await async_session.flush()
    async_session.add(
        Appointment(id=1, company_id=1, staff_id=1, date=date(2023, 3, 4), attendance=1)
    )
    await async_session.flush()
    async_session.add(FinancialTransaction(
        id=1,
        date=datetime(2023, 3, 4, 12),
        amount=900.0,
        record_id=1,
        sold_item_type='service',
        master_id=1,
        company_id=1,
    ))
    async_session.add_all(
        _yoy_source_states(1, date(2023, 1, 1), report_now.date())
    )
    await async_session.commit()

    report = await dashboard_reports.fetch_report_data(
        async_session,
        'year_over_year',
        date(2026, 1, 1),
        date(2026, 1, 31),
        allowed_company_ids=[1],
    )

    assert table_rows(report, 'years')[0]['period_start'] == '2023-03-04'
    assert table_rows(report, 'years')[0]['year'] == 2023
    assert table_rows(report, 'years')[0]['revenue'] == 900.0


@pytest.mark.asyncio
async def test_reporting_end_keeps_history_and_drops_facts_after_the_handover(
    async_session,
    monkeypatch,
):
    """A branch that left the tenant keeps its history and stops contributing new facts.

    Deleting the branch would take the history with it, so the cutoff has to be a date —
    and it has to reach Обзор and the year-over-year report alike, or the same year reads
    differently on two screens.
    """
    report_now = datetime(2026, 8, 1, 12, 0)
    monkeypatch.setattr(dashboard_reports, '_report_now', lambda: report_now)
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(
            id=1,
            title='Salon',
            group_id=1,
            reporting_start_date=date(2025, 5, 1),
            reporting_end_date=date(2025, 8, 31),
        ),
        Staff(id=1, name='Master', position='Барбер', company_id=1),
    ])
    await async_session.flush()
    async_session.add_all([
        Appointment(id=1, company_id=1, staff_id=1, date=date(2025, 6, 10), attendance=1),
        Appointment(id=2, company_id=1, staff_id=1, date=date(2025, 9, 5), attendance=1),
    ])
    await async_session.flush()
    async_session.add_all(
        [
            FinancialTransaction(
                id=1,
                date=datetime(2025, 6, 10, 12),
                amount=700.0,
                record_id=1,
                sold_item_type='service',
                master_id=1,
                company_id=1,
            ),
            FinancialTransaction(
                id=2,
                date=datetime(2025, 9, 5, 12),
                amount=900.0,
                record_id=2,
                sold_item_type='service',
                master_id=1,
                company_id=1,
            ),
        ]
    )
    async_session.add_all(_yoy_source_states(1, date(2023, 1, 1), report_now.date()))
    await async_session.commit()

    summary = await dashboard_service.fetch_summary(
        async_session,
        date(2025, 1, 1),
        date(2025, 12, 31),
        company_id=1,
    )
    history = await dashboard_service.fetch_summary(
        async_session,
        date(2025, 6, 1),
        date(2025, 6, 30),
        company_id=1,
    )
    report = await dashboard_reports.fetch_report_data(
        async_session,
        'year_over_year',
        date(2026, 1, 1),
        date(2026, 1, 31),
        allowed_company_ids=[1],
    )
    year_2025 = next(row for row in table_rows(report, 'years') if row['year'] == 2025)

    assert summary['revenue']['total'] == 700.0
    assert summary['revenue']['appointments'] == 1
    assert year_2025['revenue'] == summary['revenue']['total']
    # The months the branch did belong to the tenant still report exactly what they did.
    assert history['revenue']['total'] == 700.0
    assert history['revenue']['appointments'] == 1


@pytest.mark.asyncio
async def test_reporting_end_cuts_service_revenue_paid_across_the_boundary(
    async_session,
    monkeypatch,
):
    """A service fact needs both its visit and its payment on or before the last day.

    Same two anchors as the opening cutoff: revenue is bucketed by payment date and the
    average check is divided by visits, so a payment settled after the handover must not
    keep a visit that the handover already dropped, or the reverse.
    """
    report_now = datetime(2026, 8, 1, 12, 0)
    monkeypatch.setattr(dashboard_reports, '_report_now', lambda: report_now)
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Salon', group_id=1, reporting_end_date=date(2025, 8, 31)),
        Staff(id=1, name='Master', position='Барбер', company_id=1),
    ])
    await async_session.flush()
    async_session.add_all([
        # Visit before the handover, settled after it — only the payment anchor drops this.
        Appointment(id=1, company_id=1, staff_id=1, date=date(2025, 8, 20), attendance=1),
        # Visit after the handover, prepaid before it — only the visit anchor drops this.
        Appointment(id=2, company_id=1, staff_id=1, date=date(2025, 9, 10), attendance=1),
        Appointment(id=3, company_id=1, staff_id=1, date=date(2025, 7, 10), attendance=1),
        Appointment(id=4, company_id=1, staff_id=1, date=date(2025, 8, 31), attendance=1),
    ])
    await async_session.flush()
    async_session.add_all(
        [
            FinancialTransaction(
                id=1,
                date=datetime(2025, 9, 20, 12),
                amount=300.0,
                record_id=1,
                sold_item_type='service',
                master_id=1,
                company_id=1,
            ),
            FinancialTransaction(
                id=2,
                date=datetime(2025, 8, 15, 12),
                amount=500.0,
                record_id=2,
                sold_item_type='service',
                master_id=1,
                company_id=1,
            ),
            FinancialTransaction(
                id=3,
                date=datetime(2025, 7, 10, 12),
                amount=700.0,
                record_id=3,
                sold_item_type='service',
                master_id=1,
                company_id=1,
            ),
            # Payment columns are timestamps: an afternoon on the closing day is still inside
            # a window whose bound is that same day.
            FinancialTransaction(
                id=4,
                date=datetime(2025, 8, 31, 14, 30),
                amount=400.0,
                record_id=4,
                sold_item_type='service',
                master_id=1,
                company_id=1,
            ),
        ]
    )
    async_session.add_all(_yoy_source_states(1, date(2023, 1, 1), report_now.date()))
    await async_session.commit()

    summary = await dashboard_service.fetch_summary(
        async_session,
        date(2025, 1, 1),
        date(2025, 12, 31),
        company_id=1,
    )
    daily = await dashboard_service.fetch_revenue_daily(
        async_session,
        date(2025, 1, 1),
        date(2025, 12, 31),
        company_id=1,
    )

    # Both boundary rows are dropped; the pre-handover 700 and the closing day's 400 stay.
    assert summary['revenue']['total'] == 1100.0
    assert sum(float(row.get('revenue') or 0) for row in daily) == 1100.0
    # Visits follow the same rule, so the average check divides 1100 by three visits.
    assert summary['revenue']['appointments'] == 3
    assert round(summary['average_check']['services'], 2) == 366.67


@pytest.mark.asyncio
async def test_reporting_end_cuts_each_branch_separately(async_session):
    """One branch leaving must not trim the branches that stayed."""
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Stays', group_id=1),
        Company(id=2, title='Leaves', group_id=1, reporting_end_date=date(2025, 8, 31)),
        Staff(id=1, name='Master', position='Барбер', company_id=1),
        Staff(id=2, name='Other', position='Барбер', company_id=2),
    ])
    await async_session.flush()
    async_session.add_all([
        Appointment(id=1, company_id=1, staff_id=1, date=date(2025, 9, 5), attendance=1),
        Appointment(id=2, company_id=2, staff_id=2, date=date(2025, 9, 5), attendance=1),
    ])
    await async_session.flush()
    async_session.add_all(
        [
            FinancialTransaction(
                id=1,
                date=datetime(2025, 9, 5, 12),
                amount=700.0,
                record_id=1,
                sold_item_type='service',
                master_id=1,
                company_id=1,
            ),
            FinancialTransaction(
                id=2,
                date=datetime(2025, 9, 5, 12),
                amount=900.0,
                record_id=2,
                sold_item_type='service',
                master_id=2,
                company_id=2,
            ),
        ]
    )
    await async_session.commit()

    network = await dashboard_service.fetch_summary(
        async_session,
        date(2025, 9, 1),
        date(2025, 9, 30),
        allowed_company_ids=[1, 2],
    )

    assert network['revenue']['total'] == 700.0
    assert network['revenue']['appointments'] == 1


@pytest.mark.asyncio
async def test_reporting_end_drops_the_plan_of_a_departed_branch(async_session, client):
    """The plan is trimmed with the facts, or the network reads a miss it never made.

    Facts after the handover stop counting; a plan left standing for the same month would
    be measured against zero and pull the whole network's execution down with it.
    """
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Stays', group_id=1),
        Company(id=2, title='Leaves', group_id=1, reporting_end_date=date(2025, 8, 31)),
    ])
    await async_session.flush()
    async_session.add_all([
        PlanMetric(
            period_start=date(2025, month, 1),
            period_end=date(2025, month, monthrange(2025, month)[1]),
            company_id=company_id,
            metric_code='revenue',
            value=value,
            updated_at=datetime(2025, month, 1, 10, 0, 0),
        )
        for company_id, month, value in (
            (1, 8, 1000.0), (2, 8, 500.0), (1, 9, 1000.0), (2, 9, 500.0)
        )
    ])
    await async_session.commit()

    august = await client.get(
        '/dashboard/widget/plan_fact',
        params={'start_date': '2025-08-01', 'end_date': '2025-08-31'},
    )
    september = await client.get(
        '/dashboard/widget/plan_fact',
        params={'start_date': '2025-09-01', 'end_date': '2025-09-30'},
    )

    def groups(response):
        return {g['title'] for g in response.json()['data']['groups']}

    def revenue_plan(response, title):
        group = next(g for g in response.json()['data']['groups'] if g['title'] == title)
        return next(c['plan'] for c in group['metrics'] if c['code'] == 'revenue')

    # The month the branch was still ours keeps both plans and the network sum of them.
    assert revenue_plan(august, 'Leaves') == 500.0
    assert revenue_plan(august, 'Сеть') == 1500.0
    # After the handover the branch has no row at all, and the network counts only the
    # branch that stayed: an empty line under the network total is not worth showing.
    assert 'Leaves' not in groups(september)
    assert revenue_plan(september, 'Сеть') == 1000.0


@pytest.mark.asyncio
async def test_reporting_end_takes_the_branch_out_of_the_staff_and_service_lists(async_session):
    """The employee filter sits next to the branch filter and has to agree with it.

    The service catalogue has no period of its own, so it asks the other half of the same
    question: is the branch the tenant's today.
    """
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Stays', group_id=1),
        Company(id=2, title='Left', group_id=1, reporting_end_date=date(2025, 8, 31)),
        Staff(id=1, name='Stays Barber', position='Барбер', company_id=1, fired=0),
        Staff(id=2, name='Left Barber', position='Барбер', company_id=2, fired=0),
    ])
    await async_session.flush()
    async_session.add_all([
        ServiceCatalog(
            company_id=1, service_id=10, title='Stays Haircut', is_active=True,
            updated_at=datetime(2025, 8, 1, 10, 0, 0),
        ),
        ServiceCatalog(
            company_id=2, service_id=20, title='Left Haircut', is_active=True,
            updated_at=datetime(2025, 8, 1, 10, 0, 0),
        ),
    ])
    await async_session.commit()

    august = await dashboard_service.fetch_staff(
        async_session, start=date(2025, 8, 1), end=date(2025, 8, 31)
    )
    september = await dashboard_service.fetch_staff(
        async_session, start=date(2025, 9, 1), end=date(2025, 9, 30)
    )
    unscoped = await dashboard_service.fetch_staff(async_session)
    services = await fetch_dashboard_services(async_session)

    assert {row['name'] for row in august} == {'Stays Barber', 'Left Barber'}
    assert {row['name'] for row in september} == {'Stays Barber'}
    # Without a period the whole scope is listed: staff administration is not a report.
    assert {row['name'] for row in unscoped} == {'Stays Barber', 'Left Barber'}
    assert {row['title'] for row in services['rows']} == {'Stays Haircut'}


@pytest.mark.asyncio
async def test_reporting_end_does_not_demand_sync_coverage_past_the_handover(async_session):
    """Syncing stops when the branch leaves, so coverage must stop being demanded there.

    Without the clamp the period straddling the handover reads partial forever: the state
    can never grow past the last day the branch was synced.
    """
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Salon', group_id=1, reporting_end_date=date(2025, 8, 31)),
        Staff(id=1, name='Master', position='Барбер', company_id=1),
    ])
    await async_session.flush()
    async_session.add(
        Appointment(id=1, company_id=1, staff_id=1, date=date(2025, 8, 10), attendance=1)
    )
    await async_session.flush()
    async_session.add(SyncSourceState(
        company_id=1,
        source=dashboard_service.PERSONAL_ACCOUNT_SOURCE,
        period_start=date(2025, 1, 1),
        period_end=date(2025, 8, 31),
    ))
    await async_session.commit()

    assert await _top_up_coverage(async_session, date(2025, 8, 1), date(2025, 9, 30)) == ('ready', [])

    # A period entirely past the handover certifies nothing: its zeroes are not facts.
    assert await _top_up_coverage(async_session, date(2025, 9, 1), date(2025, 9, 30)) == (
        'partial', ['personal_account_topups'],
    )

    # The clamp must not degenerate into "always ready": a gap inside the window is a gap.
    state = (await async_session.execute(
        select(SyncSourceState).where(SyncSourceState.company_id == 1)
    )).scalars().one()
    state.period_end = date(2025, 7, 31)
    await async_session.commit()
    assert await _top_up_coverage(async_session, date(2025, 8, 1), date(2025, 9, 30)) == (
        'partial', ['personal_account_topups'],
    )


@pytest.mark.asyncio
async def test_schedule_coverage_uses_first_appointment_when_reporting_start_is_missing(async_session):
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Salon', group_id=1),
        Staff(id=1, name='Barber', position='Барбер', company_id=1),
        Staff(id=2, name='Admin', position='Администратор', company_id=1),
        Appointment(
            id=1,
            company_id=1,
            staff_id=1,
            date=date(2025, 1, 10),
            datetime=datetime(2025, 1, 10, 12),
            attendance=1,
        ),
        StaffSchedule(staff_id=2, company_id=1, date=date(2025, 1, 10), slot_from=time(10), slot_to=time(22)),
    ])
    source = SyncSourceState(
        company_id=1,
        source=dashboard_service.STAFF_SCHEDULE_SOURCE,
        period_start=date(2025, 1, 9),
        period_end=date(2025, 1, 31),
    )
    async_session.add(source)
    await async_session.commit()

    def has_schedule_gap(plan_fact):
        return any(item['code'] == 'staff_schedule_coverage' for item in plan_fact['diagnostics'])

    window = (date(2020, 1, 1), date(2025, 1, 31))
    # Schedules are needed from the day before the first visit; the empty years before it are not a gap.
    covered = await fetch_plan_fact(async_session, *window, company_id=1, factual_at=datetime(2025, 2, 1))

    source.period_start = date(2025, 1, 10)
    await async_session.commit()
    async_session.info.clear()
    late_start = await fetch_plan_fact(async_session, *window, company_id=1, factual_at=datetime(2025, 2, 1))

    assert not has_schedule_gap(covered)
    assert has_schedule_gap(late_start)
