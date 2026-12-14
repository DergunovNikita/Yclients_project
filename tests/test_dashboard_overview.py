"""Dashboard JSON API: the Overview and bundle, money visibility, reports on Overview numbers, services catalog."""

from calendar import monthrange
from datetime import date, datetime, timedelta

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import insert, select

from clock import utcnow
import api
import auth_deps
import dashboard_filters
import dashboard_reports
import dashboard_routes
import dashboard_service
import reports_goods
import reports_team
from auth_scope import AccessContext
from conftest import issue_access_token, session_override
from dashboard_service import fetch_plan_fact
from report_helpers import _branch_plan_fact_facts, get_summary, table_rows
from helpers import cached_password_hash
from api import app
from kpi_group_admin import save_service_management
from kpi_helpers import extra_service, kpi_group
from models import (
    KPI_OPEN_END,
    AccountCatalog,
    Appointment,
    Client,
    Company,
    FinancialTransaction,
    GoodCatalog,
    GoodCategoryCatalog,
    GoodTransaction,
    Group,
    PortalAccount,
    KpiGroupService,
    PortalAuditEvent,
    PortalBranch,
    PortalUser,
    PortalUserBranch,
    ServiceCatalog,
    Staff,
    SyncSourceState,
    Transaction,
)


def _paid_service_revenue_filter_rows() -> list[FinancialTransaction]:
    return [
        FinancialTransaction(
            id=1,
            date=datetime(2025, 1, 10, 12, 0, 0),
            amount=1000.0,
            record_id=1,
            sold_item_type='service',
            master_id=1,
            company_id=1,
        ),
        FinancialTransaction(
            id=2,
            date=datetime(2025, 1, 11, 12, 0, 0),
            amount=500.0,
            record_id=2,
            sold_item_type='service',
            master_id=1,
            company_id=1,
        ),
        FinancialTransaction(
            id=3,
            date=datetime(2025, 1, 10, 12, 0, 0),
            amount=600.0,
            record_id=1,
            sold_item_type='goods_transaction',
            master_id=1,
            company_id=1,
        ),
        FinancialTransaction(
            id=4,
            date=datetime(2025, 1, 10, 12, 0, 0),
            amount=-200.0,
            record_id=1,
            sold_item_type='service',
            master_id=1,
            company_id=1,
        ),
        FinancialTransaction(
            id=5,
            date=datetime(2025, 2, 1, 12, 0, 0),
            amount=300.0,
            record_id=1,
            sold_item_type='service',
            master_id=1,
            company_id=1,
        ),
    ]


# Everything `average_check` may still carry once `revenue` is hidden: per-visit averages,
# counts and status strings. Kept as an allow-list on purpose — a new currency field in
# `_average_check_block` must be classified before it can reach a revenue-restricted role, and
# a deny-list of today's four names would not notice a fifth.
MONEY_FREE_AVERAGE_CHECK_KEYS = {
    'appointments',
    'completed_appointments',
    'denominator',
    'extra_services',
    'extra_services_change_pct',
    'goods',
    'goods_change_pct',
    'missing_components',
    'services',
    'services_change_pct',
    'source_status',
    'total',
    'total_change_pct',
    'unique_clients',
}


# With revenue hidden the `revenue` summary block keeps only the counts behind the Overview's count cards.
MONEY_FREE_REVENUE_BLOCK_KEYS = {
    'appointments',
    'appointments_change_pct',
    'extra_service_count',
    'extra_service_count_change_pct',
    'goods_count',
    'goods_count_change_pct',
    'service_count',
    'service_count_change_pct',
    'unique_clients',
    'unique_clients_change_pct',
}


def assert_revenue_block_is_counts_only(summary):
    assert set(summary.get('revenue') or {}) <= MONEY_FREE_REVENUE_BLOCK_KEYS, sorted(summary.get('revenue') or {})


@pytest.mark.asyncio
async def test_dashboard_client_reports_are_aggregated_without_client_pii(async_session, client):
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    async_session.add(Staff(id=1, name='Master', position='Барбер', company_id=1))
    async_session.add_all([
        Client(id=1, name='Alice Personal', phone='+100000001', company_id=1),
        Client(id=2, name='Bob Personal', phone='+100000002', company_id=1),
        Client(id=3, name='Carol Personal', phone='+100000003', company_id=1),
    ])
    await async_session.flush()
    async_session.add_all([
        Appointment(id=1, company_id=1, staff_id=1, client_id=1, date=date(2025, 1, 10), attendance=1),
        Appointment(id=2, company_id=1, staff_id=1, client_id=2, date=date(2024, 12, 20), attendance=1),
        Appointment(id=3, company_id=1, staff_id=1, client_id=2, date=date(2025, 1, 11), attendance=1),
        Appointment(id=4, company_id=1, staff_id=1, client_id=3, date=date(2024, 6, 1), attendance=1),
    ])
    await async_session.commit()

    recency = await client.get(
        '/dashboard/reports/data',
        params={
            'report_id': 'new_vs_returning_cross',
            'start_date': '2025-01-01',
            'end_date': '2025-01-31',
        },
    )
    churn = await client.get(
        '/dashboard/reports/data',
        params={
            'report_id': 'revenue_at_risk',
            'start_date': '2025-01-01',
            'end_date': '2025-01-31',
        },
    )

    assert recency.status_code == 200
    recency_data = recency.json()['data']
    assert recency_data['source_status'] == 'ready'
    assert recency_data['cards'][1]['value'] == 1
    assert recency_data['cards'][3]['value'] == 1

    assert churn.status_code == 200
    assert churn.json()['data']['tables'][0]['id'] == 'churn_by_month'

    combined_payload = recency.text + churn.text
    assert 'Alice Personal' not in combined_payload
    assert 'Bob Personal' not in combined_payload
    assert 'Carol Personal' not in combined_payload
    assert '+100000001' not in combined_payload
    assert '+100000002' not in combined_payload
    assert '+100000003' not in combined_payload


@pytest.mark.asyncio
async def test_dashboard_client_reports_revenue_uses_paid_service_rows(async_session, client):
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    async_session.add(Staff(id=1, name='Master', position='Барбер', company_id=1))
    async_session.add_all([
        Client(id=1, name='Paying Client', company_id=1),
        Client(id=2, name='No Payment Client', company_id=1),
        Client(id=3, name='Payment Only Client', company_id=1),
    ])
    await async_session.flush()
    async_session.add_all([
        Appointment(id=1, company_id=1, staff_id=1, client_id=1, date=date(2025, 1, 10), attendance=1),
        Appointment(id=2, company_id=1, staff_id=1, client_id=1, date=date(2025, 1, 11), attendance=1),
        Appointment(id=3, company_id=1, staff_id=1, client_id=2, date=date(2025, 1, 12), attendance=1),
        Appointment(id=4, company_id=1, staff_id=1, client_id=3, date=date(2024, 12, 20), attendance=1),
    ])
    await async_session.flush()
    async_session.add_all([
        *(
            row
            for row in _paid_service_revenue_filter_rows()
            if row.sold_item_type != 'goods_transaction'
        ),
        AccountCatalog(
            company_id=1,
            account_id=99,
            title='Бонусный счет',
            updated_at=datetime(2025, 1, 1),
        ),
        FinancialTransaction(
            id=6,
            date=datetime(2025, 1, 20, 12),
            amount=700.0,
            record_id=4,
            sold_item_type='service',
            master_id=1,
            company_id=1,
        ),
        FinancialTransaction(
            id=7,
            date=datetime(2025, 1, 20, 13),
            amount=9000.0,
            record_id=1,
            sold_item_type='service',
            master_id=1,
            account_id=99,
            company_id=1,
        ),
    ])
    await async_session.commit()

    r = await client.get(
        '/dashboard/reports/data',
        params={'report_id': 'top_clients_pareto', 'start_date': '2025-01-01', 'end_date': '2025-01-31'},
    )

    assert r.status_code == 200
    data = r.json()['data']
    card_values = [card['value'] for card in data['cards']]
    assert card_values[:3] == [3, 3, 2200.0]
    assert card_values[3] == pytest.approx(2200.0 / 3)
    # Buckets follow the whole history of the clients who visited in the period, like the Overview.
    # The client who only paid in the period for an earlier visit is not one of them: their revenue
    # sits on its own row instead of inflating a bucket.
    frequency_by_bucket = {row['bucket']: row for row in table_rows(data, 'visit_frequency')}
    assert '0 визитов' not in frequency_by_bucket
    assert frequency_by_bucket['1 визит']['clients'] == 1
    assert frequency_by_bucket['1 визит']['revenue'] == 0.0
    assert frequency_by_bucket['2-3 визита']['clients'] == 1
    assert frequency_by_bucket['2-3 визита']['revenue'] == 1500.0
    assert frequency_by_bucket['Оплатили визиты прошлых периодов']['clients'] == 1
    assert frequency_by_bucket['Оплатили визиты прошлых периодов']['revenue'] == 700.0

    overview = await dashboard_service.fetch_summary(
        async_session,
        date(2025, 1, 1),
        date(2025, 1, 31),
        company_id=1,
    )
    plan_fact = await _branch_plan_fact_facts(async_session, date(2025, 1, 1), date(2025, 1, 31))
    assert data['cards'][2]['value'] == overview['revenue']['service_revenue'] == 2200.0
    assert data['cards'][2]['value'] == plan_fact['revenue']


@pytest.mark.asyncio
async def test_dashboard_staff_efficiency_revenue_uses_paid_service_rows(async_session, client):
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    async_session.add_all([
        Staff(id=1, name='Master', position='Барбер', company_id=1),
        Staff(id=2, name='Payment only master', position='Барбер', company_id=1),
        Client(id=1, name='Client', company_id=1),
        Client(id=2, name='Payment only client', company_id=1),
    ])
    await async_session.flush()
    async_session.add_all([
        Appointment(id=1, company_id=1, staff_id=1, client_id=1, date=date(2025, 1, 10), attendance=1),
        Appointment(id=2, company_id=1, staff_id=1, client_id=1, date=date(2025, 1, 11), attendance=1),
        Appointment(id=3, company_id=1, staff_id=2, client_id=2, date=date(2024, 12, 20), attendance=1),
    ])
    await async_session.flush()
    async_session.add_all([
        *(
            row
            for row in _paid_service_revenue_filter_rows()
            if row.sold_item_type != 'goods_transaction'
        ),
        AccountCatalog(
            company_id=1,
            account_id=99,
            title='Бонусный счет',
            updated_at=datetime(2025, 1, 1),
        ),
        FinancialTransaction(
            id=10,
            date=datetime(2025, 1, 10, 13, 0),
            amount=9999.0,
            record_id=1,
            sold_item_type='service',
            master_id=1,
            account_id=99,
            company_id=1,
        ),
        FinancialTransaction(
            id=11,
            date=datetime(2025, 1, 20, 12),
            amount=700.0,
            record_id=3,
            sold_item_type='service',
            master_id=2,
            company_id=1,
        ),
    ])
    await async_session.commit()

    r = await client.get(
        '/dashboard/reports/data',
        params={'report_id': 'staff_efficiency', 'start_date': '2025-01-01', 'end_date': '2025-01-31'},
    )

    assert r.status_code == 200
    data = r.json()['data']
    rows = table_rows(data, 'staff')
    assert rows == [
        {
            'staff_id': 1,
            'staff_name': 'Master',
            'company_title': 'Salon',
            'appointments': 2,
            'completed': 2,
            'clients': 1,
            'revenue': 1500.0,
            'avg_check': 750.0,
        },
        {
            'staff_id': 2,
            'staff_name': 'Payment only master',
            'company_title': 'Salon',
            'appointments': 0,
            'completed': 0,
            'clients': 0,
            'revenue': 700.0,
            # Paid in the period for a visit outside it: no completed visit here, so no average either.
            'avg_check': None,
        },
    ]
    overview = await dashboard_service.fetch_summary(
        async_session,
        date(2025, 1, 1),
        date(2025, 1, 31),
        company_id=1,
    )
    plan_fact = await _branch_plan_fact_facts(async_session, date(2025, 1, 1), date(2025, 1, 31))
    assert data['cards'][2]['value'] == overview['revenue']['service_revenue'] == 2200.0
    assert data['cards'][2]['value'] == plan_fact['revenue']


@pytest.mark.asyncio
async def test_goods_report_revenue_matches_paid_overview_component(async_session, client):
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    async_session.add(Staff(id=1, name='Master', position='Барбер', company_id=1))
    async_session.add(
        Appointment(
            id=1,
            company_id=1,
            staff_id=1,
            date=date(2025, 1, 10),
            attendance=1,
        )
    )
    async_session.add_all([
        GoodCatalog(
            company_id=1,
            good_id=10,
            title='Помада',
            updated_at=datetime(2025, 1, 1),
        ),
        GoodTransaction(
            id=1,
            document_id=50,
            type_id=1,
            good_id=10,
            good_title='Помада',
            amount=-2.0,
            cost=3.0,
            master_id=1,
            company_id=1,
            date=datetime(2025, 1, 10, 12, 0),
        ),
        FinancialTransaction(
            id=1,
            date=datetime(2025, 1, 10, 12, 0),
            amount=2400.0,
            record_id=1,
            sold_item_id=1,
            sold_item_type='goods_transaction',
            master_id=None,
            company_id=1,
        ),
    ])
    await async_session.commit()

    response = await client.get(
        '/dashboard/reports/data',
        params={
            'report_id': 'goods_dynamics',
            'start_date': '2025-01-01',
            'end_date': '2025-01-31',
            'company_id': 1,
            'granularity': 'month',
        },
    )

    assert response.status_code == 200
    data = response.json()['data']
    cards = {card['label']: card['value'] for card in data['cards']}
    assert cards['Выручка товаров'] == 2400.0
    assert cards['Единиц продано'] == 2.0
    tables = {table['id']: table['rows'] for table in data['tables']}
    assert tables['goods'] == [{
        'title': 'Помада',
        'branches': 1,
        'sales_count': 1,
        'units': 2.0,
        'revenue': 2400.0,
    }]
    assert tables['goods_by_staff'] == [{
        'seller_key': '1:1',
        'staff_id': 1,
        'staff_name': 'Master',
        'company_title': 'Salon',
        'sales_count': 1,
        'revenue': 2400.0,
    }]
    overview = await dashboard_service.fetch_summary(
        async_session,
        date(2025, 1, 1),
        date(2025, 1, 31),
        company_id=1,
    )
    assert cards['Выручка товаров'] == overview['revenue']['goods_revenue']


