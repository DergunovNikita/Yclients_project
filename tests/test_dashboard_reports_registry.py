"""Dashboard JSON API: the report catalog, aliases, gates and the request contract of `/dashboard/reports/data`."""

from datetime import date, datetime

import pytest

import dashboard_reports
import dashboard_routes
from auth_scope import AccessContext
from api import app
from models import Appointment, Client, Comment, Company, FinancialTransaction, Group, Staff, Transaction


@pytest.mark.asyncio
async def test_dashboard_reports_registry_contract(client):
    r = await client.get('/dashboard/reports')

    assert r.status_code == 200
    data = r.json()['data']
    ids = {item['id'] for item in data}
    # A full-access caller sees the money reports; the platform-admin-only usage report stays out.
    assert {'financial_overview', 'payment_methods', 'year_over_year', 'staff_leaderboard', 'peak_load'} <= ids
    assert dashboard_reports.REPORT_USAGE_ID not in ids
    by_id = {item['id']: item for item in data}
    for item in data:
        assert set(item) == {'id', 'title', 'description', 'group', 'themes', 'roles', 'filters', 'aliases'}
        assert item['description']
        assert set(item['filters']) == {'date_range', 'staff', 'staff_level', 'granularity', 'compare'}
        assert item['filters']['staff_level'] is (item['id'] == 'staff_leaderboard')
    assert by_id['financial_overview']['filters']['compare'] is True
    assert by_id['financial_overview']['filters']['granularity'] is True
    assert 'revenue_dynamics' in by_id['financial_overview']['aliases']
    assert by_id['year_over_year']['group'] == 'finance'
    assert by_id['year_over_year']['filters']['date_range'] is False
    assert by_id['new_vs_returning_cross']['group'] == 'clients'
    assert by_id['staff_leaderboard']['group'] == 'team'
    # Compare is offered only where a period-over-period reading is meaningful.
    assert by_id['staff_leaderboard']['filters']['compare'] is False
    assert by_id['payment_methods']['group'] == 'finance'
    assert by_id['payment_methods']['filters']['staff'] is False
    # Groups come in the explicit catalog order, not in whatever order the table lists them.
    groups = [item['group'] for item in data]
    assert groups == sorted(groups, key=dashboard_reports.REPORT_GROUP_ORDER.index)
    # Retired stubs and plan duplicates are neither in the catalog nor aliases of anything.
    assert not {'conversion_funnel', 'plan_execution', 'masters_rating', 'staff_salary'} & set(by_id)
    assert not {'conversion_funnel', 'staff_salary'} & set(dashboard_reports.REPORT_ALIASES)


@pytest.mark.asyncio
async def test_dashboard_reports_catalog_hides_money_reports_but_keeps_overview_link_target(client):
    money_blind = AccessContext.from_user(
        user_id=11, role='manager', portal_account_id=1, company_ids=[1], money_metrics=frozenset()
    )
    app.dependency_overrides[dashboard_routes.get_dashboard_access] = lambda: money_blind
    narrowed = await client.get('/dashboard/reports')

    visible = {item['id'] for item in narrowed.json()['data']}
    # The Overview links to this report, so a role without revenue has to be able to open it.
    assert 'new_vs_returning_cross' in visible
    assert 'peak_load' in visible
    for money_report in (
        'financial_overview',
        'payment_methods',
        'year_over_year',
        'goods_dynamics',
        'revenue_at_risk',
    ):
        assert money_report not in visible
    assert visible == {
        report_id
        for report_id in dashboard_reports.REPORT_REGISTRY
        if not dashboard_reports.REPORT_REGISTRY[report_id].requires_financials
        # Their own gates, not the revenue one: platform_admin only, and the `yandex_pay` money code.
        and report_id != 'report_usage'
        and report_id not in dashboard_reports.YANDEX_PAY_REPORTS
    }