@pytest.mark.asyncio
async def test_service_breakdowns_use_the_overview_physical_account_filter(async_session):
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(portal_account_id=1, id=1, title='Salon', group_id=1),
        Staff(id=1, name='Master', position='Барбер', company_id=1),
        AccountCatalog(
            company_id=1,
            account_id=1,
            title='Наличные',
            updated_at=datetime(2025, 1, 1),
        ),
        AccountCatalog(
            company_id=1,
            account_id=2,
            title='Бонусный счет',
            updated_at=datetime(2025, 1, 1),
        ),
    ])
    await async_session.flush()
    async_session.add_all([
        Appointment(
            id=1,
            company_id=1,
            staff_id=1,
            date=date(2025, 1, 10),
            attendance=1,
        ),
        Transaction(
            id=1,
            appointment_id=1,
            service_id=10,
            service_title='Воск',
            amount=1,
            company_id=1,
        ),
        ServiceCatalog(
            company_id=1,
            service_id=10,
            title='Воск',
            updated_at=datetime(2025, 1, 1),
        ),
        *extra_service(1, 10),
        FinancialTransaction(
            id=1,
            company_id=1,
            account_id=1,
            record_id=1,
            sold_item_id=10,
            sold_item_type='service',
            master_id=1,
            date=datetime(2025, 1, 10, 12, 0),
            amount=100.0,
        ),
        FinancialTransaction(
            id=2,
            company_id=1,
            account_id=2,
            record_id=1,
            sold_item_id=10,
            sold_item_type='service',
            master_id=1,
            date=datetime(2025, 1, 10, 12, 1),
            amount=900.0,
        ),
    ])
    await async_session.commit()

    top_services = await dashboard_service.fetch_top_services(
        async_session, date(2025, 1, 1), date(2025, 1, 31), company_id=1
    )
    extra_services = await dashboard_service.fetch_top_services(
        async_session, date(2025, 1, 1), date(2025, 1, 31), company_id=1, limit=None, only_extra=True
    )
    ratings = await fetch_plan_fact(
        async_session, date(2025, 1, 1), date(2025, 1, 31), company_id=1, for_ratings=True,
    )
    leaderboard_extra_revenue = ratings['staff_leaderboards']['extra_services_barber_rankings']['sum']

    assert len(top_services) == 1
    assert top_services[0]['revenue'] == 100.0
    assert len(extra_services) == 1
    assert extra_services[0]['revenue'] == 100.0
    assert [(row['staff_id'], row['sum']) for row in leaderboard_extra_revenue] == [(1, 100.0)]


@pytest.mark.asyncio
async def test_dashboard_bundle_requires_api_key(monkeypatch, client):
    monkeypatch.setattr(auth_deps, 'API_KEY', 'k')

    r = await client.get(
        '/dashboard/bundle',
        params={'start_date': '2025-01-01', 'end_date': '2025-01-31'},
    )
    assert r.status_code == 401
    r2 = await client.get(
        '/dashboard/bundle',
        params={'start_date': '2025-01-01', 'end_date': '2025-01-31'},
        headers={'X-API-Key': 'k'},
    )
    assert r2.status_code == 200
    body = r2.json()
    assert body['success'] is True
    assert 'summary' in body['data']
    assert 'revenue_daily' in body['data']
    assert 'top_services' in body['data']
    assert 'extra_services' in body['data']
    assert 'plan_fact' not in body['data']

    monkeypatch.setattr(auth_deps, 'API_KEY', '')


@pytest.mark.asyncio
async def test_platform_admin_dashboard_bundle_requires_selected_tenant(async_session, monkeypatch, client):
    monkeypatch.setattr(auth_deps, 'AUTH_REQUIRE_LOGIN', True)
    async_session.add(Group(id=1, title='Group'))
    async_session.add(Company(id=1, title='Tenant A Branch', group_id=1))
    async_session.add(Company(id=2, title='Tenant B Branch', group_id=1))
    async_session.add(PortalAccount(id=1, label='Tenant A', created_at=utcnow()))
    async_session.add(PortalAccount(id=2, label='Tenant B', created_at=utcnow()))
    async_session.add(PortalBranch(portal_account_id=1, company_id=1))
    async_session.add(PortalBranch(portal_account_id=2, company_id=2))
    async_session.add(
        PortalUser(
            id=900,
            portal_account_id=None,
            email='platform.dashboard@example.com',
            password_hash=cached_password_hash('Platform12345!'),
            full_name='Platform Admin',
            role='platform_admin',
            is_active=True,
            email_verified_at=utcnow(),
            created_at=utcnow(),
        )
    )
    await async_session.commit()

    token = await issue_access_token(async_session, 900, 'platform_admin')
    headers = {'Authorization': f'Bearer {token}'}
    missing_tenant = await client.get(
        '/dashboard/bundle',
        params={'start_date': '2026-06-01', 'end_date': '2026-06-21'},
        headers=headers,
    )
    selected_tenant = await client.get(
        '/dashboard/bundle',
        params={'start_date': '2026-06-01', 'end_date': '2026-06-21'},
        headers={**headers, 'X-Portal-Account-Id': '2'},
    )

    monkeypatch.setattr(auth_deps, 'AUTH_REQUIRE_LOGIN', False)

    assert missing_tenant.status_code == 403
    assert missing_tenant.json()['detail'] == 'No branch access assigned'
    assert selected_tenant.status_code == 200
    assert selected_tenant.json()['data']['summary']['period'] == {
        'start': '2026-06-01',
        'end': '2026-06-21',
    }


@pytest.mark.asyncio
async def test_linked_viewer_dashboard_metrics_are_staff_scoped(async_session, monkeypatch, client):
    monkeypatch.setattr(auth_deps, 'AUTH_REQUIRE_LOGIN', True)
    async_session.add(Group(id=1, title='Group'))
    async_session.add(Company(id=1, title='Branch', group_id=1))
    async_session.add(Company(id=2, title='Other Branch', group_id=1))
    async_session.add(PortalAccount(id=1, label='Tenant', created_at=utcnow()))
    async_session.add(PortalBranch(portal_account_id=1, company_id=1))
    async_session.add(PortalBranch(portal_account_id=1, company_id=2))
    async_session.add_all([
        PortalUser(
            id=100,
            portal_account_id=1,
            email='viewer@example.com',
            password_hash=cached_password_hash('Viewer12345!'),
            role='barber',
            is_active=True,
            email_verified_at=utcnow(),
            created_at=utcnow(),
        ),
        PortalUser(
            id=101,
            portal_account_id=1,
            email='manager@example.com',
            password_hash=cached_password_hash('Manager12345!'),
            role='manager',
            is_active=True,
            email_verified_at=utcnow(),
            created_at=utcnow(),
        ),
        PortalUser(
            id=102,
            portal_account_id=1,
            email='owner@example.com',
            password_hash=cached_password_hash('Owner12345!'),
            role='owner',
            is_active=True,
            email_verified_at=utcnow(),
            created_at=utcnow(),
        ),
        PortalUser(
            id=103,
            portal_account_id=1,
            email='branch-admin@example.com',
            password_hash=cached_password_hash('BranchAdmin12345!'),
            role='branch_admin',
            is_active=True,
            email_verified_at=utcnow(),
            created_at=utcnow(),
        ),
        PortalUserBranch(user_id=100, company_id=1),
        PortalUserBranch(user_id=101, company_id=1),
        PortalUserBranch(user_id=103, company_id=1),
        Staff(id=1, name='Linked Staff', company_id=1, portal_user_id=100),
        Staff(id=2, name='Other Staff', company_id=1),
        Staff(id=3, name='Foreign Staff', company_id=2),
    ])
    async_session.add_all([
        Appointment(id=1, company_id=1, staff_id=1, client_id=1, date=date(2025, 1, 10), attendance=1),
        Appointment(id=2, company_id=1, staff_id=2, client_id=2, date=date(2025, 1, 11), attendance=1),
        Appointment(
            id=3,
            company_id=2,
            staff_id=3,
            client_id=3,
            date=date(2025, 1, 12),
            attendance=1,
            create_date=datetime(2025, 1, 1, 12, 0, 0),
        ),
        Appointment(
            id=4,
            company_id=2,
            staff_id=3,
            client_id=3,
            date=date(2025, 1, 20),
            attendance=0,
            create_date=datetime(2025, 1, 12, 12, 0, 0),
        ),
        Transaction(id=1, appointment_id=1, service_id=10, service_title='Cut', amount=1, company_id=1),
        Transaction(id=2, appointment_id=2, service_id=10, service_title='Cut', amount=1, company_id=1),
        FinancialTransaction(
            id=1,
            date=datetime(2025, 1, 10, 12, 0, 0),
            amount=1000.0,
            record_id=1,
            sold_item_id=10,
            sold_item_type='service',
            master_id=1,
            company_id=1,
        ),
        FinancialTransaction(
            id=2,
            date=datetime(2025, 1, 11, 12, 0, 0),
            amount=2000.0,
            record_id=2,
            sold_item_id=10,
            sold_item_type='service',
            master_id=2,
            company_id=1,
        ),
    ])
    await async_session.commit()

    viewer_token = await issue_access_token(async_session, 100, 'barber')
    manager_token = await issue_access_token(async_session, 101, 'manager')
    owner_token = await issue_access_token(async_session, 102, 'owner')
    branch_admin_token = await issue_access_token(async_session, 103, 'branch_admin')
    viewer_summary = await get_summary(
        client,
        params={'start_date': '2025-01-01', 'end_date': '2025-01-31'},
        headers={'Authorization': f'Bearer {viewer_token}'},
    )
    forbidden_other_staff = await get_summary(
        client,
        params={'start_date': '2025-01-01', 'end_date': '2025-01-31', 'staff_id': 2},
        headers={'Authorization': f'Bearer {viewer_token}'},
    )
    manager_other_staff = await get_summary(
        client,
        params={'start_date': '2025-01-01', 'end_date': '2025-01-31', 'staff_id': 2},
        headers={'Authorization': f'Bearer {manager_token}'},
    )
    manager_bundle = await client.get(
        '/dashboard/bundle',
        params={'start_date': '2025-01-01', 'end_date': '2025-01-31'},
        headers={'Authorization': f'Bearer {manager_token}'},
    )
    manager_plan_settings = await client.get(
        '/dashboard/plan/settings',
        params={'month': '2025-01'},
        headers={'Authorization': f'Bearer {manager_token}'},
    )
    manager_services = await client.get(
        '/dashboard/services',
        params={'company_id': 1},
        headers={'Authorization': f'Bearer {manager_token}'},
    )
    manager_service_batch = await client.patch(
        '/dashboard/services',
        json={'row_changes': []},
        headers={'Authorization': f'Bearer {manager_token}'},
    )
    manager_review_facts = await client.get(
        '/dashboard/plan/reviews_fact',
        params={'day': '2025-01-15'},
        headers={'Authorization': f'Bearer {manager_token}'},
    )
    owner_bundle = await client.get(
        '/dashboard/bundle',
        params={'start_date': '2025-01-01', 'end_date': '2025-01-31'},
        headers={'Authorization': f'Bearer {owner_token}'},
    )
    branch_admin_bundle = await client.get(
        '/dashboard/bundle',
        params={'start_date': '2025-01-01', 'end_date': '2025-01-31'},
        headers={'Authorization': f'Bearer {branch_admin_token}'},
    )
    branch_admin_finance_report = await client.get(
        '/dashboard/reports/data',
        params={'report_id': 'financial_overview', 'start_date': '2025-01-01', 'end_date': '2025-01-31'},
        headers={'Authorization': f'Bearer {branch_admin_token}'},
    )
    branch_admin_operations_report = await client.get(
        '/dashboard/reports/data',
        params={'report_id': 'bookings_dynamics', 'start_date': '2025-01-01', 'end_date': '2025-01-31'},
        headers={'Authorization': f'Bearer {branch_admin_token}'},
    )
    branch_admin_plan_settings = await client.get(
        '/dashboard/plan/settings',
        params={'month': '2025-01'},
        headers={'Authorization': f'Bearer {branch_admin_token}'},
    )
    branch_admin_plan_fact = await client.get(
        '/dashboard/widget/plan_fact',
        params={'start_date': '2025-01-01', 'end_date': '2025-01-31'},
        headers={'Authorization': f'Bearer {branch_admin_token}'},
    )

    monkeypatch.setattr(auth_deps, 'AUTH_REQUIRE_LOGIN', False)

    assert viewer_summary.status_code == 200
    assert viewer_summary.json()['data']['financials_hidden'] is True
    assert_revenue_block_is_counts_only(viewer_summary.json()['data'])
    assert 'average_check' not in viewer_summary.json()['data']
    assert forbidden_other_staff.status_code == 403
    assert manager_other_staff.status_code == 200
    assert manager_other_staff.json()['data']['financials_hidden'] is True
    assert_revenue_block_is_counts_only(manager_other_staff.json()['data'])
    assert manager_bundle.status_code == 200
    manager_bundle_data = manager_bundle.json()['data']
    # The bundle is what the dashboard loads, so the same guard has to hold on this route.
    bundle_average_check = manager_bundle_data['summary'].get('average_check') or {}
    assert set(bundle_average_check) <= MONEY_FREE_AVERAGE_CHECK_KEYS, sorted(set(bundle_average_check))
    assert manager_bundle_data['financials_hidden'] is True
    assert_revenue_block_is_counts_only(manager_bundle_data['summary'])
    assert manager_bundle_data['top_services'] == []
    assert manager_bundle_data['extra_services'] == []
    assert manager_bundle_data['revenue_daily'] == [
        {'date': '2025-01-10', 'appointments': 1, 'opz_qty': 0, 'opz_pct': 0.0},
        {'date': '2025-01-11', 'appointments': 1, 'opz_qty': 0, 'opz_pct': 0.0},
    ]
    assert all('revenue' not in row for row in manager_bundle_data['revenue_daily'])
    assert manager_plan_settings.status_code == 403
    assert manager_services.status_code == 403
    assert manager_service_batch.status_code == 403
    # Settings stay shut for a manager, but the manual-fact editors are its own tab:
    # branch reporting is what a branch manager controls.
    assert manager_review_facts.status_code == 200
    assert owner_bundle.status_code == 200
    assert sum(row['revenue'] for row in owner_bundle.json()['data']['revenue_daily']) == 3000.0
    # branch_admin sees every money metric by default; a manager gets the average check only.
    assert branch_admin_bundle.status_code == 200
    assert branch_admin_bundle.json()['data'].get('financials_hidden') is not True
    assert branch_admin_bundle.json()['data']['revenue_daily'] != []
    assert 'revenue' in branch_admin_bundle.json()['data']['summary']
    assert branch_admin_finance_report.status_code == 200
    assert branch_admin_operations_report.status_code == 200
    assert branch_admin_plan_settings.status_code == 200
    assert branch_admin_plan_fact.status_code == 200
    # Only the ratings report asks for the leaderboards; the widget never carries them.
    assert 'staff_leaderboards' not in branch_admin_plan_fact.json()['data']


@pytest.mark.asyncio
async def test_metric_visibility_config_controls_money_metrics(async_session, monkeypatch, client):
    monkeypatch.setattr(auth_deps, 'AUTH_REQUIRE_LOGIN', True)
    async_session.add(Group(id=1, title='Group'))
    async_session.add(Company(id=1, title='Branch', group_id=1))
    async_session.add(PortalAccount(id=1, label='Tenant', created_at=utcnow()))
    async_session.add(PortalBranch(portal_account_id=1, company_id=1))
    async_session.add_all([
        PortalUser(
            id=200,
            portal_account_id=1,
            email='owner-mv@example.com',
            password_hash=cached_password_hash('Owner12345!'),
            role='owner',
            is_active=True,
            email_verified_at=utcnow(),
            created_at=utcnow(),
        ),
        PortalUser(
            id=201,
            portal_account_id=1,
            email='manager-mv@example.com',
            password_hash=cached_password_hash('Manager12345!'),
            role='manager',
            is_active=True,
            email_verified_at=utcnow(),
            created_at=utcnow(),
        ),
        PortalUserBranch(user_id=201, company_id=1),
        Staff(id=1, name='Staff', company_id=1),
        Appointment(id=1, company_id=1, staff_id=1, client_id=1, date=date(2025, 1, 10), attendance=1),
        Transaction(id=1, appointment_id=1, service_id=10, service_title='Cut', amount=1, company_id=1),
        FinancialTransaction(
            id=1,
            date=datetime(2025, 1, 10, 12, 0, 0),
            amount=1000.0,
            record_id=1,
            sold_item_id=10,
            sold_item_type='service',
            master_id=1,
            company_id=1,
        ),
    ])
    await async_session.commit()

    owner_headers = {'Authorization': f'Bearer {await issue_access_token(async_session, 200, "owner")}'}
    manager_headers = {'Authorization': f'Bearer {await issue_access_token(async_session, 201, "manager")}'}
    summary_params = {'start_date': '2025-01-01', 'end_date': '2025-01-31'}

    # Sentinel money values, one per leaderboard board shape, distinct from every qty/pct
    # already in these rows so a match can only mean the amount itself leaked.
    identity = {'staff': 'Master', 'staff_id': 1, 'company_id': 1, 'company_title': 'Salon'}
    leaderboard_money_values = {654321.0, 765432.0, 876543.0, 987651.0, 987652.0}
    extra_row = {**identity, 'qty': 2.0, 'sum': 654321.0, 'pct': 20.0, 'share_pct': 100.0}
    admin_extra_row = {**identity, 'staff': 'Admin', 'staff_id': 2, 'qty': 3.0, 'pct': 30.0}
    cosmo_row = {**identity, 'qty': 1.0, 'sum': 765432.0, 'pct': 12.0, 'share_pct': 100.0}
    opz_row = {**identity, 'qty': 1.0, 'pct': 10.0}
    value_row = {**identity, 'value': 876543.0}
    avg_row = {**identity, 'plan': 987651.0, 'fact': 987652.0, 'pct': 120.0}

    async def fake_plan_fact_all_hidden(*args, **kwargs):
        # Every board populated, money and non-money alike, so an unstripped table or an
        # orphaned row value has something concrete to leak.
        return {
            'staff_leaderboards': {
                'extra_services_barber_rankings': {'qty': [extra_row], 'sum': [extra_row], 'pct': [extra_row]},
                'extra_services_admin_rankings': {'qty': [admin_extra_row], 'pct': [admin_extra_row]},
                'cosmo_barber_rankings': {'qty': [cosmo_row], 'sum': [cosmo_row], 'pct': [cosmo_row]},
                'cosmo_admin_rankings': {'qty': [cosmo_row], 'sum': [cosmo_row]},
                'opz_barber_rankings': {'qty': [opz_row], 'pct': [opz_row]},
                'opz_admin_rankings': {'qty': [opz_row], 'pct': [opz_row]},
                'reviews_admin': [{**identity, 'value': 3.0}],
                'revenue_barber': [value_row],
                'avg_check_plan_branch': [avg_row],
                'avg_check_plan_staff': [avg_row],
            }
        }

    manager_default = await get_summary(client, params=summary_params, headers=manager_headers)
    manager_plan_fact = await client.get(
        '/dashboard/widget/plan_fact', params=summary_params, headers=manager_headers
    )
    config = await client.get('/dashboard/metric-visibility', headers=owner_headers)
    manager_put_forbidden = await client.put(
        '/dashboard/metric-visibility',
        json={'role': 'manager', 'visible_codes': ['revenue']},
        headers=manager_headers,
    )
    bad_code = await client.put(
        '/dashboard/metric-visibility',
        json={'role': 'manager', 'visible_codes': ['nonsense']},
        headers=owner_headers,
    )
    bad_role = await client.put(
        '/dashboard/metric-visibility',
        json={'role': 'owner', 'visible_codes': ['revenue']},
        headers=owner_headers,
    )
    granted = await client.put(
        '/dashboard/metric-visibility',
        json={'role': 'manager', 'visible_codes': ['avg_check']},
        headers=owner_headers,
    )
    manager_after = await get_summary(client, params=summary_params, headers=manager_headers)
    hide_all = await client.put(
        '/dashboard/metric-visibility',
        json={'role': 'manager', 'visible_codes': []},
        headers=owner_headers,
    )
    monkeypatch.setattr(reports_team, 'fetch_plan_fact', fake_plan_fact_all_hidden)
    leaderboard_all_hidden = await client.get(
        '/dashboard/reports/data',
        params={'report_id': 'staff_leaderboard', 'start_date': '2025-01-01', 'end_date': '2025-01-31'},
        headers=manager_headers,
    )

    monkeypatch.setattr(auth_deps, 'AUTH_REQUIRE_LOGIN', False)

    # Default: a manager sees the average check but not the branch revenue.
    assert manager_default.status_code == 200
    assert manager_default.json()['data']['financials_hidden'] is True
    assert_revenue_block_is_counts_only(manager_default.json()['data'])
    average_check = manager_default.json()['data']['average_check']
    assert average_check['total'] is not None
    # Nothing inside the block may be an absolute sum. Asserted as a closed set rather than a
    # list of forbidden names: `average_check` carries the income it was divided from, so a new
    # field in `_average_check_block` has to be classified before it can ship to this role.
    assert set(average_check) <= MONEY_FREE_AVERAGE_CHECK_KEYS, sorted(set(average_check))

    # Holding `avg_check` retires the blanket "drop everything formatted as money" net, so the
    # per-code path is now the only guard on Plan/fact. Nothing priced in rubles may survive it.
    assert manager_plan_fact.status_code == 200
    plan_fact_data = manager_plan_fact.json()['data']
    assert plan_fact_data['financials_hidden'] is True

    def _money_codes(node):
        if isinstance(node, dict):
            if node.get('code') in {'revenue', 'cosmo_sum'}:
                yield node['code']
            for value in node.values():
                yield from _money_codes(value)
        elif isinstance(node, list):
            for item in node:
                yield from _money_codes(item)

    assert list(_money_codes(plan_fact_data)) == []
    # The leaderboards price their rows in rubles under keys no money metric claims, so the widget does not
    # carry them at all: only the ratings report builds them, and it strips money by table (checked below).
    assert 'staff_leaderboards' not in plan_fact_data

    # Config surface reports money metrics, per-role state and defaults.
    assert config.status_code == 200
    config_data = config.json()['data']
    assert {m['code'] for m in config_data['money_metrics']} == {'revenue', 'avg_check', 'cosmo_sum', 'yandex_pay'}
    assert config_data['roles']['manager'] == ['avg_check']
    assert set(config_data['defaults']['branch_admin']) == {'revenue', 'avg_check', 'cosmo_sum', 'yandex_pay'}

    # Only owner/platform_admin can configure; codes and roles are validated.
    assert manager_put_forbidden.status_code == 403
    assert bad_code.status_code == 400
    assert bad_role.status_code == 400
    assert granted.status_code == 200

    # After granting avg_check: manager sees the average check but still not revenue.
    assert manager_after.status_code == 200
    assert manager_after.json()['data']['financials_hidden'] is True
    assert 'average_check' in manager_after.json()['data']
    assert_revenue_block_is_counts_only(manager_after.json()['data'])

    # With every money code hidden, the staff_leaderboard report must not keep a single
    # money-formatted column in any table, regardless of that table's id.
    assert hide_all.status_code == 200
    assert leaderboard_all_hidden.status_code == 200
    leaderboard_data = leaderboard_all_hidden.json()['data']
    assert leaderboard_data['financials_hidden'] is True
    for table in leaderboard_data['tables']:
        for column in table['columns']:
            assert column['format'] != 'money', (table['id'], column)

    # And no row anywhere in the payload may still carry one of the amounts the fake plan/fact
    # seeded — a column stripped from `columns` but left behind on the row would be invisible
    # to the check above but would still show up here.
    def _contains_value(node, target):
        if isinstance(node, dict):
            return any(_contains_value(value, target) for value in node.values())
        if isinstance(node, list):
            return any(_contains_value(item, target) for item in node)
        return node == target

    leaked = {value for value in leaderboard_money_values if _contains_value(leaderboard_data, value)}
    assert not leaked, leaked


@pytest.mark.asyncio
async def test_a_role_with_revenue_but_without_average_check_gets_no_average_check_from_the_bundle(
    async_session, monkeypatch, client
):
    """With revenue open the bundle takes its full path, yet a code the owner closed still leaves the summary."""
    monkeypatch.setattr(auth_deps, 'AUTH_REQUIRE_LOGIN', True)
    async_session.add(Group(id=1, title='Group'))
    async_session.add(Company(id=1, title='Branch', group_id=1))
    async_session.add(PortalAccount(id=1, label='Tenant', created_at=utcnow()))
    async_session.add(PortalBranch(portal_account_id=1, company_id=1))
    for user_id, role in ((200, 'owner'), (201, 'manager')):
        async_session.add(
            PortalUser(
                id=user_id,
                portal_account_id=1,
                email=f'{role}-bundle@example.com',
                password_hash=cached_password_hash('Password12345!'),
                role=role,
                is_active=True,
                email_verified_at=utcnow(),
                created_at=utcnow(),
            )
        )
    async_session.add_all([
        PortalUserBranch(user_id=201, company_id=1),
        Staff(id=1, name='Staff', company_id=1),
        Appointment(id=1, company_id=1, staff_id=1, client_id=1, date=date(2025, 1, 10), attendance=1),
        Transaction(id=1, appointment_id=1, service_id=10, service_title='Cut', amount=1, company_id=1),
        FinancialTransaction(
            id=1, date=datetime(2025, 1, 10, 12, 0, 0), amount=1000.0, record_id=1, sold_item_id=10,
            sold_item_type='service', master_id=1, company_id=1,
        ),
    ])
    await async_session.commit()
    owner = {'Authorization': f'Bearer {await issue_access_token(async_session, 200, "owner")}'}
    manager = {'Authorization': f'Bearer {await issue_access_token(async_session, 201, "manager")}'}
    params = {'start_date': '2025-01-01', 'end_date': '2025-01-31'}

    saved = await client.put(
        '/dashboard/metric-visibility', json={'role': 'manager', 'visible_codes': ['revenue']}, headers=owner
    )
    owner_bundle = await get_summary(client, params=params, headers=owner)
    manager_bundle = await get_summary(client, params=params, headers=manager)

    assert saved.status_code == 200
    assert 'average_check' in owner_bundle.json()['data']
    manager_data = manager_bundle.json()['data']
    assert manager_data['revenue']['total'] is not None
    assert 'average_check' not in manager_data
    assert manager_data['financials_hidden'] is True


@pytest.mark.asyncio
async def test_dashboard_summary_matches_financial_transactions_by_external_record_id(async_session, client):
    async_session.add(Group(id=1, title='G1'))
    async_session.add_all([
        Company(id=1, title='Salon 1', group_id=1),
        Company(id=2, title='Salon 2', group_id=1),
    ])
    async_session.add(
        Appointment(
            id=100,
            external_id=500,
            source_type='yclients',
            company_id=1,
            date=date(2025, 1, 10),
            attendance=1,
        )
    )
    async_session.add_all([
        FinancialTransaction(
            id=10,
            external_id=10,
            source_type='yclients',
            date=datetime(2025, 1, 10, 12, 0, 0),
            amount=1000.0,
            record_id=500,
            sold_item_type='service',
            company_id=1,
        ),
        FinancialTransaction(
            id=11,
            external_id=11,
            source_type='yclients',
            date=datetime(2025, 1, 10, 12, 0, 0),
            amount=9999.0,
            record_id=500,
            sold_item_type='service',
            company_id=2,
        ),
    ])
    await async_session.commit()

    response = await get_summary(
        client,
        params={'start_date': '2025-01-01', 'end_date': '2025-01-31', 'company_id': 1},
    )

    assert response.status_code == 200
    assert response.json()['data']['revenue']['total'] == 1000.0


@pytest.mark.asyncio
async def test_dashboard_summary_revenue_and_change(async_session, client):
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    async_session.add(Staff(id=1, name='Master', position='Барбер', company_id=1))
    async_session.add(Client(id=1, name='Client', company_id=1, visits_count=1, last_visit_date=date(2025, 1, 10)))
    await async_session.flush()
    async_session.add_all([
        Appointment(
            id=1,
            company_id=1,
            staff_id=1,
            client_id=1,
            date=date(2025, 1, 10),
            datetime=datetime(2025, 1, 10, 12, 0, 0),
            create_date=datetime(2025, 1, 9, 12, 0, 0),
            seance_length=3600,
            attendance=1,
        ),
        Appointment(
            id=2,
            company_id=1,
            staff_id=1,
            client_id=1,
            date=date(2024, 12, 20),
            datetime=datetime(2024, 12, 20, 12, 0, 0),
            create_date=datetime(2024, 12, 19, 12, 0, 0),
            seance_length=3600,
            attendance=1,
        ),
    ])
    await async_session.flush()
    async_session.add_all(
        [
            Transaction(
                id=1,
                appointment_id=1,
                service_id=10,
                service_title='Cut',
                cost=1200.0,
                first_cost=1500.0,
                amount=1,
                company_id=1,
            ),
            Transaction(
                id=2,
                appointment_id=2,
                service_id=10,
                service_title='Cut',
                cost=700.0,
                first_cost=900.0,
                amount=1,
                company_id=1,
            ),
            FinancialTransaction(
                id=1,
                date=datetime(2025, 1, 10, 12, 0, 0),
                amount=1000.0,
                record_id=1,
                visit_id=1,
                sold_item_id=10,
                sold_item_type='service',
                company_id=1,
            ),
            FinancialTransaction(
                id=2,
                date=datetime(2024, 12, 20, 12, 0, 0),
                amount=500.0,
                record_id=2,
                visit_id=2,
                sold_item_id=10,
                sold_item_type='service',
                company_id=1,
            ),
        ]
    )
    await async_session.commit()

    r = await get_summary(
        client,
        params={'start_date': '2025-01-01', 'end_date': '2025-01-31'},
    )

    assert r.status_code == 200
    data = r.json()['data']
    assert data['revenue']['total'] == 1000.0
    assert data['revenue']['change_pct'] == 100.0
    assert data['appointments_breakdown']['source_status'] == 'local'
    assert data['appointments_breakdown']['total'] == 1
    assert data['appointments_breakdown']['completed'] == 1
    assert data['appointments_breakdown']['cancelled'] == 0
    assert data['appointments_breakdown']['incomplete'] == 0