def test_resolve_report_id():
    resolve = dashboard_reports.resolve_report_id
    assert resolve('financial_overview') == 'financial_overview'
    assert resolve('revenue_dynamics') == 'financial_overview'
    assert resolve('seasonality') == 'year_over_year'
    assert resolve('cancellation_analysis') == 'bookings_dynamics'
    assert resolve('conversion_funnel') is None
    assert resolve('missing') is None
    assert resolve('') is None and resolve(None) is None
    # Every alias points at a live definition and none shadows a canonical id.
    for alias, target in dashboard_reports.REPORT_ALIASES.items():
        assert target in dashboard_reports.REPORT_REGISTRY
        assert alias not in dashboard_reports.REPORT_REGISTRY


def _money_leaks(node, path=''):
    """Money formats and money-named fields anywhere in a payload."""
    found = []
    if isinstance(node, dict):
        if node.get('format') == 'money':
            found.append(f'{path} format=money')
        for key, value in node.items():
            if any(word in str(key) for word in ('revenue', 'amount', 'price', 'avg_check', 'average_check')):
                found.append(f'{path}/{key}')
            found += _money_leaks(value, f'{path}/{key}')
    elif isinstance(node, list):
        for index, value in enumerate(node):
            found += _money_leaks(value, f'{path}[{index}]')
    elif isinstance(node, str) and '\u20bd' in node:
        found.append(f'{path} text')
    return found


@pytest.mark.asyncio
async def test_a_report_declared_money_free_carries_no_money_anywhere(async_session):
    """`requires_financials=False` is a promise about the whole payload, comparison block included.

    An empty database is enough: the money columns, cards and chart series are part of the report's shape.
    `staff_leaderboard` is exempt by design (the route strips its money columns) and `report_usage` is built
    by the route; both are covered by their own tests.
    """
    checked = []
    for report_id, definition in dashboard_reports.REPORT_REGISTRY.items():
        if definition.requires_financials or report_id in {'staff_leaderboard', dashboard_reports.REPORT_USAGE_ID}:
            continue
        data = await dashboard_reports.fetch_report_data(
            async_session,
            report_id,
            date(2026, 6, 1),
            date(2026, 6, 30),
            granularity='day',
            compare_previous=True,
        )
        assert _money_leaks(data) == [], report_id
        assert ('comparison' in data) == definition.compare, report_id
        checked.append(report_id)
    assert {'peak_load', 'bookings_dynamics', 'retention_3_6_12', 'nps_dashboard'} <= set(checked)


def test_report_requires_financials_reads_the_resolved_definition():
    gate = dashboard_reports.report_requires_financials
    assert gate('revenue_dynamics') is True  # alias of financial_overview
    assert gate('cancellation_analysis') is False  # alias of bookings_dynamics
    assert gate('new_vs_returning_cross') is False
    assert gate('staff_leaderboard') is False
    # No substring heuristics: an unknown id fails closed whatever it is called.
    assert gate('conversion_funnel') is True
    assert gate('anything_unknown') is True


@pytest.mark.asyncio
async def test_report_data_alias_resolves_to_canonical_id(async_session, client):
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    await async_session.commit()

    params = {'start_date': '2025-01-01', 'end_date': '2025-01-31'}
    via_alias = await client.get('/dashboard/reports/data', params={**params, 'report_id': 'revenue_dynamics'})
    canonical = await client.get('/dashboard/reports/data', params={**params, 'report_id': 'financial_overview'})
    stub = await client.get('/dashboard/reports/data', params={**params, 'report_id': 'conversion_funnel'})
    unknown = await client.get('/dashboard/reports/data', params={**params, 'report_id': 'missing'})

    assert via_alias.status_code == 200 and canonical.status_code == 200
    aliased = via_alias.json()['data']
    assert aliased['report_id'] == 'financial_overview'
    assert aliased['requested_report_id'] == 'revenue_dynamics'
    assert aliased['title'] == 'Финансовый обзор'
    assert 'requested_report_id' not in canonical.json()['data']
    assert {k: v for k, v in aliased.items() if k != 'requested_report_id'} == canonical.json()['data']
    # A removed stub id is unknown, not a 200 with a "planned" placeholder.
    assert stub.status_code == 400 and stub.json()['detail'] == 'unknown report_id'
    assert unknown.status_code == 400 and unknown.json()['detail'] == 'unknown report_id'