@pytest.mark.asyncio
async def test_dashboard_summary_split_revenue_and_average_checks(async_session, client):
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(portal_account_id=1, id=1, title='Salon', group_id=1))
    async_session.add(Staff(id=1, name='Master', position='Барбер', company_id=1))
    async_session.add_all([
        Client(id=1, name='Client 1', company_id=1, visits_count=1, last_visit_date=date(2025, 1, 10)),
        Client(id=2, name='Client 2', company_id=1, visits_count=1, last_visit_date=date(2025, 1, 11)),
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
            create_date=datetime(2025, 1, 9, 12, 0, 0),
            seance_length=3600,
            attendance=1,
        ),
        Appointment(
            id=2,
            company_id=1,
            staff_id=1,
            client_id=2,
            date=date(2025, 1, 11),
            datetime=datetime(2025, 1, 11, 12, 0, 0),
            create_date=datetime(2025, 1, 10, 12, 0, 0),
            seance_length=3600,
            attendance=1,
        ),
        Appointment(
            id=3,
            company_id=1,
            staff_id=1,
            client_id=1,
            date=date(2025, 1, 12),
            datetime=datetime(2025, 1, 12, 12, 0, 0),
            create_date=datetime(2025, 1, 11, 12, 0, 0),
            seance_length=3600,
            attendance=1,
        ),
    ])
    await async_session.flush()
    async_session.add_all(
        [
            Transaction(
                id=1,
                appointment_id=1,
                service_id=10,
                service_title='Стрижка',
                cost=1000.0,
                first_cost=1000.0,
                amount=1,
                company_id=1,
            ),
            Transaction(
                id=2,
                appointment_id=1,
                service_id=11,
                service_title='Воск',
                cost=500.0,
                first_cost=500.0,
                amount=1,
                company_id=1,
            ),
            Transaction(
                id=3,
                appointment_id=2,
                service_id=10,
                service_title='Стрижка',
                cost=1500.0,
                first_cost=1500.0,
                amount=1,
                company_id=1,
            ),
            Transaction(
                id=4,
                appointment_id=1,
                service_id=11,
                service_title='Воск',
                cost=700.0,
                first_cost=700.0,
                amount=1,
                company_id=1,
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
            FinancialTransaction(
                id=2,
                date=datetime(2025, 1, 10, 12, 0, 0),
                amount=500.0,
                record_id=1,
                visit_id=1,
                sold_item_id=11,
                sold_item_type='service',
                master_id=1,
                company_id=1,
            ),
            FinancialTransaction(
                id=3,
                date=datetime(2025, 1, 11, 12, 0, 0),
                amount=1500.0,
                record_id=2,
                visit_id=2,
                sold_item_id=10,
                sold_item_type='service',
                master_id=1,
                company_id=1,
            ),
            FinancialTransaction(
                id=4,
                date=datetime(2025, 1, 10, 12, 0, 0),
                amount=700.0,
                record_id=1,
                visit_id=1,
                sold_item_id=11,
                sold_item_type='service',
                master_id=1,
                company_id=1,
            ),
            FinancialTransaction(
                id=5,
                date=datetime(2025, 1, 11, 12, 0, 0),
                amount=600.0,
                record_id=2,
                visit_id=2,
                sold_item_id=1,
                sold_item_type='goods_transaction',
                master_id=1,
                company_id=1,
            ),
            GoodTransaction(
                id=1,
                document_id=1,
                type_id=1,
                amount=1.0,
                cost=600.0,
                master_id=1,
                company_id=1,
                date=datetime(2025, 1, 11, 12, 0, 0),
            ),
            *extra_service(1, 11),
        ]
    )
    await async_session.commit()

    r = await get_summary(
        client,
        params={'start_date': '2025-01-01', 'end_date': '2025-01-31'},
    )

    assert r.status_code == 200
    data = r.json()['data']
    assert data['revenue']['total'] == 4300.0
    assert data['revenue']['service_revenue'] == 3700.0
    assert data['revenue']['goods_revenue'] == 600.0
    assert data['revenue']['extra_service_revenue'] == 1200.0
    assert data['revenue']['appointments'] == 3
    assert data['revenue']['service_count'] == 4.0
    assert data['revenue']['goods_count'] == 1.0
    assert data['revenue']['extra_service_count'] == 2.0
    assert data['revenue']['unique_clients'] == 2
    assert data['average_check']['total'] == pytest.approx(1433.3333333333333)
    assert data['average_check']['services'] == pytest.approx(1233.3333333333333)
    assert data['average_check']['goods'] == 600.0
    assert data['average_check']['extra_services'] == 600.0
    assert data['visit_metrics']['extra_services_per_appointment_pct'] == pytest.approx(66.66666666666666)
    assert data['visit_metrics']['unique_clients'] == 2
    assert data['visit_metrics']['visits_per_client'] == 1.5
    assert data['visit_metrics']['extra_service_clients'] == 1
    assert data['visit_metrics']['extra_service_clients_pct'] == 50.0
    frequency = data['visit_metrics']['client_visit_frequency']
    assert frequency['total_clients'] == 2
    assert frequency['one_visit']['count'] == 1
    assert frequency['one_visit']['pct'] == 50.0
    assert frequency['two_to_three_visits']['count'] == 1
    assert frequency['two_to_three_visits']['pct'] == 50.0
    assert frequency['four_plus_visits']['count'] == 0
    assert frequency['four_plus_visits']['pct'] == 0.0


@pytest.mark.asyncio
async def test_dashboard_summary_counts_new_and_repeat_clients(async_session, client):
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    async_session.add(Staff(id=1, name='Master', position='Барбер', company_id=1))
    async_session.add_all([
        Client(id=1, name='New Client', company_id=1),
        Client(id=2, name='Repeat Client', company_id=1),
        Client(id=3, name='Cancelled Client', company_id=1),
    ])
    await async_session.flush()
    async_session.add_all([
        Appointment(id=1, company_id=1, staff_id=1, client_id=1, date=date(2025, 1, 10), attendance=1),
        Appointment(id=2, company_id=1, staff_id=1, client_id=2, date=date(2024, 12, 20), attendance=1),
        Appointment(id=3, company_id=1, staff_id=1, client_id=2, date=date(2025, 1, 11), attendance=1),
        Appointment(id=4, company_id=1, staff_id=1, client_id=3, date=date(2025, 1, 12), attendance=-1),
    ])
    await async_session.commit()

    response = await get_summary(
        client,
        params={'start_date': '2025-01-01', 'end_date': '2025-01-31'},
    )

    assert response.status_code == 200
    visit_metrics = response.json()['data']['visit_metrics']
    assert visit_metrics['unique_clients'] == 2
    assert visit_metrics['new_clients'] == 1
    assert visit_metrics['new_clients_pct'] == 50.0
    assert visit_metrics['repeat_clients'] == 1
    assert visit_metrics['repeat_clients_pct'] == 50.0


@pytest.mark.asyncio
async def test_dashboard_summary_staff_filter_counts_new_clients_by_business_scope(async_session, client):
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    async_session.add_all([
        Staff(id=1, name='Selected Master', position='Барбер', company_id=1),
        Staff(id=2, name='Previous Master', position='Барбер', company_id=1),
    ])
    async_session.add_all([
        Client(id=1, name='Existing Business Client', company_id=1),
        Client(id=2, name='New Business Client', company_id=1),
    ])
    await async_session.flush()
    async_session.add_all([
        Appointment(id=1, company_id=1, staff_id=2, client_id=1, date=date(2024, 12, 20), attendance=1),
        Appointment(id=2, company_id=1, staff_id=1, client_id=1, date=date(2025, 1, 11), attendance=1),
        Appointment(id=3, company_id=1, staff_id=1, client_id=2, date=date(2025, 1, 12), attendance=1),
    ])
    await async_session.commit()

    response = await get_summary(
        client,
        params={
            'start_date': '2025-01-01',
            'end_date': '2025-01-31',
            'staff_id': '1',
        },
    )

    assert response.status_code == 200
    visit_metrics = response.json()['data']['visit_metrics']
    assert visit_metrics['unique_clients'] == 2
    assert visit_metrics['new_clients'] == 1
    assert visit_metrics['repeat_clients'] == 1


@pytest.mark.asyncio
async def test_dashboard_summary_client_visit_frequency_respects_branch_and_date_filters(async_session, client):
    async_session.add(Group(id=1, title='G1'))
    async_session.add_all([
        Company(id=1, title='Salon 1', group_id=1),
        Company(id=2, title='Salon 2', group_id=1),
        Staff(id=1, name='Master 1', position='Барбер', company_id=1),
        Staff(id=2, name='Master 2', position='Барбер', company_id=2),
    ])
    async_session.add_all([
        Client(id=1, name='Client 1', company_id=1),
        Client(id=2, name='Client 2', company_id=1),
        Client(id=3, name='Client 3', company_id=1),
        Client(id=4, name='Canceled Client', company_id=1),
        Client(id=5, name='Branch 2 Client', company_id=2),
    ])
    await async_session.flush()

    appointments = [
        Appointment(id=1, company_id=1, staff_id=1, client_id=1, date=date(2025, 1, 10), attendance=1),
        Appointment(id=2, company_id=1, staff_id=1, client_id=1, date=date(2025, 2, 10), attendance=1),
        Appointment(id=3, company_id=1, staff_id=1, client_id=2, date=date(2025, 1, 11), attendance=1),
        Appointment(id=4, company_id=1, staff_id=1, client_id=2, date=date(2025, 1, 12), attendance=1),
        Appointment(id=5, company_id=1, staff_id=1, client_id=3, date=date(2025, 1, 13), attendance=1),
        Appointment(id=6, company_id=1, staff_id=1, client_id=3, date=date(2025, 1, 14), attendance=1),
        Appointment(id=7, company_id=1, staff_id=1, client_id=3, date=date(2025, 1, 15), attendance=1),
        Appointment(id=8, company_id=1, staff_id=1, client_id=3, date=date(2025, 1, 16), attendance=1),
        Appointment(id=9, company_id=1, staff_id=1, client_id=4, date=date(2025, 1, 17), attendance=-1),
        Appointment(id=10, company_id=2, staff_id=2, client_id=5, date=date(2025, 1, 18), attendance=1),
    ]
    async_session.add_all(appointments)
    await async_session.commit()

    company_1_response = await get_summary(
        client,
        params={
            'start_date': '2025-01-01',
            'end_date': '2025-01-31',
            'company_id': 1,
        },
    )
    company_2_response = await get_summary(
        client,
        params={
            'start_date': '2025-01-01',
            'end_date': '2025-01-31',
            'company_id': 2,
        },
    )

    assert company_1_response.status_code == 200
    company_1_frequency = company_1_response.json()['data']['visit_metrics']['client_visit_frequency']
    assert company_1_frequency['total_clients'] == 3
    assert company_1_frequency['one_visit']['count'] == 1
    assert company_1_frequency['one_visit']['pct'] == pytest.approx(100 / 3)
    assert company_1_frequency['two_to_three_visits']['count'] == 1
    assert company_1_frequency['two_to_three_visits']['pct'] == pytest.approx(100 / 3)
    assert company_1_frequency['four_plus_visits']['count'] == 1
    assert company_1_frequency['four_plus_visits']['pct'] == pytest.approx(100 / 3)

    assert company_2_response.status_code == 200
    company_2_frequency = company_2_response.json()['data']['visit_metrics']['client_visit_frequency']
    assert company_2_frequency['total_clients'] == 1
    assert company_2_frequency['one_visit']['count'] == 1
    assert company_2_frequency['one_visit']['pct'] == 100.0
    assert company_2_frequency['two_to_three_visits']['count'] == 0
    assert company_2_frequency['four_plus_visits']['count'] == 0


@pytest.mark.parametrize(
    ('preset', 'start', 'end', 'expected_start', 'expected_end'),
    [
        # every Overview preset runs "since the start of X until today"
        ('today', date(2026, 9, 5), date(2026, 9, 5), date(2026, 8, 5), date(2026, 8, 5)),
        ('week', date(2026, 8, 31), date(2026, 9, 5), date(2026, 8, 24), date(2026, 8, 29)),
        ('month', date(2026, 9, 1), date(2026, 9, 5), date(2026, 8, 1), date(2026, 8, 5)),
        ('quarter', date(2026, 7, 1), date(2026, 9, 5), date(2026, 4, 1), date(2026, 6, 5)),
        ('year', date(2026, 1, 1), date(2026, 9, 5), date(2025, 1, 1), date(2025, 9, 5)),
        # a whole month is measured against the whole previous one, in both directions:
        # carrying the day number alone would hand February a baseline of 1-28 January
        # and report the three dropped days as growth
        ('month', date(2026, 3, 1), date(2026, 3, 31), date(2026, 2, 1), date(2026, 2, 28)),
        ('month', date(2026, 2, 1), date(2026, 2, 28), date(2026, 1, 1), date(2026, 1, 31)),
        ('month', date(2026, 1, 1), date(2026, 1, 31), date(2025, 12, 1), date(2025, 12, 31)),
        ('quarter', date(2026, 4, 1), date(2026, 6, 30), date(2026, 1, 1), date(2026, 3, 31)),
        ('year', date(2026, 1, 1), date(2026, 12, 31), date(2025, 1, 1), date(2025, 12, 31)),
        # a single day keeps its day number: month-end there is a coincidence, not a span
        ('today', date(2026, 2, 28), date(2026, 2, 28), date(2026, 1, 28), date(2026, 1, 28)),
        ('month', date(2028, 3, 1), date(2028, 3, 31), date(2028, 2, 1), date(2028, 2, 29)),
        ('today', date(2026, 3, 31), date(2026, 3, 31), date(2026, 2, 28), date(2026, 2, 28)),
        ('month', date(2026, 1, 1), date(2026, 1, 5), date(2025, 12, 1), date(2025, 12, 5)),
        # dates typed by hand keep the plain window of equal length immediately before, so
        # the reports page cannot render one delta against these dates and another against
        # the window its own compare field pre-fills
        (None, date(2026, 9, 1), date(2026, 9, 5), date(2026, 8, 27), date(2026, 8, 31)),
        (None, date(2026, 11, 1), date(2026, 11, 30), date(2026, 10, 2), date(2026, 10, 31)),
        (None, date(2026, 8, 20), date(2026, 9, 10), date(2026, 7, 29), date(2026, 8, 19)),
        # a preset that does not describe the window it arrived with cannot make the
        # baseline overlap the period, which would compare the period against itself
        ('today', date(2026, 1, 1), date(2026, 12, 31), date(2025, 1, 1), date(2025, 12, 31)),
    ],
)
def test_previous_period_steps_back_by_the_presets_own_unit(
    preset, start, end, expected_start, expected_end,
):
    period = dashboard_filters.DateRange(start=start, end=end)
    previous = period.previous_period(preset)
    assert (previous.start, previous.end) == (expected_start, expected_end)
    assert previous.end < start, 'the baseline must not overlap the period it is measured against'
    if preset not in {'month', 'quarter', 'year'}:
        # only calendar-anchored presets may legitimately differ in length, because the
        # month or quarter they step onto is genuinely shorter
        assert previous.days == period.days, 'the baseline must not be shorter than the period'
    whole_months = start.day == 1 and end.day == monthrange(end.year, end.month)[1]
    if whole_months and preset in {'month', 'quarter', 'year'}:
        assert previous.start.day == 1
        assert previous.end.day == monthrange(previous.end.year, previous.end.month)[1], (
            'a window of whole months must be measured against whole months'
        )


@pytest.mark.asyncio
async def test_dashboard_summary_compares_month_to_date_with_the_same_dates_a_month_back(
    async_session,
):
    """1-5 September weighs against 1-5 August, not against the tail of August."""
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    async_session.add(Staff(id=1, name='Master', position='Барбер', company_id=1))
    async_session.add(Client(id=1, name='Client', company_id=1))
    await async_session.flush()

    async_session.add_all([
        # the window the new baseline points at: two visits
        Appointment(id=1, company_id=1, staff_id=1, client_id=1, date=date(2026, 8, 3), attendance=1),
        Appointment(id=2, company_id=1, staff_id=1, client_id=1, date=date(2026, 8, 4), attendance=1),
        # the end of August, which the old baseline used: eight visits
        *(
            Appointment(
                id=10 + offset, company_id=1, staff_id=1, client_id=1,
                date=date(2026, 8, 27) + timedelta(days=offset // 2), attendance=1,
            )
            for offset in range(8)
        ),
        # the period itself: four visits
        *(
            Appointment(
                id=30 + offset, company_id=1, staff_id=1, client_id=1,
                date=date(2026, 9, 1) + timedelta(days=offset), attendance=1,
            )
            for offset in range(4)
        ),
    ])
    await async_session.commit()

    summary = await dashboard_service.fetch_summary(
        async_session,
        date(2026, 9, 1),
        date(2026, 9, 5),
        company_id=1,
        factual_at=datetime(2026, 9, 5, 12),
        period_preset='month',
    )
    assert summary['previous_period'] == {'start': '2026-08-01', 'end': '2026-08-05'}
    # four visits against the two of 1-5 August, not against the eight of 27-31 August
    assert summary['revenue']['appointments'] == 4
    assert summary['revenue']['appointments_change_pct'] == 100.0


@pytest.mark.asyncio
async def test_new_vs_returning_report_uses_the_same_baseline_as_the_overview_card(async_session, client):
    """The Overview's new/repeat cards link here, so both must measure the same way."""
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    async_session.add(Staff(id=1, name='Master', position='Барбер', company_id=1))
    async_session.add_all([Client(id=n, name=f'Client {n}', company_id=1) for n in range(1, 6)])
    await async_session.flush()

    # The week preset's baseline (24-29 Aug) and the plain preceding window (25-30 Aug)
    # differ by a single day, so 24 August is what separates the two rules.
    async_session.add_all([
        Appointment(id=1, company_id=1, staff_id=1, client_id=1, date=date(2026, 8, 24), attendance=1),
        Appointment(id=2, company_id=1, staff_id=1, client_id=2, date=date(2026, 8, 27), attendance=1),
        Appointment(id=3, company_id=1, staff_id=1, client_id=3, date=date(2026, 9, 1), attendance=1),
        Appointment(id=4, company_id=1, staff_id=1, client_id=4, date=date(2026, 9, 2), attendance=1),
        Appointment(id=5, company_id=1, staff_id=1, client_id=5, date=date(2026, 9, 3), attendance=1),
    ])
    await async_session.commit()

    period = {'start_date': '2026-08-31', 'end_date': '2026-09-05', 'period_preset': 'week'}
    overview = await get_summary(client, params=period)
    report = await client.get(
        '/dashboard/reports/data',
        params={'report_id': 'new_vs_returning_cross', 'granularity': 'month', **period},
    )

    assert overview.status_code == 200
    assert report.status_code == 200
    visits = overview.json()['data']['visit_metrics']
    segments = {row['segment']: row for row in table_rows(report.json()['data'], 'segments')}
    assert segments['Новые']['clients'] == visits['new_clients']
    assert segments['Новые']['clients_change_pct'] == visits['new_clients_change_pct']
    assert segments['Повторные']['clients_change_pct'] == visits['repeat_clients_change_pct']
    # and the shared baseline is the preset's, not the plain preceding window
    assert overview.json()['data']['previous_period'] == {'start': '2026-08-24', 'end': '2026-08-29'}


@pytest.mark.asyncio
async def test_overview_and_clients_report_bucket_visits_the_same_way(async_session, client):
    """docs/reporting.md makes this a both-paths rule: two implementations, one answer."""
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    async_session.add(Staff(id=1, name='Master', position='Барбер', company_id=1))
    async_session.add_all([Client(id=n, name=f'Client {n}', company_id=1) for n in range(1, 4)])
    await async_session.flush()

    appointments = [
        # one visit ever
        Appointment(id=1, company_id=1, staff_id=1, client_id=1, date=date(2026, 3, 5), attendance=1),
        # two: one before the period, one inside it
        Appointment(id=2, company_id=1, staff_id=1, client_id=2, date=date(2025, 11, 4), attendance=1),
        Appointment(id=3, company_id=1, staff_id=1, client_id=2, date=date(2026, 3, 6), attendance=1),
    ]
    # four: three before the period, one inside it
    appointments += [
        Appointment(
            id=10 + offset, company_id=1, staff_id=1, client_id=3,
            date=date(2025, 8, 1) + timedelta(days=30 * offset), attendance=1,
        )
        for offset in range(3)
    ]
    appointments.append(
        Appointment(id=20, company_id=1, staff_id=1, client_id=3, date=date(2026, 3, 7), attendance=1)
    )
    async_session.add_all(appointments)
    await async_session.commit()

    window = {'start_date': '2026-03-01', 'end_date': '2026-03-31'}
    overview = await get_summary(client, params=window)
    report = await client.get(
        '/dashboard/reports/data',
        params={'report_id': 'top_clients_pareto', 'granularity': 'month', **window},
    )

    assert overview.status_code == 200
    assert report.status_code == 200
    frequency = overview.json()['data']['visit_metrics']['client_visit_frequency']
    buckets = {row['bucket']: row['clients'] for row in table_rows(report.json()['data'], 'visit_frequency')}
    assert (frequency['one_visit']['count'], frequency['two_to_three_visits']['count'],
            frequency['four_plus_visits']['count']) == (1, 1, 1)
    assert buckets['1 визит'] == frequency['one_visit']['count']
    assert buckets['2-3 визита'] == frequency['two_to_three_visits']['count']
    assert buckets['4+ визита'] == frequency['four_plus_visits']['count']


@pytest.mark.asyncio
async def test_bundle_and_summary_read_the_period_preset_the_same_way(async_session, client):
    """The bundle is what the Overview actually calls, and an empty preset means absent."""
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    await async_session.flush()
    await async_session.commit()

    window = {'start_date': '2026-09-01', 'end_date': '2026-09-05'}
    bundle = await client.get('/dashboard/bundle', params={**window, 'period_preset': 'month'})
    summary = await get_summary(
        client, params={**window, 'period_preset': 'month'}
    )
    # Query() must stay inside the Annotated, or a bare `period_preset=` 422s the view
    blank = await get_summary(client, params={**window, 'period_preset': ''})
    absent = await get_summary(client, params=window)
    typo = await get_summary(client, params={**window, 'period_preset': 'MONTH'})

    assert bundle.status_code == 200
    assert summary.status_code == 200
    month_baseline = {'start': '2026-08-01', 'end': '2026-08-05'}
    assert bundle.json()['data']['summary']['previous_period'] == month_baseline
    assert summary.json()['data']['previous_period'] == month_baseline

    assert blank.status_code == 200
    assert absent.status_code == 200
    assert blank.json()['data']['previous_period'] == absent.json()['data']['previous_period']
    assert blank.json()['data']['previous_period'] == {'start': '2026-08-27', 'end': '2026-08-31'}
    assert typo.status_code == 422


@pytest.mark.asyncio
async def test_explicit_compare_window_overrides_the_preset_in_reports(async_session, client):
    """One screen, one metric: the table's delta and the comparison block must agree."""
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    async_session.add(Staff(id=1, name='Master', position='Барбер', company_id=1))
    async_session.add_all([Client(id=n, name=f'Client {n}', company_id=1) for n in range(1, 6)])
    await async_session.flush()

    async_session.add_all([
        # only in the preset's baseline (24-29 Aug), not in the window ticked below
        Appointment(id=1, company_id=1, staff_id=1, client_id=1, date=date(2026, 8, 24), attendance=1),
        Appointment(id=2, company_id=1, staff_id=1, client_id=2, date=date(2026, 8, 27), attendance=1),
        Appointment(id=3, company_id=1, staff_id=1, client_id=3, date=date(2026, 9, 1), attendance=1),
        Appointment(id=4, company_id=1, staff_id=1, client_id=4, date=date(2026, 9, 2), attendance=1),
        Appointment(id=5, company_id=1, staff_id=1, client_id=5, date=date(2026, 9, 3), attendance=1),
    ])
    await async_session.commit()

    params = {
        'report_id': 'new_vs_returning_cross',
        'granularity': 'month',
        'start_date': '2026-08-31',
        'end_date': '2026-09-05',
        'period_preset': 'week',
    }
    compare = {'compare_start_date': '2026-08-27', 'compare_end_date': '2026-08-30'}
    without_compare = await client.get('/dashboard/reports/data', params=params)
    with_compare = await client.get('/dashboard/reports/data', params={**params, **compare})
    plain = await client.get(
        '/dashboard/reports/data',
        params={**{k: v for k, v in params.items() if k != 'period_preset'}, **compare},
    )

    assert without_compare.status_code == 200
    assert with_compare.status_code == 200
    delta = lambda r: {  # noqa: E731
        row['segment']: row['clients_change_pct'] for row in table_rows(r.json()['data'], 'segments')
    }
    # the preset still rules when nothing else was asked for...
    assert delta(without_compare)['Новые'] == 50.0
    # ...but an explicit window takes over, so the table cannot contradict the block beside it
    assert delta(with_compare) == delta(plain)
    assert delta(with_compare)['Новые'] != delta(without_compare)['Новые']


@pytest.mark.asyncio
async def test_dashboard_summary_client_visit_frequency_counts_branch_history(async_session):
    """Buckets follow the whole branch history, so a regular never reads as a first-timer."""
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    async_session.add(Staff(id=1, name='Master', position='Барбер', company_id=1))
    async_session.add_all([
        Client(id=1, name='First timer', company_id=1),
        Client(id=2, name='Returning', company_id=1),
        Client(id=3, name='Regular', company_id=1),
        Client(id=4, name='Absent in period', company_id=1),
    ])
    await async_session.flush()

    async_session.add_all([
        # one visit ever, inside the period
        Appointment(id=1, company_id=1, staff_id=1, client_id=1, date=date(2025, 3, 5), attendance=1),
        # one earlier visit plus one in the period
        Appointment(id=2, company_id=1, staff_id=1, client_id=2, date=date(2024, 11, 4), attendance=1),
        Appointment(id=3, company_id=1, staff_id=1, client_id=2, date=date(2025, 3, 6), attendance=1),
        # three earlier visits plus one in the period
        Appointment(id=4, company_id=1, staff_id=1, client_id=3, date=date(2024, 8, 1), attendance=1),
        Appointment(id=5, company_id=1, staff_id=1, client_id=3, date=date(2024, 9, 2), attendance=1),
        Appointment(id=6, company_id=1, staff_id=1, client_id=3, date=date(2024, 10, 3), attendance=1),
        Appointment(id=7, company_id=1, staff_id=1, client_id=3, date=date(2025, 3, 7), attendance=1),
        # later visits must not promote the first-timer out of the one-visit bucket
        Appointment(id=8, company_id=1, staff_id=1, client_id=1, date=date(2025, 4, 9), attendance=1),
        # history alone does not put a client into the period's base
        Appointment(id=9, company_id=1, staff_id=1, client_id=4, date=date(2024, 12, 12), attendance=1),
    ])
    await async_session.commit()

    summary = await dashboard_service.fetch_summary(
        async_session,
        date(2025, 3, 1),
        date(2025, 3, 31),
        company_id=1,
    )
    frequency = summary['visit_metrics']['client_visit_frequency']
    assert frequency['total_clients'] == 3
    assert frequency['one_visit']['count'] == 1
    assert frequency['two_to_three_visits']['count'] == 1
    assert frequency['four_plus_visits']['count'] == 1
    buckets = ('one_visit', 'two_to_three_visits', 'four_plus_visits')
    assert sum(frequency[key]['count'] for key in buckets) == frequency['total_clients']
    assert sum(frequency[key]['pct'] for key in buckets) == pytest.approx(100.0)


@pytest.mark.asyncio
async def test_average_check_uses_cash_income_and_business_denominator(async_session, client):
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Salon', group_id=1),
        Staff(id=1, name='Master', position='Барбер', company_id=1),
        Client(id=1, name='Client 1', company_id=1),
        Client(id=2, name='Client 2', company_id=1),
    ])
    await async_session.flush()
    async_session.add_all([
        AccountCatalog(
            company_id=1, account_id=1, title='Наличные', type=1,
            updated_at=datetime(2025, 1, 1),
        ),
        AccountCatalog(
            company_id=1, account_id=2, title='Бонусы', type=3,
            updated_at=datetime(2025, 1, 1),
        ),
        Appointment(id=1, company_id=1, staff_id=1, client_id=1, date=date(2025, 1, 5), attendance=1),
        Appointment(id=2, company_id=1, staff_id=1, client_id=1, date=date(2025, 1, 6), attendance=1),
        Appointment(id=3, company_id=1, staff_id=1, client_id=None, date=date(2025, 1, 7), attendance=1),
        Appointment(id=4, company_id=1, staff_id=1, client_id=None, date=date(2025, 1, 8), attendance=1),
        Appointment(id=5, company_id=1, staff_id=1, client_id=2, date=date(2025, 1, 9), attendance=0),
        Appointment(id=6, company_id=1, staff_id=1, client_id=2, date=date(2025, 2, 1), attendance=1),
        Appointment(id=7, company_id=1, staff_id=1, client_id=1, date=date(2025, 1, 14), attendance=1),
    ])
    await async_session.flush()
    async_session.add_all([
        FinancialTransaction(
            id=1, company_id=1, account_id=1, record_id=1, master_id=1,
            date=datetime(2025, 1, 5, 12), amount=100, sold_item_type='service',
        ),
        FinancialTransaction(
            id=2, company_id=1, account_id=1, record_id=2, master_id=1,
            date=datetime(2025, 1, 6, 12), amount=200, sold_item_type='service',
        ),
        FinancialTransaction(
            id=3, company_id=1, account_id=1, record_id=5, master_id=1,
            date=datetime(2025, 1, 9, 12), amount=500, sold_item_type='service',
        ),
        FinancialTransaction(
            id=4, company_id=1, account_id=1, record_id=1, master_id=1,
            date=datetime(2025, 1, 10, 12), amount=-50, sold_item_type='service',
        ),
        FinancialTransaction(
            id=5, company_id=1, account_id=2, record_id=1, master_id=1,
            date=datetime(2025, 1, 10, 12), amount=900, sold_item_type='service',
        ),
        FinancialTransaction(
            id=6, company_id=1, account_id=1, record_id=6, master_id=1,
            date=datetime(2025, 1, 15, 12), amount=400, sold_item_type='service',
        ),
        FinancialTransaction(
            id=7, company_id=1, account_id=1, master_id=1,
            date=datetime(2025, 1, 11, 12), amount=300,
            sold_item_type='goods_transaction', document_id=50,
        ),
        FinancialTransaction(
            id=8, company_id=1, account_id=1, client_id=1,
            date=datetime(2025, 1, 12, 12), amount=250,
            expense_title='Пополнение личного счета',
        ),
        FinancialTransaction(
            id=9, company_id=1, account_id=1,
            date=datetime(2025, 1, 13, 12), amount=75,
            expense_title='Прочий приход',
        ),
        GoodTransaction(
            id=1, company_id=1, master_id=1, document_id=50, type_id=1,
            good_id=1, amount=-1, date=datetime(2025, 1, 11, 12),
        ),
        GoodTransaction(
            id=2, company_id=1, master_id=1, document_id=50, type_id=1,
            good_id=2, amount=-2, date=datetime(2025, 1, 11, 12),
        ),
    ])
    await async_session.commit()

    partial = await get_summary(
        client,
        params={'start_date': '2025-01-01', 'end_date': '2025-01-31'},
    )
    async_session.add(
        SyncSourceState(
            company_id=1,
            source='financial_transactions_detail',
            period_start=date(2025, 1, 1),
            period_end=date(2025, 1, 31),
        )
    )
    await async_session.commit()
    ready = await get_summary(
        client,
        params={'start_date': '2025-01-01', 'end_date': '2025-01-31'},
    )

    assert partial.status_code == 200
    partial_avg = partial.json()['data']['average_check']
    assert partial_avg['source_status'] == 'partial'
    assert partial_avg['missing_components'] == ['personal_account_topups']

    avg = ready.json()['data']['average_check']
    assert avg['source_status'] == 'ready'
    assert avg['service_revenue'] == 700.0
    assert avg['goods_revenue'] == 300.0
    assert avg['topup_revenue'] == 250.0
    assert avg['completed_appointments'] == 5
    assert avg['unique_clients'] == 1
    assert avg['numerator'] == 1250.0
    assert avg['denominator'] == 5
    assert avg['total'] == 250.0


@pytest.mark.asyncio
async def test_summary_excludes_placeholder_admin_appointments_from_revenue_and_avg_check(async_session, client):
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Salon', group_id=1),
        Staff(id=1, name='Master', position='Барбер', company_id=1),
        Staff(id=2, name='Администратор Branch A', position='Администратор', company_id=1),
        Client(id=1, name='Client 1', company_id=1),
        Client(id=2, name='Client 2', company_id=1),
    ])
    await async_session.flush()
    async_session.add_all([
        Appointment(id=1, company_id=1, staff_id=1, client_id=1, date=date(2025, 1, 5), attendance=1),
        Appointment(id=2, company_id=1, staff_id=2, client_id=2, date=date(2025, 1, 5), attendance=1),
    ])
    await async_session.flush()
    async_session.add_all([
        FinancialTransaction(
            id=1, company_id=1, record_id=1, master_id=1,
            date=datetime(2025, 1, 5, 12), amount=1000, sold_item_type='service',
        ),
        FinancialTransaction(
            id=2, company_id=1, record_id=2, master_id=2,
            date=datetime(2025, 1, 5, 13), amount=9000, sold_item_type='service',
        ),
    ])
    await async_session.commit()

    bundle_response = await client.get(
        '/dashboard/bundle',
        params={'start_date': '2025-01-01', 'end_date': '2025-01-31', 'company_id': 1},
    )

    assert bundle_response.status_code == 200
    summary = bundle_response.json()['data']['summary']
    assert summary['revenue']['total'] == 1000.0
    assert summary['revenue']['appointments'] == 1
    assert summary['average_check']['numerator'] == 1000.0
    assert summary['average_check']['denominator'] == 1
    assert summary['average_check']['total'] == 1000.0

    daily = bundle_response.json()['data']['revenue_daily']
    assert daily == [{
        'date': '2025-01-05',
        'revenue': 1000.0,
        'service_revenue': 1000.0,
        'goods_revenue': 0.0,
        'topup_revenue': 0.0,
        'appointments': 1,
        'opz_qty': 0,
        'opz_pct': 0.0,
    }]