@pytest.mark.asyncio
async def test_a_period_at_the_edge_of_the_calendar_is_a_client_error_not_a_crash(client):
    futures = await client.get(
        '/dashboard/reports/data',
        params={'report_id': 'goods_dynamics', 'start_date': '2026-01-01', 'end_date': '9999-12-31'},
    )
    past = await client.get(
        '/dashboard/reports/data',
        params={'report_id': 'new_vs_returning_cross', 'start_date': '0001-01-01', 'end_date': '2026-01-01'},
    )

    assert (futures.status_code, past.status_code) == (400, 400)


@pytest.mark.asyncio
async def test_a_comparison_window_at_the_end_of_the_calendar_is_a_client_error_not_a_crash(client):
    response = await client.get(
        '/dashboard/reports/data',
        params={
            'report_id': 'financial_overview',
            'start_date': '2026-05-01',
            'end_date': '2026-05-31',
            'compare_start_date': '2026-01-01',
            'compare_end_date': '9999-12-31',
        },
    )

    assert response.status_code == 400
    assert 'compare_end_date' in response.json()['detail']


@pytest.mark.asyncio
async def test_report_gates_are_evaluated_on_the_canonical_id(async_session, client):
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    await async_session.commit()

    money_blind = AccessContext.from_user(
        user_id=11, role='manager', portal_account_id=1, company_ids=[1], money_metrics=frozenset()
    )
    app.dependency_overrides[dashboard_routes.get_dashboard_access] = lambda: money_blind
    params = {'start_date': '2025-01-01', 'end_date': '2025-01-31'}
    # Counts-only report reached through an alias that the old substring heuristic never flagged.
    allowed = await client.get('/dashboard/reports/data', params={**params, 'report_id': 'cancellation_analysis'})
    # Money report reached through an alias: the alias must not dodge the gate.
    denied = await client.get('/dashboard/reports/data', params={**params, 'report_id': 'revenue_dynamics'})
    unknown = await client.get('/dashboard/reports/data', params={**params, 'report_id': 'conversion_funnel'})

    assert allowed.status_code == 200
    assert allowed.json()['data']['report_id'] == 'bookings_dynamics'
    assert allowed.json()['data']['requested_report_id'] == 'cancellation_analysis'
    assert denied.status_code == 403
    # Unknown ids are rejected as unknown before any money gate answers 403.
    assert unknown.status_code == 400


@pytest.mark.asyncio
async def test_dashboard_report_data_ready_report_and_compare(async_session, client):
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    async_session.add(Staff(id=1, name='Master', position='Барбер', company_id=1))
    async_session.add(Client(id=1, name='Client', phone='+100', company_id=1))
    await async_session.flush()
    async_session.add_all([
        Appointment(
            id=1,
            company_id=1,
            staff_id=1,
            client_id=1,
            date=date(2025, 1, 10),
            datetime=datetime(2025, 1, 10, 12, 0, 0),
            attendance=1,
        ),
        Appointment(
            id=2,
            company_id=1,
            staff_id=1,
            client_id=1,
            date=date(2024, 12, 10),
            datetime=datetime(2024, 12, 10, 12, 0, 0),
            attendance=1,
        ),
    ])
    await async_session.flush()
    async_session.add_all([
        Transaction(id=1, appointment_id=1, service_id=10, service_title='Cut', amount=1, company_id=1),
        Transaction(id=2, appointment_id=2, service_id=10, service_title='Cut', amount=1, company_id=1),
        FinancialTransaction(
            id=1,
            date=datetime(2025, 1, 10, 12, 0, 0),
            amount=1200.0,
            record_id=1,
            sold_item_id=10,
            sold_item_type='service',
            master_id=1,
            company_id=1,
        ),
        FinancialTransaction(
            id=2,
            date=datetime(2024, 12, 10, 12, 0, 0),
            amount=800.0,
            record_id=2,
            sold_item_id=10,
            sold_item_type='service',
            master_id=1,
            company_id=1,
        ),
    ])
    await async_session.commit()

    r = await client.get(
        '/dashboard/reports/data',
        params={
            'report_id': 'financial_overview',
            'start_date': '2025-01-01',
            'end_date': '2025-01-31',
            'granularity': 'month',
            'compare_start_date': '2024-12-01',
            'compare_end_date': '2024-12-31',
        },
    )

    assert r.status_code == 200
    data = r.json()['data']
    assert data['source_status'] == 'ready'
    assert data['report_id'] == 'financial_overview'
    assert data['cards'][0]['value'] == 1200.0
    assert data['comparison']['cards'][0]['value'] == 800.0
    assert data['comparison']['rows'][0]['label'] == 'Выручка'
    assert data['comparison']['rows'][0]['current'] == 1200.0
    assert data['comparison']['rows'][0]['compare'] == 800.0
    assert data['comparison']['rows'][0]['delta'] == 400.0
    assert data['comparison']['rows'][0]['delta_pct'] == 50.0
    assert data['charts']
    assert data['tables']