@pytest.mark.asyncio
async def test_dashboard_top_services_merges_same_service_name_across_branches(async_session, client):
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(portal_account_id=1, id=1, title='Salon 1', group_id=1))
    async_session.add(Company(portal_account_id=1, id=2, title='Salon 2', group_id=1))
    async_session.add(Staff(id=1, name='Master 1', position='Барбер', company_id=1))
    async_session.add(Staff(id=2, name='Master 2', position='Барбер', company_id=2))
    async_session.add(Client(id=1, name='Client 1', company_id=1, visits_count=1, last_visit_date=date(2025, 1, 10)))
    async_session.add(Client(id=2, name='Client 2', company_id=2, visits_count=1, last_visit_date=date(2025, 1, 11)))
    async_session.add_all([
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
            create_date=datetime(2025, 1, 9, 12, 0, 0),
            seance_length=3600,
            attendance=1,
        ),
        Appointment(
            id=2,
            company_id=2,
            staff_id=2,
            client_id=2,
            date=date(2025, 1, 11),
            datetime=datetime(2025, 1, 11, 12, 0, 0),
            create_date=datetime(2025, 1, 10, 12, 0, 0),
            seance_length=3600,
            attendance=1,
        ),
    ])
    await async_session.flush()
    async_session.add_all(
        [
            Transaction(
                id=1,
                appointment_id=1,
                service_id=10,
                service_title='Black Mask',
                cost=100.0,
                first_cost=100.0,
                amount=1,
                company_id=1,
            ),
            Transaction(
                id=2,
                appointment_id=2,
                service_id=20,
                service_title='Black Mask',
                cost=200.0,
                first_cost=200.0,
                amount=2,
                company_id=2,
            ),
            Transaction(
                id=3,
                appointment_id=1,
                service_id=30,
                service_title='Комплексное мытьё головы',
                cost=50.0,
                first_cost=50.0,
                amount=1,
                company_id=1,
            ),
            Transaction(
                id=4,
                appointment_id=2,
                service_id=40,
                service_title='Комплексное мытье головы',
                cost=75.0,
                first_cost=75.0,
                amount=1,
                company_id=2,
            ),
            Transaction(
                id=5,
                appointment_id=1,
                service_id=50,
                service_title='Стрижка',
                cost=80.0,
                first_cost=80.0,
                amount=1,
                company_id=1,
            ),
            FinancialTransaction(
                id=1,
                date=datetime(2025, 1, 10, 12, 0, 0),
                amount=100.0,
                record_id=1,
                visit_id=1,
                sold_item_id=10,
                sold_item_type='service',
                master_id=1,
                company_id=1,
            ),
            FinancialTransaction(
                id=2,
                date=datetime(2025, 1, 11, 12, 0, 0),
                amount=400.0,
                record_id=2,
                visit_id=2,
                sold_item_id=20,
                sold_item_type='service',
                master_id=2,
                company_id=2,
            ),
            FinancialTransaction(
                id=3,
                date=datetime(2025, 1, 10, 12, 0, 0),
                amount=50.0,
                record_id=1,
                visit_id=1,
                sold_item_id=30,
                sold_item_type='service',
                master_id=1,
                company_id=1,
            ),
            FinancialTransaction(
                id=4,
                date=datetime(2025, 1, 11, 12, 0, 0),
                amount=75.0,
                record_id=2,
                visit_id=2,
                sold_item_id=40,
                sold_item_type='service',
                master_id=2,
                company_id=2,
            ),
            FinancialTransaction(
                id=5,
                date=datetime(2025, 1, 10, 12, 0, 0),
                amount=80.0,
                record_id=1,
                visit_id=1,
                sold_item_id=50,
                sold_item_type='service',
                master_id=1,
                company_id=1,
            ),
            *extra_service(1, 10),
            *extra_service(2, 20),
        ]
    )
    await async_session.commit()

    r = await client.get(
        '/dashboard/bundle',
        params={'start_date': '2025-01-01', 'end_date': '2025-01-31'},
    )

    assert r.status_code == 200
    rows = r.json()['data']['top_services']
    assert len(rows) == 3

    black_mask = next(row for row in rows if row['title'] == 'Black Mask')
    assert black_mask['sold'] == 3
    assert black_mask['revenue'] == 500.0
    assert black_mask['service_count'] == 2
    assert black_mask['branch_count'] == 2

    wash = next(row for row in rows if row['title'].replace('ё', 'е') == 'Комплексное мытье головы')
    assert wash['sold'] == 2
    assert wash['revenue'] == 125.0
    assert wash['service_count'] == 2
    assert wash['branch_count'] == 2

    extra_rows = r.json()['data']['extra_services']
    assert len(extra_rows) == 1
    assert extra_rows[0]['title'] == 'Black Mask'
    assert extra_rows[0]['sold'] == 3
    assert extra_rows[0]['revenue'] == 500.0
    assert extra_rows[0]['service_count'] == 2
    assert extra_rows[0]['branch_count'] == 2


@pytest.mark.asyncio
async def test_dashboard_bundle_returns_all_extra_services_without_default_limit(async_session, client):
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(portal_account_id=1, id=1, title='Salon', group_id=1))
    async_session.add(Staff(id=1, name='Master', position='Барбер', company_id=1))
    async_session.add(Client(id=1, name='Client', company_id=1))
    await async_session.flush()
    async_session.add(
        Appointment(
            id=1,
            company_id=1,
            staff_id=1,
            client_id=1,
            date=date(2025, 1, 10),
            datetime=datetime(2025, 1, 10, 12, 0, 0),
            create_date=datetime(2025, 1, 9, 12, 0, 0),
            seance_length=3600,
            attendance=1,
        )
    )
    for index in range(55):
        service_id = 1000 + index
        async_session.add_all(extra_service(1, service_id))
        async_session.add(
            Transaction(
                id=index + 1,
                appointment_id=1,
                service_id=service_id,
                service_title=f'Extra {index}',
                cost=100.0 + index,
                first_cost=100.0 + index,
                amount=1,
                company_id=1,
            )
        )
        async_session.add(
            FinancialTransaction(
                id=index + 1,
                date=datetime(2025, 1, 10, 12, 0, 0),
                amount=100.0 + index,
                record_id=1,
                visit_id=1,
                sold_item_id=service_id,
                sold_item_type='service',
                master_id=1,
                company_id=1,
            )
        )
    await async_session.commit()

    bundle = await client.get(
        '/dashboard/bundle',
        params={'start_date': '2025-01-01', 'end_date': '2025-01-31'},
    )

    assert bundle.status_code == 200
    assert len(bundle.json()['data']['extra_services']) == 55


@pytest.mark.asyncio
async def test_extra_service_labels_are_scoped_to_branch_in_calculations(async_session, client):
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(portal_account_id=1, id=1, title='Salon 1', group_id=1))
    async_session.add(Company(portal_account_id=1, id=2, title='Salon 2', group_id=1))
    async_session.add(Staff(id=1, name='Master 1', position='Барбер', company_id=1))
    async_session.add(Staff(id=2, name='Master 2', position='Барбер', company_id=2))
    async_session.add(Client(id=1, name='Client 1', company_id=1, visits_count=1, last_visit_date=date(2025, 1, 10)))
    async_session.add(Client(id=2, name='Client 2', company_id=2, visits_count=1, last_visit_date=date(2025, 1, 11)))
    await async_session.flush()
    async_session.add_all([
        Appointment(
            id=1,
            company_id=1,
            staff_id=1,
            client_id=1,
            date=date(2025, 1, 10),
            datetime=datetime(2025, 1, 10, 12, 0, 0),
            create_date=datetime(2025, 1, 9, 12, 0, 0),
            seance_length=3600,
            attendance=1,
        ),
        Appointment(
            id=2,
            company_id=2,
            staff_id=2,
            client_id=2,
            date=date(2025, 1, 11),
            datetime=datetime(2025, 1, 11, 12, 0, 0),
            create_date=datetime(2025, 1, 10, 12, 0, 0),
            seance_length=3600,
            attendance=1,
        ),
    ])
    await async_session.flush()
    async_session.add_all(
        [
            Transaction(
                id=1,
                appointment_id=1,
                service_id=10,
                service_title='Branch-only extra',
                cost=100.0,
                first_cost=100.0,
                amount=1,
                company_id=1,
            ),
            Transaction(
                id=2,
                appointment_id=2,
                service_id=10,
                service_title='Branch-only extra',
                cost=200.0,
                first_cost=200.0,
                amount=1,
                company_id=2,
            ),
            FinancialTransaction(
                id=1,
                date=datetime(2025, 1, 10, 12, 0, 0),
                amount=100.0,
                record_id=1,
                visit_id=1,
                sold_item_id=10,
                sold_item_type='service',
                master_id=1,
                company_id=1,
            ),
            FinancialTransaction(
                id=2,
                date=datetime(2025, 1, 11, 12, 0, 0),
                amount=200.0,
                record_id=2,
                visit_id=2,
                sold_item_id=10,
                sold_item_type='service',
                master_id=2,
                company_id=2,
            ),
            *extra_service(1, 10),
        ]
    )
    await async_session.commit()

    all_summary = await get_summary(
        client,
        params={'start_date': '2025-01-01', 'end_date': '2025-01-31'},
    )
    branch_summary = await get_summary(
        client,
        params={'start_date': '2025-01-01', 'end_date': '2025-01-31', 'company_id': 1},
    )
    other_branch_summary = await get_summary(
        client,
        params={'start_date': '2025-01-01', 'end_date': '2025-01-31', 'company_id': 2},
    )
    extra_services = await client.get(
        '/dashboard/bundle',
        params={'start_date': '2025-01-01', 'end_date': '2025-01-31'},
    )

    all_data = all_summary.json()['data']
    branch_data = branch_summary.json()['data']
    other_branch_data = other_branch_summary.json()['data']

    assert all_summary.status_code == 200
    assert branch_summary.status_code == 200
    assert other_branch_summary.status_code == 200
    assert all_data['revenue']['service_revenue'] == 300.0
    assert all_data['revenue']['extra_service_revenue'] == 100.0
    assert all_data['revenue']['extra_service_count'] == 1.0
    assert branch_data['revenue']['extra_service_revenue'] == 100.0
    assert branch_data['revenue']['extra_service_count'] == 1.0
    assert other_branch_data['revenue']['extra_service_revenue'] == 0.0
    assert other_branch_data['revenue']['extra_service_count'] == 0.0

    assert extra_services.status_code == 200
    extra_rows = extra_services.json()['data']['extra_services']
    assert len(extra_rows) == 1
    assert extra_rows[0]['sold'] == 1
    assert extra_rows[0]['revenue'] == 100.0
    assert extra_rows[0]['branch_count'] == 1


@pytest.mark.asyncio
async def test_dashboard_bundle_filters_by_staff(async_session, client):
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    async_session.add(Staff(id=1, name='Master 1', position='Барбер', company_id=1))
    async_session.add(Staff(id=2, name='Master 2', position='Барбер', company_id=1))
    async_session.add(Client(id=1, name='Client 1', company_id=1))
    async_session.add(Client(id=2, name='Client 2', company_id=1))
    await async_session.flush()
    async_session.add_all([
        Appointment(
            id=1,
            company_id=1,
            staff_id=1,
            client_id=1,
            date=date(2025, 1, 10),
            datetime=datetime(2025, 1, 10, 12, 0, 0),
            create_date=datetime(2025, 1, 9, 12, 0, 0),
            seance_length=3600,
            attendance=1,
        ),
        Appointment(
            id=2,
            company_id=1,
            staff_id=2,
            client_id=2,
            date=date(2025, 1, 10),
            datetime=datetime(2025, 1, 10, 14, 0, 0),
            create_date=datetime(2025, 1, 9, 14, 0, 0),
            seance_length=3600,
            attendance=1,
        ),
        Appointment(
            id=3,
            company_id=1,
            staff_id=1,
            client_id=1,
            date=date(2025, 2, 10),
            datetime=datetime(2025, 2, 10, 12, 0, 0),
            create_date=datetime(2025, 1, 10, 18, 0, 0),
            seance_length=3600,
            attendance=0,
        ),
    ])
    await async_session.flush()
    async_session.add_all(
        [
            Transaction(
                id=1,
                appointment_id=1,
                service_id=10,
                service_title='Cut 1',
                cost=1000.0,
                first_cost=1000.0,
                amount=1,
                company_id=1,
            ),
            Transaction(
                id=2,
                appointment_id=2,
                service_id=20,
                service_title='Cut 2',
                cost=2000.0,
                first_cost=2000.0,
                amount=1,
                company_id=1,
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
            FinancialTransaction(
                id=2,
                date=datetime(2025, 1, 10, 14, 0, 0),
                amount=2000.0,
                record_id=2,
                visit_id=2,
                sold_item_id=20,
                sold_item_type='service',
                master_id=2,
                company_id=1,
            ),
            FinancialTransaction(
                id=3,
                date=datetime(2025, 1, 10, 13, 0, 0),
                amount=300.0,
                record_id=1,
                visit_id=1,
                sold_item_id=1,
                sold_item_type='goods_transaction',
                master_id=None,
                company_id=1,
            ),
            FinancialTransaction(
                id=4,
                date=datetime(2025, 1, 10, 15, 0, 0),
                amount=700.0,
                record_id=2,
                visit_id=2,
                sold_item_id=2,
                sold_item_type='goods_transaction',
                master_id=None,
                company_id=1,
            ),
            GoodTransaction(
                id=1,
                document_id=1,
                type_id=1,
                amount=-1.0,
                cost=300.0,
                master_id=1,
                company_id=1,
                date=datetime(2025, 1, 10, 13, 0, 0),
            ),
            GoodTransaction(
                id=2,
                document_id=2,
                type_id=1,
                amount=-1.0,
                cost=700.0,
                master_id=2,
                company_id=1,
                date=datetime(2025, 1, 10, 15, 0, 0),
            ),
        ]
    )
    await async_session.commit()

    r = await client.get(
        '/dashboard/bundle',
        params={
            'start_date': '2025-01-01',
            'end_date': '2025-01-31',
            'staff_id': 1,
        },
    )
    branch_response = await client.get(
        '/dashboard/bundle',
        params={
            'start_date': '2025-01-01',
            'end_date': '2025-01-31',
            'company_id': 1,
        },
    )
    second_staff_response = await client.get(
        '/dashboard/bundle',
        params={
            'start_date': '2025-01-01',
            'end_date': '2025-01-31',
            'staff_id': 2,
        },
    )

    assert r.status_code == 200
    data = r.json()['data']
    assert data['summary']['revenue']['total'] == 1300.0
    assert data['summary']['revenue']['appointments'] == 1
    assert data['summary']['visit_metrics']['opz_qty'] == 1.0
    assert data['summary']['visit_metrics']['opz_pct'] == 100.0
    assert data['revenue_daily'] == [
        {
            'date': '2025-01-10',
            'revenue': 1300.0,
                'service_revenue': 1000.0,
                'goods_revenue': 300.0,
                'topup_revenue': 0.0,
                'appointments': 1,
                'opz_qty': 1,
                'opz_pct': 100.0,
            }
        ]
    assert [row['title'] for row in data['top_services']] == ['Cut 1']
    branch_goods_revenue = branch_response.json()['data']['summary']['revenue']['goods_revenue']
    second_staff_goods_revenue = second_staff_response.json()['data']['summary']['revenue']['goods_revenue']
    assert data['summary']['revenue']['goods_revenue'] == 300.0
    assert second_staff_goods_revenue == 700.0
    assert data['summary']['revenue']['goods_revenue'] + second_staff_goods_revenue == branch_goods_revenue


@pytest.mark.asyncio
async def test_goods_revenue_uses_stock_operation_seller_not_appointment_master(async_session):
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Salon', group_id=1),
        Staff(id=1, name='Service master', position='Барбер', company_id=1),
        Staff(id=2, name='Seller', position='Администратор', company_id=1, user_id=500),
    ])
    await async_session.flush()
    async_session.add_all([
        Appointment(
            id=1,
            external_id=101,
            company_id=1,
            staff_id=1,
            date=date(2025, 1, 10),
            datetime=datetime(2025, 1, 10, 12),
            attendance=1,
        ),
        Appointment(
            id=2,
            external_id=102,
            company_id=1,
            staff_id=2,
            date=date(2025, 1, 11),
            datetime=datetime(2025, 1, 11, 12),
            attendance=1,
        ),
        GoodTransaction(
            id=10,
            external_id=501,
            company_id=1,
            type_id=1,
            amount=-1,
            cost=3600,
            master_id=2,
            date=datetime(2025, 1, 10, 12),
        ),
        FinancialTransaction(
            id=1,
            company_id=1,
            record_id=101,
            sold_item_id=501,
            sold_item_type='goods_transaction',
            amount=3600,
            date=datetime(2025, 1, 10, 12),
        ),
        # A payment without its stock operation stays in the branch total but must
        # not be credited to the appointment master.
        FinancialTransaction(
            id=2,
            company_id=1,
            record_id=102,
            sold_item_id=999,
            sold_item_type='goods_transaction',
            amount=700,
            date=datetime(2025, 1, 11, 12),
        ),
    ])
    await async_session.commit()

    service_master = await dashboard_service.fetch_summary(
        async_session,
        date(2025, 1, 1),
        date(2025, 1, 31),
        company_id=1,
        staff_id=1,
    )
    seller = await dashboard_service.fetch_summary(
        async_session,
        date(2025, 1, 1),
        date(2025, 1, 31),
        company_id=1,
        staff_id=2,
    )
    branch = await dashboard_service.fetch_summary(
        async_session,
        date(2025, 1, 1),
        date(2025, 1, 31),
        company_id=1,
    )
    plan_fact = await fetch_plan_fact(
        async_session,
        date(2025, 1, 1),
        date(2025, 1, 31),
        company_id=1,
        for_ratings=True,
    )
    seller_group = next(group for group in plan_fact['groups'] if group['staff_id'] == 2)
    seller_metrics = {cell['code']: cell for cell in seller_group['metrics']}

    assert service_master['revenue']['goods_revenue'] == 0.0
    assert seller['revenue']['goods_revenue'] == 3600.0
    assert seller['revenue']['total'] == 3600.0
    assert branch['revenue']['goods_revenue'] == 4300.0
    # The seller is an administrator: no revenue metric in Plan/fact, the Overview still counts it.
    assert 'revenue' not in seller_metrics