@pytest.mark.asyncio
async def test_dashboard_report_data_validates_request(client):
    bad_granularity = await client.get(
        '/dashboard/reports/data',
        params={
            'report_id': 'financial_overview',
            'start_date': '2025-01-01',
            'end_date': '2025-01-31',
            'granularity': 'quarter',
        },
    )
    bad_report = await client.get(
        '/dashboard/reports/data',
        params={'report_id': 'missing', 'start_date': '2025-01-01', 'end_date': '2025-01-31'},
    )
    bad_compare = await client.get(
        '/dashboard/reports/data',
        params={
            'report_id': 'financial_overview',
            'start_date': '2025-01-01',
            'end_date': '2025-01-31',
            'compare_start_date': '2024-12-01',
        },
    )
    bad_company = await client.get(
        '/dashboard/reports/data',
        params={
            'report_id': 'financial_overview',
            'start_date': '2025-01-01',
            'end_date': '2025-01-31',
            'company_id': 999,
        },
    )
    bad_staff = await client.get(
        '/dashboard/reports/data',
        params={
            'report_id': 'financial_overview',
            'start_date': '2025-01-01',
            'end_date': '2025-01-31',
            'staff_id': 999,
        },
    )

    assert bad_granularity.status_code == 400
    assert bad_report.status_code == 400
    assert bad_compare.status_code == 400
    assert bad_company.status_code == 400
    assert bad_staff.status_code == 400


@pytest.mark.asyncio
async def test_dashboard_report_data_partial_sources(async_session, client):
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    async_session.add(Staff(id=1, name='Master', company_id=1))
    async_session.add(Comment(
        id=1,
        type='review',
        master_id=1,
        text='bad',
        date=datetime(2025, 1, 10, 12, 0, 0),
        rating=2,
        company_id=1,
    ))
    await async_session.commit()

    partial = await client.get(
        '/dashboard/reports/data',
        params={'report_id': 'nps_dashboard', 'start_date': '2025-01-01', 'end_date': '2025-01-31'},
    )

    assert partial.status_code == 200
    partial_data = partial.json()['data']
    # The reviews report has no source that could be missing: the NPS survey card is gone.
    assert partial_data['source_status'] == 'ready'
    assert partial_data['missing_sources'] == []
    assert partial_data['tables'][0]['rows'][0]['rating'] == 2.0


@pytest.mark.asyncio
async def test_every_report_builds_on_an_empty_branch(async_session):
    """Smoke over the whole catalog; a `raw` copy of the blocks the page renders would only double the payload."""
    async_session.add_all([Group(id=1, title='G1'), Company(id=1, title='Salon', group_id=1)])
    await async_session.commit()

    for definition in dashboard_reports.REPORT_DEFINITIONS:
        if definition.id == dashboard_reports.REPORT_USAGE_ID:
            continue
        data = await dashboard_reports.fetch_report_data(
            async_session, definition.id, date(2025, 1, 1), date(2025, 1, 31), granularity='month'
        )
        assert data['report_id'] == definition.id
        assert 'raw' not in data, definition.id
        assert all(isinstance(data[block], list) for block in ('cards', 'charts', 'tables', 'notes')), definition.id