@pytest.mark.asyncio
async def test_unmatched_goods_payment_is_not_attributed_to_appointment_master(async_session):
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    async_session.add_all([
        Staff(id=1, name='External match', position='Барбер', company_id=1),
        Staff(id=2, name='Local fallback', position='Барбер', company_id=1),
    ])
    await async_session.flush()

    # The payment has no matching stock operation, so neither possible appointment
    # master is evidence of who sold the product.
    async_session.add_all([
        Appointment(
            id=10,
            external_id=77,
            company_id=1,
            staff_id=1,
            date=date(2025, 1, 10),
            datetime=datetime(2025, 1, 10, 12, 0, 0),
            attendance=1,
        ),
        Appointment(
            id=77,
            external_id=None,
            company_id=1,
            staff_id=2,
            date=date(2025, 1, 11),
            datetime=datetime(2025, 1, 11, 12, 0, 0),
            attendance=1,
        ),
        FinancialTransaction(
            id=1,
            date=datetime(2025, 1, 10, 12, 0, 0),
            amount=300.0,
            record_id=77,
            sold_item_type='goods_transaction',
            master_id=None,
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

    parent_cells = {cell['code']: cell for cell in result['parent_group']['metrics']}
    staff_group = next(group for group in result['groups'] if group['staff_id'] == 1)
    fallback_group = next(group for group in result['groups'] if group['staff_id'] == 2)
    staff_cells = {cell['code']: cell for cell in staff_group['metrics']}
    fallback_cells = {cell['code']: cell for cell in fallback_group['metrics']}
    external_rows = await reports_goods.fetch_paid_goods_rows(
        async_session,
        date(2025, 1, 1),
        date(2025, 1, 31),
        company_id=1,
        staff_id=1,
    )
    fallback_rows = await reports_goods.fetch_paid_goods_rows(
        async_session,
        date(2025, 1, 1),
        date(2025, 1, 31),
        company_id=1,
        staff_id=2,
    )
    assert parent_cells['revenue']['fact'] == 300.0
    assert staff_cells['revenue']['fact'] == 0.0
    assert fallback_cells['revenue']['fact'] == 0.0
    assert external_rows == []
    assert fallback_rows == []


@pytest.mark.asyncio
async def test_dashboard_services_api_assigns_a_kpi_group(async_session):
    async_session.add(PortalAccount(id=1, label='Tenant', created_at=datetime(2025, 1, 1)))
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1, portal_account_id=1))
    async_session.add(kpi_group(1, 'wax_qty', tenant_id=1))
    async_session.add_all([
        ServiceCatalog(
            company_id=1, service_id=10, title='Black Mask', price_min=500, duration=30, category_title='Care',
            updated_at=datetime(2025, 1, 1, 0, 0, 0),
        ),
        ServiceCatalog(
            company_id=1, service_id=20, title='Unused legacy service', category_title='Care',
            updated_at=datetime(2025, 1, 1, 0, 0, 0),
        ),
    ])
    await async_session.commit()

    override_db = session_override(async_session)

    app.dependency_overrides[api.get_async_db] = override_db
    transport = ASGITransport(app=app)
    async with AsyncClient(
        transport=transport, base_url='http://test', headers={'X-Portal-Account-Id': '1'}
    ) as client:
        listed = await client.get('/dashboard/services', params={'company_id': 1})
        assert listed.status_code == 200
        data = listed.json()['data']
        assert [item['service_id'] for item in data['rows']] == [10, 20]
        assert [(item['kpi_group_id'], item['reviewed']) for item in data['rows']] == [(None, False)] * 2
        assert data['unreviewed_count'] == 2 and data['total'] == 2
        assert [group['id'] for group in data['groups']] == [1]

        patched = await client.patch('/dashboard/services', json={
            'row_changes': [{'company_id': 1, 'service_id': 10, 'kpi_group_id': 1}],
        })
        assert patched.status_code == 200
        grouped = (await client.get('/dashboard/services', params={'company_id': 1})).json()['data']
        assert [(r['kpi_group_id'], r['reviewed']) for r in grouped['rows']] == [(1, True), (None, False)]
        assert grouped['unreviewed_count'] == 1

        unpatched = await client.patch('/dashboard/services', json={
            'row_changes': [{'company_id': 1, 'service_id': 10, 'kpi_group_id': None}],
        })
        assert unpatched.status_code == 200
        again = (await client.get('/dashboard/services', params={'company_id': 1})).json()['data']
        # Reviewed without a group is not the same as never looked at.
        assert (again['rows'][0]['kpi_group_id'], again['rows'][0]['reviewed']) == (None, True)


async def _seed_one_tenant_with_two_services(async_session):
    async_session.add_all([
        PortalAccount(id=1, label='Tenant', created_at=datetime(2025, 1, 1)),
        Group(id=1, title='G1'),
        Company(id=1, title='Salon', group_id=1, portal_account_id=1),
        kpi_group(1, 'wax_qty', tenant_id=1),
        ServiceCatalog(
            company_id=1, service_id=10, title='Black Mask', category_title='Care', updated_at=datetime(2025, 1, 1),
        ),
        ServiceCatalog(
            company_id=1, service_id=20, title='Head Care', category_title='Care', updated_at=datetime(2025, 1, 1),
        ),
    ])
    await async_session.commit()


@pytest.mark.asyncio
async def test_dashboard_service_batch_update_is_atomic_and_normalized(async_session, client):
    await _seed_one_tenant_with_two_services(async_session)

    updated = await client.patch('/dashboard/services', json={
        'row_changes': [{'company_id': 1, 'service_id': 10, 'kpi_group_id': 1}],
    })
    ungrouped = await client.patch('/dashboard/services', json={
        'row_changes': [{'company_id': 1, 'service_id': 10, 'kpi_group_id': None}],
    })
    no_op = await client.patch('/dashboard/services', json={'row_changes': []})
    rolled_back = await client.patch('/dashboard/services', json={
        'row_changes': [
            {'company_id': 1, 'service_id': 20, 'kpi_group_id': 1},
            {'company_id': 1, 'service_id': 999, 'kpi_group_id': 1},
        ],
    })

    assert updated.status_code == 200, updated.text
    normalized_row = updated.json()['data']['rows'][0]
    assert {key: normalized_row[key] for key in ('company_id', 'service_id', 'kpi_group_id', 'reviewed')} == {
        'company_id': 1,
        'service_id': 10,
        'kpi_group_id': 1,
        'reviewed': True,
    }
    assert normalized_row['mutation_updated_at']
    assert ungrouped.status_code == 200
    assert ungrouped.json()['data']['rows'][0]['kpi_group_id'] is None
    assert no_op.status_code == 200
    assert no_op.json()['data'] == {'rows': []}
    assert rolled_back.status_code == 400
    assert rolled_back.json()['detail'] == 'unknown service for company'

    members = (await async_session.execute(select(KpiGroupService))).scalars().all()
    assert [(row.company_id, row.service_id, row.group_id) for row in members] == [(1, 10, None)]

    events = (await async_session.execute(
        select(PortalAuditEvent).where(PortalAuditEvent.action == 'kpi_group_services.updated')
    )).scalars().all()
    # Two saves changed memberships; the empty batch and the rejected one left no trace.
    assert [event.metadata_json['rows'] for event in events] == [
        [{'company_id': 1, 'service_id': 10, 'old_group_id': None, 'new_group_id': 1, 'old_reviewed': False}],
        [{'company_id': 1, 'service_id': 10, 'old_group_id': 1, 'new_group_id': None, 'old_reviewed': True}],
    ]


@pytest.mark.asyncio
async def test_dashboard_service_batch_reports_a_lost_first_membership_race_as_conflict(
    async_session,
    monkeypatch,
    client,
    freeze_now,
):
    freeze_now(datetime(2025, 3, 20, 12))
    await _seed_one_tenant_with_two_services(async_session)
    real_flush = async_session.flush

    async def flush_after_rival_insert(*args, **kwargs):
        # The other tab's first membership stretch (it starts with the current month, as every edit does) lands after
        # this save looked for one and found none.
        monkeypatch.setattr(async_session, 'flush', real_flush)
        await async_session.execute(insert(KpiGroupService).values(
            company_id=1, service_id=10, valid_from=date(2025, 3, 1), valid_to=KPI_OPEN_END, group_id=1,
            updated_at=datetime(2025, 1, 2),
        ))
        await real_flush(*args, **kwargs)

    monkeypatch.setattr(async_session, 'flush', flush_after_rival_insert)
    response = await client.patch('/dashboard/services', json={
        'row_changes': [{'company_id': 1, 'service_id': 10, 'kpi_group_id': None}],
    })

    assert response.status_code == 409
    assert (await async_session.execute(select(PortalAuditEvent))).scalars().all() == []


@pytest.mark.asyncio
async def test_dashboard_service_batch_rolls_back_after_partial_apply(async_session, monkeypatch):
    await _seed_one_tenant_with_two_services(async_session)

    async def failing_commit():
        raise RuntimeError('forced failure at commit')

    monkeypatch.setattr(async_session, 'commit', failing_commit)

    with pytest.raises(RuntimeError, match='forced failure at commit'):
        await save_service_management(
            async_session,
            row_changes=[
                {'company_id': 1, 'service_id': 10, 'kpi_group_id': 1},
                {'company_id': 1, 'service_id': 20, 'kpi_group_id': 1},
            ],
            allowed_company_ids=[1],
            actor_user_id=None,
            portal_account_id=None,
        )

    # Both memberships were flushed before the commit failed; the rollback must take them back.
    assert (await async_session.execute(select(KpiGroupService))).scalars().all() == []


@pytest.mark.asyncio
async def test_dashboard_service_batch_validates_changes_and_branch_scope(async_session, client):
    async_session.add(Group(id=1, title='G1'))
    async_session.add_all([
        Company(id=1, title='Allowed', group_id=1, portal_account_id=1),
        Company(id=2, title='Foreign', group_id=1, portal_account_id=2),
        PortalAccount(id=1, label='Tenant', created_at=datetime(2025, 1, 1)),
        PortalAccount(id=2, label='Other tenant', created_at=datetime(2025, 1, 1)),
        PortalBranch(portal_account_id=1, company_id=1),
        ServiceCatalog(company_id=1, service_id=10, title='Allowed', updated_at=datetime(2025, 1, 1)),
        ServiceCatalog(company_id=2, service_id=20, title='Foreign', updated_at=datetime(2025, 1, 1)),
    ])
    await async_session.commit()

    async def override_access():
        return AccessContext.from_user(
            user_id=10,
            role='branch_admin',
            portal_account_id=1,
            company_ids=[1],
        )

    app.dependency_overrides[dashboard_routes.get_dashboard_access] = override_access
    foreign = await client.patch('/dashboard/services', json={
        'row_changes': [{'company_id': 2, 'service_id': 20, 'kpi_group_id': None}],
    })
    empty_row = await client.patch('/dashboard/services', json={
        'row_changes': [{'company_id': 1, 'service_id': 10}],
    })
    legacy_flag = await client.patch('/dashboard/services', json={
        'row_changes': [{'company_id': 1, 'service_id': 10, 'is_extra': True}],
    })
    duplicate_rows = await client.patch('/dashboard/services', json={
        'row_changes': [
            {'company_id': 1, 'service_id': 10, 'kpi_group_id': None},
            {'company_id': 1, 'service_id': 10, 'kpi_group_id': None},
        ],
    })
    text_group = await client.patch('/dashboard/services', json={
        'row_changes': [{'company_id': 1, 'service_id': 10, 'kpi_group_id': 'wax'}],
    })

    assert foreign.status_code == 400
    assert foreign.json()['detail'] == 'company is not allowed'
    # The group key is required: a stale tab still sending `is_extra` must not silently mark a service reviewed.
    assert empty_row.status_code == 422
    assert legacy_flag.status_code == 422
    assert duplicate_rows.status_code == 422
    assert text_group.status_code == 422


@pytest.mark.asyncio
async def test_service_report_cards_use_complete_overview_totals_beyond_top_25(
    async_session,
    monkeypatch,
):
    factual_at = datetime(2026, 8, 1, 12)
    monkeypatch.setattr(dashboard_reports, '_report_now', lambda: factual_at)
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Salon', group_id=1),
        Staff(id=1, name='Master', position='Барбер', company_id=1),
        Appointment(
            id=1,
            company_id=1,
            staff_id=1,
            date=date(2026, 8, 1),
            datetime=datetime(2026, 8, 1, 10),
            attendance=1,
        ),
    ])
    expected_revenue = 0.0
    for index in range(30):
        service_id = 100 + index
        amount = float(index + 1)
        expected_revenue += amount
        async_session.add(Transaction(
            id=index + 1,
            appointment_id=1,
            service_id=service_id,
            service_title=f'Service {index:02}',
            amount=1,
            company_id=1,
        ))
        async_session.add(FinancialTransaction(
            id=index + 1,
            company_id=1,
            master_id=1,
            record_id=1,
            sold_item_id=service_id,
            sold_item_type='service',
            date=datetime(2026, 8, 1, 10),
            amount=amount,
        ))
    async_session.add(Transaction(
        id=31,
        appointment_id=1,
        service_id=999,
        service_title='Included package service',
        amount=1,
        company_id=1,
    ))
    await async_session.commit()

    report = await dashboard_reports.fetch_report_data(
        async_session,
        'avg_check_by_service',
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
    complete_detail = await dashboard_service.fetch_top_services(
        async_session,
        date(2026, 8, 1),
        date(2026, 8, 1),
        company_id=1,
        limit=None,
        factual_at=factual_at,
    )
    cards = {card['label']: card['value'] for card in report['cards']}
    services_table = next(table for table in report['tables'] if table['id'] == 'services')

    assert cards['Выручка услуг'] == expected_revenue
    assert cards['Выручка услуг'] == overview['revenue']['service_revenue']
    assert cards['Услуг оказано'] == overview['revenue']['service_count'] == 31.0
    assert len(services_table['rows']) == 31
    free_service = next(
        row for row in complete_detail if row['title'] == 'Included package service'
    )
    assert free_service['sold'] == 1
    assert free_service['revenue'] == 0.0


@pytest.mark.asyncio
async def test_client_report_exposes_anonymous_residual_and_reconciles_totals(
    async_session,
    monkeypatch,
):
    factual_at = datetime(2026, 8, 1, 12)
    monkeypatch.setattr(dashboard_reports, '_report_now', lambda: factual_at)
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Salon', group_id=1),
        Staff(id=1, name='Master', position='Барбер', company_id=1),
        Client(id=1, name='Known client', company_id=1),
        Appointment(
            id=1,
            company_id=1,
            staff_id=1,
            client_id=1,
            date=date(2026, 7, 1),
            datetime=datetime(2026, 7, 1, 10),
            attendance=1,
        ),
        Appointment(
            id=2,
            company_id=1,
            staff_id=1,
            client_id=None,
            date=date(2026, 7, 1),
            datetime=datetime(2026, 7, 1, 11),
            attendance=1,
        ),
        FinancialTransaction(
            id=1,
            company_id=1,
            master_id=1,
            record_id=1,
            sold_item_id=10,
            sold_item_type='service',
            date=datetime(2026, 7, 1, 10),
            amount=100.0,
        ),
        FinancialTransaction(
            id=2,
            company_id=1,
            master_id=1,
            record_id=2,
            sold_item_id=10,
            sold_item_type='service',
            date=datetime(2026, 7, 1, 11),
            amount=200.0,
        ),
    ])
    await async_session.commit()

    report = await dashboard_reports.fetch_report_data(
        async_session,
        'top_clients_pareto',
        date(2026, 7, 1),
        date(2026, 7, 1),
        company_id=1,
    )
    overview = await dashboard_service.fetch_summary(
        async_session,
        date(2026, 7, 1),
        date(2026, 7, 1),
        company_id=1,
        factual_at=factual_at,
    )
    cards = {card['label']: card['value'] for card in report['cards']}

    assert cards['Клиентов'] == overview['visit_metrics']['unique_clients'] == 1
    assert cards['Визитов'] == overview['revenue']['appointments'] == 2
    assert cards['Выручка клиентов'] == overview['revenue']['service_revenue'] == 300.0
    # The part without a client card is one residual line, so the table still adds up to the whole.
    pareto = table_rows(report, 'client_pareto')
    residual = [row for row in pareto if row['bucket'] == 'Оплаты без клиента']
    assert [(row['clients'], row['revenue']) for row in residual] == [(None, 200.0)]
    assert sum(row['revenue_pct'] for row in pareto) == pytest.approx(100.0)


@pytest.mark.asyncio
async def test_linked_masterless_topup_reconciles_staff_overview_plan_fact_and_yoy(
    async_session,
    monkeypatch,
):
    factual_at = datetime(2026, 8, 1, 12)
    monkeypatch.setattr(dashboard_reports, '_report_now', lambda: factual_at)
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Salon', group_id=1),
        Staff(id=1, name='Master', position='Барбер', company_id=1),
        Appointment(
            id=1,
            external_id=77,
            company_id=1,
            staff_id=1,
            date=date(2024, 1, 10),
            datetime=datetime(2024, 1, 10, 10),
            attendance=1,
        ),
        FinancialTransaction(
            id=1,
            company_id=1,
            master_id=None,
            record_id=77,
            sold_item_type='personal_account',
            expense_title='Пополнение личного счета',
            date=datetime(2025, 7, 1, 12),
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
            period_start=date(2024, 1, 1),
            period_end=date(2025, 12, 31),
        ))
    await async_session.commit()

    branch_overview = await dashboard_service.fetch_summary(
        async_session,
        date(2025, 1, 1),
        date(2025, 12, 31),
        company_id=1,
        factual_at=factual_at,
    )
    staff_overview = await dashboard_service.fetch_summary(
        async_session,
        date(2025, 1, 1),
        date(2025, 12, 31),
        company_id=1,
        staff_id=1,
        factual_at=factual_at,
    )
    plan_fact = await fetch_plan_fact(
        async_session,
        date(2025, 1, 1),
        date(2025, 12, 31),
        company_id=1,
        for_ratings=True,
    )
    yoy = await dashboard_reports.fetch_report_data(
        async_session,
        'year_over_year',
        date(2025, 1, 1),
        date(2025, 12, 31),
        staff_id=1,
        company_id=1,
    )

    parent_cells = {
        cell['code']: cell for cell in plan_fact['parent_group']['metrics']
    }
    staff_group = next(group for group in plan_fact['groups'] if group['staff_id'] == 1)
    staff_cells = {cell['code']: cell for cell in staff_group['metrics']}
    yoy_2025 = next(row for row in table_rows(yoy, 'years') if row['year'] == 2025)

    assert branch_overview['revenue']['topup_revenue'] == 250.0
    assert staff_overview['revenue']['topup_revenue'] == 250.0
    assert parent_cells['revenue']['fact'] == 250.0
    assert staff_cells['revenue']['fact'] == 250.0
    assert yoy_2025['topup_revenue'] == 250.0
    assert yoy_2025['revenue'] == 250.0
    # A tenant that does use personal accounts keeps the column: it is a
    # component of total revenue, so hiding it would leave Выручка unexplained.
    years_table = next(table for table in yoy['tables'] if table['id'] == 'years')
    assert 'topup_revenue' in {column['key'] for column in years_table['columns']}


@pytest.mark.asyncio
async def test_cosmetics_metrics_drop_certificates_but_goods_revenue_keeps_them(async_session):
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Salon', group_id=1),
        Staff(id=1, name='Master', position='Барбер', company_id=1),
        GoodCategoryCatalog(
            company_id=1, category_id=1, title='Основные товары',
            updated_at=datetime(2025, 1, 1),
        ),
        GoodCategoryCatalog(
            company_id=1, category_id=2, title='Сертификаты Сеть',
            updated_at=datetime(2025, 1, 1),
        ),
        GoodCatalog(
            company_id=1, good_id=10, title='Помада', category_id=1,
            updated_at=datetime(2025, 1, 1),
        ),
        # Sold as a plain title; only the catalog category marks it as a certificate.
        GoodCatalog(
            company_id=1, good_id=20, title='на сумму 5000', category_id=2,
            updated_at=datetime(2025, 1, 1),
        ),
        GoodTransaction(
            id=1, company_id=1, master_id=1, type_id=1, document_id=1,
            good_id=10, good_title='Помада', amount=-2.0, cost=600.0,
            date=datetime(2025, 1, 10, 12),
        ),
        GoodTransaction(
            id=2, company_id=1, master_id=1, type_id=1, document_id=2,
            good_id=20, good_title='на сумму 5000', amount=-1.0, cost=5000.0,
            date=datetime(2025, 1, 11, 12),
        ),
        # Not in the catalog at all — recognised by its title only.
        GoodTransaction(
            id=3, company_id=1, master_id=1, type_id=1, document_id=3,
            good_id=30, good_title='Подарочный сертификат на комплекс',
            amount=-1.0, cost=1400.0, date=datetime(2025, 1, 12, 12),
        ),
    ])
    await async_session.commit()

    plan_fact = await fetch_plan_fact(
        async_session, date(2025, 1, 1), date(2025, 1, 31), company_id=1, factual_at=datetime(2025, 2, 1)
    )
    overview = await dashboard_service.fetch_summary(
        async_session, date(2025, 1, 1), date(2025, 1, 31), company_id=1, factual_at=datetime(2025, 2, 1)
    )

    master = next(group for group in plan_fact['groups'] if group['staff_id'] == 1)
    # Certificates are no cosmetics: the lipstick only, for the person and for the branch. The goods count still
    # sells every item.
    for group in (master, plan_fact['parent_group']):
        cells = {cell['code']: cell['fact'] for cell in group['metrics']}
        assert (cells['cosmo_qty'], cells['cosmo_sum']) == (2.0, 600.0)
    assert overview['revenue']['goods_count'] == 4.0


def test_pct_change_without_a_base_is_none():
    """A zero base has no percent: never a made-up +100 %, whatever the current value."""
    for current in (0.0, 5.0, -5.0):
        assert dashboard_service._pct_change(current, 0.0) is None
    assert dashboard_service._pct_change(10.0, 5.0) == 100.0
    assert dashboard_service._pct_change(0.0, 5.0) == -100.0
    assert dashboard_service._optional_pct_change(5.0, 0.0) is None
