"""Dashboard JSON API: Plan/fact and ratings: formulas, staff rows, fired staff, leaderboards."""

from datetime import date, datetime, time

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event
from sqlalchemy.exc import OperationalError

import api
import dashboard_routes
import dashboard_service
import manual_fact_editor
import reports_team
from auth_scope import AccessContext
from dashboard_service import fetch_plan_fact
from plan_fact_payload import staff_leaderboards_payload
from report_helpers import get_summary
from api import app
from kpi_helpers import extra_service, group_member, kpi_group
from models import (
    Appointment,
    Client,
    Company,
    FinancialTransaction,
    GoodTransaction,
    Group,
    ManualFactMetric,
    PlanMetric,
    PlanStaffInput,
    Staff,
    StaffSchedule,
    SyncSourceState,
    Transaction,
)
from conftest import session_override


@pytest.mark.asyncio
async def test_dashboard_staff_leaderboard_report_returns_top_tables(async_session, client):
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    await async_session.commit()

    r = await client.get(
        '/dashboard/reports/data',
        params={'report_id': 'staff_leaderboard', 'start_date': '2025-01-01', 'end_date': '2025-01-31'},
    )

    assert r.status_code == 200
    data = r.json()['data']
    assert data['source_status'] == 'ready'
    table_ids = {table['id'] for table in data['tables']}
    assert {
        'extra_services',
        'cosmo_barber',
        'opz_admin',
        'reviews_admin',
        'revenue_barber',
        'avg_check_plan_branch',
        'avg_check_plan_staff',
    } <= table_ids
    # Administrators have no revenue metric: no revenue board for them.
    assert 'revenue_admin' not in table_ids
    tables = {table['id']: table for table in data['tables']}
    extra_services = tables['extra_services']
    cosmo_barber = tables['cosmo_barber']
    opz_admin = tables['opz_admin']
    assert set(extra_services['ranking']['rows_by_metric']) == {'qty', 'sum', 'pct', 'avg'}
    assert set(cosmo_barber['ranking']['rows_by_metric']) == {'qty', 'sum', 'pct', 'avg'}
    assert {'sum', 'avg'} <= {column['key'] for column in cosmo_barber['columns']}
    assert set(opz_admin['ranking']['rows_by_metric']) == {'qty', 'pct'}


@pytest.mark.asyncio
async def test_dashboard_staff_leaderboard_report_returns_retryable_503_on_total_failure(async_session, monkeypatch):
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    await async_session.commit()

    async def boom(*args, **kwargs):
        raise OperationalError('SELECT 1', {}, OSError('connection lost'))

    monkeypatch.setattr(reports_team, 'fetch_plan_fact', boom)

    override_db = session_override(async_session)

    app.dependency_overrides[api.get_async_db] = override_db
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    params = {'report_id': 'staff_leaderboard', 'start_date': '2025-01-01', 'end_date': '2025-01-31'}
    async with AsyncClient(transport=transport, base_url='http://test') as client:
        r = await client.get('/dashboard/reports/data', params=params)

        # A defect is not retryable: it is a 500, not a 503 asking the user to try again.
        async def defect(*args, **kwargs):
            raise RuntimeError('boom')

        monkeypatch.setattr(reports_team, 'fetch_plan_fact', defect)
        crashed = await client.get('/dashboard/reports/data', params=params)

    assert crashed.status_code == 500
    assert r.status_code == 503
    detail = r.json()['detail']
    assert detail == {
        'code': 'report_calculation_failed',
        'message': 'Не удалось рассчитать рейтинги за выбранный период.',
        'retryable': True,
    }


@pytest.mark.asyncio
async def test_dashboard_staff_leaderboard_returns_partial_with_null_optional_sums(async_session, monkeypatch, client):
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(portal_account_id=1, id=1, title='Salon', group_id=1))
    async_session.add(Staff(id=1, name='Master', position='Барбер', company_id=1, fired=0))
    async_session.add_all(extra_service(1, 10))
    async_session.add(
        Appointment(id=1, company_id=1, staff_id=1, date=date(2025, 1, 10), attendance=1)
    )
    async_session.add(
        Transaction(
            id=1,
            appointment_id=1,
            service_id=10,
            service_title='воск',
            amount=1,
            company_id=1,
        )
    )
    await async_session.commit()

    async def unavailable(*args, **kwargs):
        return None

    monkeypatch.setattr(dashboard_service, '_extra_service_revenue_by_staff', unavailable)

    response = await client.get(
        '/dashboard/reports/data',
        params={'report_id': 'staff_leaderboard', 'start_date': '2025-01-01', 'end_date': '2025-01-31'},
    )

    assert response.status_code == 200
    data = response.json()['data']
    assert data['source_status'] == 'partial'
    extra = next(table for table in data['tables'] if table['id'] == 'extra_services')
    assert extra['ranking']['rows_by_metric']['sum'] == []
    assert extra['ranking']['rows_by_metric']['avg'] == []
    assert extra['ranking']['rows_by_metric']['qty'], data
    assert extra['ranking']['rows_by_metric']['qty'][0]['sum'] is None
    assert extra['ranking']['rows_by_metric']['qty'][0]['avg'] is None
    assert any(note['kind'] == 'warning' for note in data['notes'])


@pytest.mark.asyncio
async def test_staff_leaderboard_applies_component_money_permissions_without_raw_leaks(
    async_session,
    monkeypatch,
    client,
):
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    await async_session.commit()

    identity = {'staff': 'Master', 'staff_id': 1, 'company_id': 1, 'company_title': 'Salon'}
    extra_row = {**identity, 'qty': 2.0, 'sum': 500.0, 'avg': 250.0, 'pct': 20.0, 'share_pct': 100.0}
    admin_extra_row = {
        'staff': 'Admin',
        'staff_id': 2,
        'company_id': 1,
        'company_title': 'Salon',
        'qty': 3.0,
        'pct': 30.0,
    }
    cosmo_row = {**identity, 'qty': 1.0, 'sum': 300.0, 'avg': 300.0, 'pct': 12.0, 'share_pct': 100.0}
    opz_row = {**identity, 'qty': 1.0, 'pct': 10.0}
    value_row = {**identity, 'value': 2500.0}
    avg_row = {**identity, 'plan': 1000.0, 'fact': 1200.0, 'pct': 120.0}

    async def fake_plan_fact(*args, **kwargs):
        return {
            'staff_leaderboards': {
                'extra_services_barber_rankings': {
                    'qty': [extra_row],
                    'sum': [extra_row],
                    'pct': [extra_row],
                    'avg': [extra_row],
                },
                'extra_services_admin_rankings': {
                    'qty': [admin_extra_row],
                    'pct': [admin_extra_row],
                },
                'cosmo_barber_rankings': {
                    'qty': [cosmo_row], 'sum': [cosmo_row], 'pct': [cosmo_row], 'avg': [cosmo_row],
                },
                'cosmo_admin_rankings': {'qty': [], 'sum': [], 'avg': []},
                'opz_barber_rankings': {'qty': [opz_row], 'pct': [opz_row]},
                'opz_admin_rankings': {'qty': [], 'pct': []},
                'reviews_admin': [{**identity, 'value': 3.0}],
                'revenue_barber': [value_row],
                'avg_check_plan_branch': [avg_row],
                'avg_check_plan_staff': [avg_row],
            }
        }

    async def override_access():
        return AccessContext.from_user(
            user_id=10,
            role='manager',
            portal_account_id=1,
            company_ids=[1],
            money_metrics=frozenset({'cosmo_sum'}),
        )

    monkeypatch.setattr(reports_team, 'fetch_plan_fact', fake_plan_fact)
    app.dependency_overrides[dashboard_routes.get_dashboard_access] = override_access
    response = await client.get(
        '/dashboard/reports/data',
        params={'report_id': 'staff_leaderboard', 'start_date': '2025-01-01', 'end_date': '2025-01-31'},
    )

    assert response.status_code == 200
    data = response.json()['data']
    table_ids = {table['id'] for table in data['tables']}
    assert {
        'cosmo_barber',
        'extra_services',
        'extra_services_admin',
        'opz_barber',
        'reviews_admin',
    } <= table_ids
    assert {'revenue_barber', 'revenue_admin', 'avg_check_plan_branch', 'avg_check_plan_staff'}.isdisjoint(table_ids)
    extra = next(table for table in data['tables'] if table['id'] == 'extra_services')
    for field in ('sum', 'avg'):
        assert field not in {column['key'] for column in extra['columns']}
        assert field not in extra['ranking']['rows_by_metric']
        assert field not in {option['key'] for option in extra['ranking']['options']}
        assert all(field not in row for rows in extra['ranking']['rows_by_metric'].values() for row in rows)
        assert all(field not in row for row in extra['rows'])
    cosmo = next(table for table in data['tables'] if table['id'] == 'cosmo_barber')
    assert {'sum', 'avg'} <= {column['key'] for column in cosmo['columns']}
    extra_admin = next(table for table in data['tables'] if table['id'] == 'extra_services_admin')
    assert extra_admin['rows'][0]['staff'] == 'Admin'
    assert {option['key'] for option in extra_admin['ranking']['options']} == {'qty', 'pct'}
    assert data['cards'] == []
    assert 'raw' not in data


def test_staff_leaderboards_sort_stably_and_require_positive_average_check_plan():
    def group(staff_id, title, *, avg_plan, avg_fact, revenue=200.0, cosmo=50.0):
        metrics = [
            {'code': 'avg_check_total', 'plan': avg_plan, 'fact': avg_fact},
            {'code': 'revenue', 'plan': None, 'fact': revenue},
            {'code': 'cosmo_sum', 'plan': None, 'fact': cosmo},
            {'code': 'cosmo_qty', 'plan': None, 'fact': 1.0},
        ]
        return {
            'staff_id': staff_id,
            'title': title,
            'company_id': 1,
            'company_title': 'Salon',
            'category': 'barber',
            'metrics': metrics,
        }

    staff_groups = [
        group(2, 'Zed', avg_plan=100.0, avg_fact=150.0),
        group(1, 'Alpha', avg_plan=100.0, avg_fact=150.0),
        group(3, 'Zero plan', avg_plan=0.0, avg_fact=500.0),
        group(4, 'No plan', avg_plan=None, avg_fact=500.0),
    ]
    branch_groups = [
        {
            'company_id': 1,
            'title': 'Salon',
            'metrics': [{'code': 'avg_check_total', 'plan': 100.0, 'fact': 80.0}],
        }
    ]

    boards = staff_leaderboards_payload(staff_groups, branch_groups=branch_groups)

    assert [(row['staff'], row['pct']) for row in boards['avg_check_plan_staff']] == [
        ('Alpha', 150.0),
        ('Zed', 150.0),
    ]
    assert boards['avg_check_plan_branch'][0]['pct'] == 80.0
    assert boards['cosmo_barber_rankings']['pct'][0]['pct'] == 25.0


def test_staff_leaderboard_metric_variants_sort_by_the_selected_measure():
    def group(staff_id, title, facts, *, category='barber'):
        return {
            'staff_id': staff_id,
            'title': title,
            'company_id': 1,
            'company_title': 'Salon',
            'category': category,
            'metrics': [{'code': code, 'plan': None, 'fact': value} for code, value in facts.items()],
        }

    groups = [
        group(1, 'Quantity leader', {
            'extra_services_qty': 10.0,
            'wax_qty': 6.0,
            'camouflage_qty': 4.0,
            'extra_services_pct': 10.0,
            'cosmo_qty': 3.0,
            'cosmo_sum': 100.0,
            'revenue': 1000.0,
            'opz_qty': 5.0,
            'opz_pct': 20.0,
        }),
        group(2, 'Percent leader', {
            'extra_services_qty': 5.0,
            'wax_qty': 3.0,
            'camouflage_qty': 2.0,
            'extra_services_pct': 30.0,
            'cosmo_qty': 2.0,
            'cosmo_sum': 200.0,
            'revenue': 400.0,
            'opz_qty': 2.0,
            'opz_pct': 50.0,
        }),
        group(3, 'Admin leader', {
            'extra_services_qty': 100.0,
            'extra_services_pct': 80.0,
        }, category='administrator'),
    ]

    boards = staff_leaderboards_payload(
        groups,
        extra_revenue_by_staff={1: 100.0, 2: 500.0},
    )

    assert boards['extra_services_barber_rankings']['qty'][0]['staff'] == 'Quantity leader'
    assert boards['extra_services_barber_rankings']['sum'][0]['staff'] == 'Percent leader'
    assert boards['extra_services_barber_rankings']['pct'][0]['staff'] == 'Percent leader'
    assert [(row['staff'], row['avg']) for row in boards['extra_services_barber_rankings']['avg']] == [
        ('Percent leader', 100.0),
        ('Quantity leader', 10.0),
    ]
    assert boards['extra_services_admin_rankings']['qty'][0]['staff'] == 'Admin leader'
    assert boards['extra_services_admin_rankings']['pct'][0]['staff'] == 'Admin leader'
    assert 'sum' not in boards['extra_services_admin_rankings']
    assert boards['cosmo_barber_rankings']['qty'][0]['staff'] == 'Quantity leader'
    assert boards['cosmo_barber_rankings']['sum'][0]['staff'] == 'Percent leader'
    assert boards['cosmo_barber_rankings']['pct'][0]['staff'] == 'Percent leader'
    assert [(row['staff'], row['avg']) for row in boards['cosmo_barber_rankings']['avg']] == [
        ('Percent leader', 100.0),
        ('Quantity leader', 33.33),
    ]
    assert boards['opz_barber_rankings']['qty'][0]['staff'] == 'Quantity leader'
    assert boards['opz_barber_rankings']['pct'][0]['staff'] == 'Percent leader'


def test_staff_leaderboards_payload_keeps_its_key_order_and_tie_breaks():
    """The ratings payload is a contract with the SPA and the money redaction, and it breaks without an error.

    The key order, the rows of a tie, the missing `pct` / `sum` keys and the nulls of unavailable extra-service
    revenue are what a refactor of the board builders changes silently.
    """
    def group(staff_id, title, *, company_id=1, company_title='Salon', category='barber', **facts):
        return {
            'staff_id': staff_id,
            'title': title,
            'company_id': company_id,
            'company_title': company_title,
            'category': category,
            'metrics': [{'code': code, 'plan': None, 'fact': value} for code, value in facts.items()],
        }

    def order(rows):
        return [(row['staff'], row['company_title'], row['company_id'], row['staff_id']) for row in rows]

    # Five barbers tie on revenue; the sixth earns less, comes first in the input and is cut by the limit of five rows.
    # Each tie differs by one key only: the name beats the branch title, the title beats the branch id, and branch id
    # and staff id compare as numbers (9 before 10). The input order is the reverse of the expected one.
    tied = [
        group(1, 'Aaron', company_id=1, company_title='Alpha', revenue=100.0, extra_services_qty=2.0),
        group(10, 'Boris', company_id=9, company_title='Alpha', revenue=500.0, extra_services_qty=2.0),
        group(5, 'Boris', company_id=10, company_title='Alpha', revenue=500.0, extra_services_qty=2.0),
        group(6, 'Boris', company_id=9, company_title='Alpha', revenue=500.0, extra_services_qty=2.0),
        group(2, 'Anna', company_id=2, company_title='Zeta', revenue=500.0, extra_services_qty=2.0),
        group(3, 'Anna', company_id=7, company_title='Beta', revenue=500.0, extra_services_qty=2.0),
    ]
    admins = [
        group(20, 'Admin A', category='administrator', extra_services_qty=3.0, extra_services_pct=30.0,
              cosmo_qty=1.0, cosmo_sum=100.0, opz_qty=2.0, opz_pct=20.0, reviews_qty=4.0),
        group(21, 'Admin B', category='administrator', extra_services_qty=1.0, extra_services_pct=10.0,
              cosmo_qty=3.0, cosmo_sum=300.0, opz_qty=1.0, opz_pct=10.0, reviews_qty=2.0),
    ]
    # Never on a board: a branch row (no staff id) and a person of neither category.
    outsiders = [
        group(None, 'Branch row', revenue=9999.0, extra_services_qty=9.0),
        group(30, 'Nobody', category='unknown', revenue=9999.0, extra_services_qty=9.0, reviews_qty=9.0),
    ]
    branch_groups = [{
        'company_id': 1,
        'title': 'Salon',
        'metrics': [{'code': 'avg_check_total', 'plan': 100.0, 'fact': 80.0}],
    }]

    payload = staff_leaderboards_payload(outsiders + tied + admins, branch_groups=branch_groups)

    assert list(payload) == [
        'extra_services_barber_rankings', 'extra_services_admin', 'extra_services_admin_rankings',
        'cosmo_barber_rankings', 'cosmo_admin_rankings', 'opz_barber_rankings', 'opz_admin', 'opz_admin_rankings',
        'reviews_admin', 'revenue_barber', 'avg_check_barber', 'avg_check_plan_branch', 'avg_check_plan_staff',
    ]
    assert order(payload['revenue_barber']) == [
        ('Anna', 'Beta', 7, 3),
        ('Anna', 'Zeta', 2, 2),
        ('Boris', 'Alpha', 9, 6),
        ('Boris', 'Alpha', 9, 10),
        ('Boris', 'Alpha', 10, 5),
    ]
    assert [row['value'] for row in payload['revenue_barber']] == [500.0] * 5
    # Administrators have no revenue: no personal-revenue share, and no extra-service money at all.
    assert list(payload['cosmo_barber_rankings']) == ['qty', 'sum', 'pct', 'avg']
    assert list(payload['cosmo_admin_rankings']) == ['qty', 'sum', 'avg']
    assert list(payload['extra_services_barber_rankings']) == ['qty', 'sum', 'pct', 'avg']
    assert list(payload['extra_services_admin_rankings']) == ['qty', 'pct']
    assert payload['extra_services_admin'] == payload['extra_services_admin_rankings']['qty']
    assert payload['opz_admin'] == payload['opz_admin_rankings']['qty']
    assert [row['staff'] for row in payload['reviews_admin']] == ['Admin A', 'Admin B']
    for row in payload['extra_services_admin_rankings']['qty']:
        assert not {'sum', 'avg', 'share_pct'} & set(row)
    ranked = {
        row['staff']
        for board in payload.values()
        for rows in (board.values() if isinstance(board, dict) else [board])
        for row in rows
    }
    assert ranked.isdisjoint({'Nobody', 'Branch row'})

    # Extra-service revenue that could not be read: the amounts are null, not zero, and the payload says why.
    unavailable = staff_leaderboards_payload(outsiders + tied + admins, extra_revenue_available=False)

    assert unavailable['_partial_reasons'] == ['extra_service_revenue']
    assert list(unavailable)[-1] == '_partial_reasons'
    assert '_partial_reasons' not in payload
    barber_extras = unavailable['extra_services_barber_rankings']
    assert barber_extras['qty']
    assert all(row['sum'] is None and row['avg'] is None and row['share_pct'] == 16.67 for row in barber_extras['qty'])
    assert barber_extras['sum'] == [] and barber_extras['avg'] == []

    # The money columns: amount, amount per piece, and the share of the group total (rounded like the display).
    money = staff_leaderboards_payload(
        [
            group(1, 'Leader', extra_services_qty=6.0, extra_services_pct=33.333, cosmo_qty=3.0, cosmo_sum=300.0,
                  revenue=1000.004),
            group(2, 'Middle', extra_services_qty=2.0, cosmo_qty=1.0, cosmo_sum=100.0, revenue=400.0),
            group(3, 'Last', extra_services_qty=1.0, cosmo_qty=1.0, cosmo_sum=0.0, revenue=0.0),
        ],
        extra_revenue_by_staff={1: 600.5, 2: 100.0},
    )
    extras = {row['staff']: row for row in money['extra_services_barber_rankings']['qty']}
    assert (extras['Leader']['sum'], extras['Leader']['avg'], extras['Leader']['share_pct']) == (600.5, 100.08, 66.67)
    assert extras['Leader']['pct'] == 33.33
    assert [row['value'] for row in money['revenue_barber']] == [1000.0, 400.0]
    assert (extras['Middle']['sum'], extras['Middle']['avg'], extras['Middle']['share_pct']) == (100.0, 50.0, 22.22)
    assert (extras['Last']['sum'], extras['Last']['avg'], extras['Last']['share_pct']) == (0.0, 0.0, 11.11)
    cosmo = {row['staff']: row for row in money['cosmo_barber_rankings']['qty']}
    assert (cosmo['Leader']['avg'], cosmo['Leader']['pct'], cosmo['Leader']['share_pct']) == (100.0, 30.0, 75.0)
    assert (cosmo['Middle']['avg'], cosmo['Middle']['pct'], cosmo['Middle']['share_pct']) == (100.0, 25.0, 25.0)
    # No revenue at all: the share of it is «no data», not 0 %.
    assert (cosmo['Last']['avg'], cosmo['Last']['pct'], cosmo['Last']['share_pct']) == (0.0, None, 0.0)

    # Quantities and visits are whole numbers, half up; an average check is shown as it is.
    half = staff_leaderboards_payload([
        group(1, 'Half', extra_services_qty=2.5, cosmo_qty=2.5, cosmo_sum=10.0, opz_qty=2.5, clients=2.5,
              avg_check_total=150.5),
    ])
    assert half['extra_services_barber_rankings']['qty'][0]['qty'] == 3.0
    assert half['cosmo_barber_rankings']['qty'][0]['qty'] == 3.0
    assert half['opz_barber_rankings']['qty'][0]['qty'] == 3.0
    assert [(row['value'], row['visits']) for row in half['avg_check_barber']] == [(150.5, 3.0)]

    # Percents keep two decimals and money keeps its kopecks: rounding either to a whole number is a visible lie.
    fine = staff_leaderboards_payload([
        group(1, 'Fine', revenue=1000.456, opz_qty=1.0, opz_pct=33.333),
        group(20, 'Fine admin', category='administrator', opz_qty=1.0, opz_pct=33.333),
    ])
    assert fine['revenue_barber'][0]['value'] == 1000.46
    assert fine['opz_barber_rankings']['pct'][0]['pct'] == 33.33
    assert fine['opz_admin_rankings']['pct'][0]['pct'] == 33.33

    # Average-check boards: no visits, no place on the board; the plan board ranks by completion, not by the fact.
    def check_group(staff_id, title, *, plan, fact, clients):
        return {
            'staff_id': staff_id, 'title': title, 'company_id': 1, 'company_title': 'Salon', 'category': 'barber',
            'metrics': [
                {'code': 'avg_check_total', 'plan': plan, 'fact': fact},
                {'code': 'clients', 'plan': None, 'fact': clients},
            ],
        }

    checks = staff_leaderboards_payload([
        check_group(1, 'Steady', plan=100.0, fact=150.0, clients=10.0),
        check_group(2, 'Big tickets', plan=1000.0, fact=600.0, clients=5.0),
        check_group(3, 'No visits', plan=None, fact=999.0, clients=0.0),
    ])
    assert [row['staff'] for row in checks['avg_check_barber']] == ['Big tickets', 'Steady']
    assert [(row['staff'], row['pct']) for row in checks['avg_check_plan_staff']] == [
        ('Steady', 150.0), ('Big tickets', 60.0),
    ]


@pytest.mark.asyncio
async def test_plan_fact_staff_query_count_does_not_grow_with_staff_count(async_session):
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    async_session.add_all([
        Staff(id=1, name='Master 01', position='Барбер', company_id=1, fired=0),
        Staff(id=2, name='Master 02', position='Барбер', company_id=1, fired=0),
    ])
    await async_session.commit()

    statements: list[str] = []

    def count_selects(_connection, _cursor, statement, _parameters, _context, _executemany):
        if statement.lstrip().upper().startswith('SELECT'):
            statements.append(statement)

    engine = async_session.bind.sync_engine
    event.listen(engine, 'before_cursor_execute', count_selects)
    try:
        await fetch_plan_fact(
            async_session,
            date(2025, 1, 1),
            date(2025, 1, 31),
            for_ratings=True,
        )
        small_count = len(statements)

        async_session.add_all([
            Staff(id=staff_id, name=f'Master {staff_id:02}', position='Барбер', company_id=1, fired=0)
            for staff_id in range(3, 23)
        ])
        await async_session.commit()
        statements.clear()

        await fetch_plan_fact(
            async_session,
            date(2025, 1, 1),
            date(2025, 1, 31),
            for_ratings=True,
        )
        large_count = len(statements)
    finally:
        event.remove(engine, 'before_cursor_execute', count_selects)

    assert small_count > 0
    assert large_count <= small_count + 1


@pytest.mark.asyncio
async def test_plan_fact_network_avg_check_uses_completed_appointments_across_branches(async_session):
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Salon 1', group_id=1),
        Company(id=2, title='Salon 2', group_id=1),
        Staff(id=1, name='Master 1', position='Барбер', company_id=1),
        Staff(id=2, name='Master 2', position='Барбер', company_id=2),
        Client(id=1, name='Shared client', company_id=1),
    ])
    await async_session.flush()
    async_session.add_all([
        Appointment(
            id=1, company_id=1, staff_id=1, client_id=1,
            date=date(2025, 1, 10), attendance=1,
        ),
        Appointment(
            id=2, company_id=2, staff_id=2, client_id=1,
            date=date(2025, 1, 11), attendance=1,
        ),
    ])
    await async_session.flush()
    async_session.add_all([
        FinancialTransaction(
            id=1, company_id=1, master_id=1, record_id=1,
            date=datetime(2025, 1, 10, 12), amount=500,
            sold_item_type='service',
        ),
        FinancialTransaction(
            id=2, company_id=2, master_id=2, record_id=2,
            date=datetime(2025, 1, 11, 12), amount=1000,
            sold_item_type='service',
        ),
    ])
    await async_session.commit()

    result = await fetch_plan_fact(
        async_session,
        date(2025, 1, 1),
        date(2025, 1, 31),
    )
    network = next(group for group in result['groups'] if group['scope'] == 'network')
    cells = {cell['code']: cell for cell in network['metrics']}
    assert cells['revenue']['fact'] == 1500.0
    assert cells['avg_check_total']['fact'] == 750.0


@pytest.mark.asyncio
async def test_dashboard_plan_fact_uses_plan_and_fact_formulas(async_session, client):
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1, portal_account_id=1))
    async_session.add(Staff(id=1, name='Master', position='Барбер', company_id=1))
    async_session.add(Client(id=1, name='Client', company_id=1, visits_count=1, last_visit_date=date(2025, 1, 10)))
    async_session.add_all([
        kpi_group(1, 'wax_qty'),
        kpi_group(2, 'camouflage_qty'),
        group_member(1, 10, 1),
        group_member(1, 11, 2),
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
            client_id=1,
            date=date(2025, 2, 10),
            datetime=datetime(2025, 2, 10, 12, 0, 0),
            create_date=datetime(2025, 1, 10, 18, 0, 0),
            seance_length=3600,
            attendance=0,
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

    async_session.add_all([
        Transaction(
            id=1,
            appointment_id=1,
            service_id=10,
            service_title='воск',
            cost=1000.0,
            first_cost=1000.0,
            amount=1,
            company_id=1,
        ),
        Transaction(
            id=2,
            appointment_id=1,
            service_id=11,
            service_title='камуфляж',
            cost=500.0,
            first_cost=500.0,
            amount=2,
            company_id=1,
        ),
        Transaction(
            id=3,
            appointment_id=3,
            service_id=12,
            service_title='стрижка',
            cost=500.0,
            first_cost=500.0,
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
            amount=1000.0,
            record_id=1,
            visit_id=1,
            sold_item_id=11,
            sold_item_type='service',
            master_id=1,
            company_id=1,
        ),
        FinancialTransaction(
            id=3,
            date=datetime(2025, 1, 12, 12, 0, 0),
            amount=500.0,
            record_id=3,
            visit_id=3,
            sold_item_id=12,
            sold_item_type='service',
            master_id=1,
            company_id=1,
        ),
        FinancialTransaction(
            id=4,
            date=datetime(2025, 1, 11, 12, 0, 0),
            amount=1500.0,
            record_id=1,
            visit_id=1,
            sold_item_id=1,
            sold_item_type='goods_transaction',
            master_id=1,
            company_id=1,
        ),
        GoodTransaction(
            id=1,
            document_id=1,
            type_id=1,
            amount=-3.0,
            cost=1500.0,
            master_id=1,
            company_id=1,
            date=datetime(2025, 1, 11, 12, 0, 0),
        ),
    ])

    now = datetime(2025, 1, 1, 0, 0, 0)
    for code, value in {
        'revenue': 7000.0,
        'clients': 2.0,
        'wax_qty': 2.0,
        'camouflage_qty': 2.0,
        'cosmo_qty': 4.0,
        'cosmo_sum': 2000.0,
        'opz_qty': 2.0,
    }.items():
        async_session.add(
            PlanMetric(
                period_start=date(2025, 1, 1),
                period_end=date(2025, 1, 31),
                company_id=1,
                metric_code=code,
                value=value,
                updated_at=now,
            )
        )
        async_session.add(
            PlanMetric(
                period_start=date(2025, 1, 1),
                period_end=date(2025, 1, 31),
                company_id=1,
                staff_id=1,
                staff_category='barber',
                metric_code=code,
                value=value,
                updated_at=now,
            )
        )
    await async_session.commit()

    r = await client.get(
        '/dashboard/widget/plan_fact',
        params={'start_date': '2025-01-01', 'end_date': '2025-01-31'},
    )
    r_staff = await client.get(
        '/dashboard/widget/plan_fact',
        params={'start_date': '2025-01-01', 'end_date': '2025-01-31', 'company_id': 1},
    )
    r_selected_staff = await client.get(
        '/dashboard/widget/plan_fact',
        params={'start_date': '2025-01-01', 'end_date': '2025-01-31', 'staff_id': 1},
    )
    r_selected_staff_summary = await get_summary(
        client,
        params={'start_date': '2025-01-01', 'end_date': '2025-01-31', 'staff_id': 1},
    )
    r_partial = await client.get(
        '/dashboard/widget/plan_fact',
        params={'start_date': '2025-01-15', 'end_date': '2025-01-20'},
    )
    r_summary = await get_summary(
        client,
        params={'start_date': '2025-01-01', 'end_date': '2025-01-31'},
    )

    assert r.status_code == 200
    data = r.json()['data']
    assert data['plan_period'] == {'start': '2025-01-01', 'end': '2025-01-31'}
    assert data['view_scope'] == 'branch'
    assert data['groups'][0]['scope'] == 'network'
    branch_group = next(group for group in data['groups'] if group['scope'] == 'branch')
    assert branch_group['title'] == 'Salon'

    cells = {cell['code']: cell for cell in branch_group['metrics']}
    assert cells['revenue']['fact'] == 4000.0
    assert cells['revenue']['completion_pct'] == pytest.approx(57.14, abs=0.01)
    assert cells['avg_check_total']['fact'] == 2000.0
    assert cells['clients']['fact'] == 2.0
    assert cells['wax_qty']['fact'] == 1.0
    assert cells['camouflage_qty']['fact'] == 2.0
    assert cells['cosmo_qty']['fact'] == 3.0
    assert cells['cosmo_sum']['fact'] == 1500.0
    assert cells['reviews_qty']['plan'] is None
    assert cells['reviews_qty']['fact'] == 0.0
    assert cells['opz_qty']['fact'] == 1.0
    assert cells['opz_pct']['fact'] == 50.0
    assert cells['extra_services_qty']['fact'] == 3.0
    assert cells['extra_services_pct']['fact'] == 150.0
    summary_avg = r_summary.json()['data']['average_check']['total']
    assert cells['avg_check_total']['fact'] == summary_avg

    assert r_staff.status_code == 200
    staff_data = r_staff.json()['data']
    assert staff_data['view_scope'] == 'staff'
    assert staff_data['parent_group']['title'] == 'Salon'
    assert staff_data['groups'][0]['title'] == 'Master'
    assert staff_data['groups'][0]['category'] == 'barber'
    staff_cells = {cell['code']: cell for cell in staff_data['groups'][0]['metrics']}
    assert staff_cells['revenue']['plan'] == 7000.0
    assert staff_cells['revenue']['fact'] == 4000.0

    assert r_selected_staff.status_code == 200
    selected_staff_data = r_selected_staff.json()['data']
    assert selected_staff_data['view_scope'] == 'staff'
    assert selected_staff_data['branch']['title'] == 'Salon'
    assert selected_staff_data['selected_staff']['name'] == 'Master'
    assert [group['title'] for group in selected_staff_data['groups']] == ['Master']
    assert selected_staff_data['selected_staff_plan']['title'] == 'Master'
    selected_plan_rows = {
        row['code']: row
        for row in selected_staff_data['selected_staff_plan']['metrics']
    }
    assert selected_plan_rows['revenue']['plan'] == 7000.0
    assert selected_plan_rows['revenue']['fact'] == 4000.0
    assert selected_plan_rows['revenue']['completion_pct'] == pytest.approx(57.14, abs=0.01)
    assert selected_plan_rows['revenue']['status'] == 'bad'
    assert selected_plan_rows['clients']['plan'] == 2.0
    assert selected_plan_rows['clients']['fact'] == 2.0
    selected_staff_summary = r_selected_staff_summary.json()['data']
    assert selected_plan_rows['clients']['fact'] == selected_staff_summary['revenue']['appointments']
    assert selected_plan_rows['opz_qty']['fact'] == selected_staff_summary['visit_metrics']['opz_qty'] == 1.0
    assert selected_plan_rows['opz_pct']['fact'] == selected_staff_summary['visit_metrics']['opz_pct'] == 50.0

    assert r_partial.status_code == 200
    partial_data = r_partial.json()['data']
    assert partial_data['period'] == {'start': '2025-01-15', 'end': '2025-01-20'}
    assert partial_data['plan_period'] == {'start': '2025-01-01', 'end': '2025-01-31'}
    partial_branch_group = next(group for group in partial_data['groups'] if group['scope'] == 'branch')
    partial_cells = {cell['code']: cell for cell in partial_branch_group['metrics']}
    assert partial_cells['revenue']['plan'] == 7000.0
    assert partial_cells['revenue']['fact'] == 0.0


@pytest.mark.asyncio
async def test_plan_fact_counts_the_groups_of_the_pairs_whatever_the_titles_say(async_session):
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1, portal_account_id=1))
    async_session.add(Staff(id=1, name='Master', position='Барбер', company_id=1))
    async_session.add(
        PlanMetric(
            period_start=date(2025, 1, 1),
            period_end=date(2025, 1, 31),
            company_id=1,
            staff_id=1,
            staff_category='barber',
            metric_code='clients',
            value=1.0,
            updated_at=datetime(2025, 1, 1),
        )
    )
    async_session.add_all([
        kpi_group(1, 'face_care_qty'),
        kpi_group(2, 'head_care_qty'),
        *(group_member(1, service_id, 1 if service_id <= 3 else 2) for service_id in range(1, 6)),
    ])
    await async_session.flush()

    service_titles = [
        'СПА для лица (VOLCANO)',
        'СПА для лица глубокое очищение (Mr. Q)',
        'ДЕТОКС УХОД за бородой и кожей лица',
        'ПРЕМИУМ уход за кожей головы и волосами',
        'Комплексное мытьё головы',
    ]
    for index, title in enumerate(service_titles, start=1):
        async_session.add(
            Appointment(
                id=index,
                company_id=1,
                staff_id=1,
                date=date(2025, 1, 10),
                datetime=datetime(2025, 1, 10, 10 + index, 0, 0),
                attendance=1,
            )
        )
        async_session.add(
            Transaction(
                id=index,
                appointment_id=index,
                service_id=index,
                service_title=title,
                amount=1,
                company_id=1,
            )
        )
    await async_session.commit()

    result = await fetch_plan_fact(
        async_session,
        date(2025, 1, 1),
        date(2025, 1, 31),
        company_id=1,
        staff_id=1,
    )
    cells = {
        cell['code']: cell
        for cell in result['selected_staff_plan']['metrics']
    }
    assert cells['face_care_qty']['fact'] == 3.0
    assert cells['head_care_qty']['fact'] == 2.0


@pytest.mark.asyncio
async def test_plan_fact_returns_staff_leaderboards_and_goods_kpis_by_scope(async_session, client):
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon 1', group_id=1, portal_account_id=1))
    async_session.add(Company(id=2, title='Salon 2', group_id=1, portal_account_id=1))
    async_session.add_all([
        Staff(id=1, name='Alpha', position='Барбер', company_id=1, fired=0),
        Staff(id=2, name='Bravo', position='Барбер', company_id=1, fired=0),
        Staff(id=3, name='Charlie', position='Барбер', company_id=2, fired=0),
        Staff(id=4, name='Delta Admin', position='Администратор', company_id=1, fired=0, user_id=900),
    ])
    async_session.add_all([
        kpi_group(1, 'wax_qty'),
        kpi_group(2, 'camouflage_qty'),
        kpi_group(3, 'face_care_qty'),
        kpi_group(4, 'head_care_qty'),
        group_member(1, 10, 1),
        group_member(1, 11, 2),
        group_member(1, 12, 3),
        group_member(2, 13, 4),
    ])
    async_session.add_all([
        Client(id=1, name='Client 1', company_id=1),
        Client(id=2, name='Client 2', company_id=1),
        Client(id=3, name='Client 3', company_id=1),
        Client(id=4, name='Client 4', company_id=2),
        Client(id=5, name='Client 5', company_id=2),
        Client(id=6, name='Client 6', company_id=1),
    ])
    await async_session.flush()

    appointments = [
        (1, 1, 1, 1, date(2025, 1, 10), None),
        (2, 1, 1, 2, date(2025, 1, 11), None),
        (3, 1, 2, 3, date(2025, 1, 12), None),
        (4, 2, 3, 4, date(2025, 1, 13), None),
        (5, 2, 3, 5, date(2025, 1, 14), None),
        (6, 1, 4, 6, date(2025, 1, 15), 900),
    ]
    async_session.add_all([
        Appointment(
            id=appointment_id,
            company_id=company_id,
            staff_id=staff_id,
            client_id=client_id,
            created_user_id=created_user_id,
            date=appointment_date,
            datetime=datetime(2025, 1, appointment_date.day, 12, 0, 0),
            create_date=datetime(2025, 1, appointment_date.day - 1, 12, 0, 0),
            seance_length=3600,
            attendance=1,
        )
        for appointment_id, company_id, staff_id, client_id, appointment_date, created_user_id in appointments
    ])
    await async_session.flush()

    transaction_rows = [
        (1, 1, 1, 10, 'воск', 1000.0, 1),
        (2, 2, 1, 11, 'камуфляж', 2000.0, 2),
        (3, 3, 1, 12, 'Black Mask', 5000.0, 3),
        (4, 4, 2, 13, 'уход за головой', 1500.0, 4),
        (5, 5, 2, 14, 'Стрижка', 2500.0, 5),
        (6, 6, 1, 15, 'Стрижка', 4000.0, 1),
    ]
    async_session.add_all([
        Transaction(
            id=txn_id,
            appointment_id=appointment_id,
            service_id=service_id,
            service_title=title,
            cost=amount,
            first_cost=amount,
            amount=qty,
            company_id=company_id,
        )
        for txn_id, appointment_id, company_id, service_id, title, amount, qty in transaction_rows
    ])
    async_session.add_all([
        FinancialTransaction(
            id=txn_id,
            date=datetime(2025, 1, 10 + txn_id, 12, 0, 0),
            amount=amount,
            record_id=appointment_id,
            visit_id=appointment_id,
            sold_item_id=service_id,
            sold_item_type='service',
            master_id=appointments[appointment_id - 1][2],
            company_id=company_id,
        )
        for txn_id, appointment_id, company_id, service_id, _title, amount, _qty in transaction_rows
    ])
    async_session.add(
        GoodTransaction(
            id=1,
            document_id=1,
            type_id=1,
            amount=-1.0,
            cost=1000.0,
            master_id=4,
            company_id=1,
            date=datetime(2025, 1, 16, 12, 0, 0),
        )
    )

    now = datetime(2025, 1, 1, 0, 0, 0)
    staff_plans = {
        1: {
            'company_id': 1,
            'revenue': 3000.0,
            'clients': 2.0,
            'wax_qty': 2.0,
            'camouflage_qty': 3.0,
            'face_care_qty': 0.0,
            'head_care_qty': 0.0,
        },
        2: {
            'company_id': 1,
            'revenue': 6000.0,
            'clients': 1.0,
            'wax_qty': 0.0,
            'camouflage_qty': 0.0,
            'face_care_qty': 4.0,
            'head_care_qty': 0.0,
        },
        3: {
            'company_id': 2,
            'revenue': 5000.0,
            'clients': 2.0,
            'wax_qty': 0.0,
            'camouflage_qty': 0.0,
            'face_care_qty': 0.0,
            'head_care_qty': 5.0,
        },
    }
    for staff_id, values in staff_plans.items():
        company_id = values['company_id']
        for code, value in values.items():
            if code == 'company_id':
                continue
            async_session.add(
                PlanMetric(
                    period_start=date(2025, 1, 1),
                    period_end=date(2025, 1, 31),
                    company_id=company_id,
                    staff_id=staff_id,
                    staff_category='barber',
                    metric_code=code,
                    value=value,
                    updated_at=now,
                )
            )
    await async_session.commit()

    network_response = await client.get(
        '/dashboard/widget/plan_fact',
        params={'start_date': '2025-01-01', 'end_date': '2025-01-31'},
    )
    branch_response = await client.get(
        '/dashboard/widget/plan_fact',
        params={'start_date': '2025-01-01', 'end_date': '2025-01-31', 'company_id': 1},
    )
    report_response = await client.get(
        '/dashboard/reports/data',
        params={'report_id': 'staff_leaderboard', 'start_date': '2025-01-01', 'end_date': '2025-01-31'},
    )

    assert network_response.status_code == 200
    network_data = network_response.json()['data']
    # The widget leaves the leaderboards to the ratings report; the board builder is asked for them explicitly.
    assert 'staff_leaderboards' not in network_data
    network_boards = (await fetch_plan_fact(
        async_session, date(2025, 1, 1), date(2025, 1, 31), for_ratings=True
    ))['staff_leaderboards']
    assert [row['staff'] for row in network_boards['revenue_barber']] == [
        'Bravo',
        'Charlie',
        'Alpha',
    ]
    assert 'revenue_admin' not in network_boards
    # An administrator's cosmetics share of personal revenue is gone with the revenue metric.
    assert 'pct' not in network_boards['cosmo_admin_rankings']
    assert network_boards['cosmo_admin_rankings']['sum'][0]['sum'] > 0
    # The rating pass itself reads the extra-service quantities.
    extra_top = network_boards['extra_services_barber_rankings']['qty']
    assert [(row['staff'], row['qty']) for row in extra_top] == [
        ('Charlie', 4.0),
        ('Alpha', 3.0),
        ('Bravo', 3.0),
    ]
    # The report goes through the same pass and also fills the money column.
    assert report_response.status_code == 200
    report_data = report_response.json()['data']
    report_revenue_barber = next(table for table in report_data['tables'] if table['id'] == 'revenue_barber')
    assert [row['staff'] for row in report_revenue_barber['rows']] == ['Bravo', 'Charlie', 'Alpha']
    assert all(table['id'] != 'revenue_admin' for table in report_data['tables'])
    report_cosmo_admin = next(table for table in report_data['tables'] if table['id'] == 'cosmo_admin')
    assert all(column['key'] != 'pct' for column in report_cosmo_admin['columns'])
    report_extra = next(
        table for table in report_data['tables'] if table['id'] == 'extra_services'
    )
    assert [row['staff'] for row in report_extra['rows']] == ['Bravo', 'Charlie', 'Alpha']
    assert [(row['staff'], row['qty'], row['sum']) for row in report_extra['ranking']['rows_by_metric']['qty']] == [
        ('Charlie', 4.0, 1500.0),
        ('Alpha', 3.0, 3000.0),
        ('Bravo', 3.0, 5000.0),
    ]
    network_goods = {row['code']: row for row in network_data['goods_kpi_execution']}
    assert set(network_goods) == {'wax_qty', 'camouflage_qty', 'face_care_qty', 'head_care_qty'}
    assert network_goods['wax_qty']['plan'] == 2.0
    assert network_goods['wax_qty']['fact'] == 1.0
    assert network_goods['wax_qty']['completion_pct'] == 50.0
    assert network_goods['face_care_qty']['plan'] == 4.0
    assert network_goods['face_care_qty']['fact'] == 3.0
    assert network_goods['head_care_qty']['plan'] == 5.0
    assert network_goods['head_care_qty']['fact'] == 4.0

    assert branch_response.status_code == 200
    branch_data = branch_response.json()['data']
    assert 'staff_leaderboards' not in branch_data
    branch_boards = (await fetch_plan_fact(
        async_session, date(2025, 1, 1), date(2025, 1, 31), company_id=1, for_ratings=True
    ))['staff_leaderboards']
    assert [row['staff'] for row in branch_boards['revenue_barber']] == ['Bravo', 'Alpha']
    assert 'revenue_admin' not in branch_boards
    branch_goods = {row['code']: row for row in branch_data['goods_kpi_execution']}
    assert branch_goods['wax_qty']['plan'] == 2.0
    assert branch_goods['wax_qty']['fact'] == 1.0
    assert branch_goods['head_care_qty']['plan'] == 0.0
    assert branch_goods['head_care_qty']['fact'] == 0.0


@pytest.mark.asyncio
async def test_dashboard_plan_fact_lists_staff_plans_for_each_branch(async_session, client):
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon 1', group_id=1))
    async_session.add(Company(id=2, title='Salon 2', group_id=1))
    async_session.add(Staff(id=1, name='Master 1', position='Барбер', company_id=1, fired=0))
    async_session.add(Staff(id=2, name='Admin 2', position='Администратор', company_id=2, fired=0, user_id=500))
    async_session.add(Staff(id=3, name='No Plan', position='Барбер', company_id=2, fired=0))
    now = datetime(2025, 1, 1, 0, 0, 0)
    async_session.add_all([
        PlanMetric(
            period_start=date(2025, 1, 1),
            period_end=date(2025, 1, 31),
            company_id=1,
            staff_id=1,
            staff_category='barber',
            metric_code='revenue',
            value=1000.0,
            updated_at=now,
        ),
        PlanMetric(
            period_start=date(2025, 1, 1),
            period_end=date(2025, 1, 31),
            company_id=2,
            staff_id=2,
            staff_category='administrator',
            metric_code='revenue',
            value=2000.0,
            updated_at=now,
        ),
    ])
    await async_session.commit()

    r = await client.get(
        '/dashboard/widget/plan_fact',
        params={'start_date': '2025-01-01', 'end_date': '2025-01-31'},
    )
    r_company1 = await client.get(
        '/dashboard/widget/plan_fact',
        params={'start_date': '2025-01-01', 'end_date': '2025-01-31', 'company_id': 1},
    )
    r_company2 = await client.get(
        '/dashboard/widget/plan_fact',
        params={'start_date': '2025-01-01', 'end_date': '2025-01-31', 'company_id': 2},
    )

    assert r.status_code == 200
    data = r.json()['data']
    assert data['view_scope'] == 'branch'
    assert 'branch_sections' not in data
    assert [group['title'] for group in data['groups']] == ['Сеть', 'Salon 1', 'Salon 2']

    assert r_company1.status_code == 200
    company1_groups = r_company1.json()['data']['groups']
    assert [group['title'] for group in company1_groups] == ['Master 1']
    assert company1_groups[0]['category'] == 'barber'

    assert r_company2.status_code == 200
    company2_groups = r_company2.json()['data']['groups']
    assert [group['title'] for group in company2_groups] == ['Admin 2']
    assert company2_groups[0]['category'] == 'administrator'


@pytest.mark.asyncio
async def test_plan_fact_does_not_fallback_to_previous_plan_period(async_session, client):
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    async_session.add(
        PlanMetric(
            period_start=date(2025, 5, 1),
            period_end=date(2025, 5, 31),
            company_id=1,
            staff_id=None,
            staff_category=None,
            metric_code='revenue',
            value=500000.0,
            updated_at=datetime(2025, 5, 1, 0, 0, 0),
        )
    )
    await async_session.commit()

    response = await client.get(
        '/dashboard/widget/plan_fact',
        params={'start_date': '2025-06-10', 'end_date': '2025-06-20', 'company_id': 1},
    )

    assert response.status_code == 200
    data = response.json()['data']
    assert data['plan_period'] == {'start': '2025-06-10', 'end': '2025-06-20'}
    cells = {cell['code']: cell for cell in data['parent_group']['metrics']}
    assert cells['revenue']['plan'] is None
    assert cells['revenue']['remaining'] is None
    assert cells['revenue']['completion_pct'] is None


async def _seed_plan_fact_normalization_case(async_session):
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    async_session.add(Staff(id=1, name='Visible Barber', position='Барбер', company_id=1))
    async_session.add(Staff(id=2, name='Admin', position='Администратор', company_id=1, user_id=500))
    async_session.add(Staff(id=3, name='Hidden Barber', position='Барбер', company_id=1))
    async_session.add_all([
        Client(id=1, name='Visible Client', company_id=1),
        Client(id=2, name='Hidden Client', company_id=1),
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
            create_date=datetime(2025, 1, 1, 12, 0, 0),
            seance_length=3600,
            attendance=1,
            created_user_id=500,
        ),
        Appointment(
            id=2,
            company_id=1,
            staff_id=1,
            client_id=1,
            date=date(2025, 2, 10),
            datetime=datetime(2025, 2, 10, 12, 0, 0),
            create_date=datetime(2025, 1, 10, 18, 0, 0),
            seance_length=3600,
            attendance=0,
            created_user_id=500,
        ),
        Appointment(
            id=3,
            company_id=1,
            staff_id=3,
            client_id=2,
            date=date(2025, 1, 11),
            datetime=datetime(2025, 1, 11, 12, 0, 0),
            create_date=datetime(2025, 1, 1, 12, 0, 0),
            seance_length=3600,
            attendance=1,
            created_user_id=500,
        ),
        Appointment(
            id=4,
            company_id=1,
            staff_id=3,
            client_id=2,
            date=date(2025, 2, 11),
            datetime=datetime(2025, 2, 11, 12, 0, 0),
            create_date=datetime(2025, 1, 11, 18, 0, 0),
            seance_length=3600,
            attendance=0,
            created_user_id=500,
        ),
        StaffSchedule(staff_id=2, company_id=1, date=date(2025, 1, 10),
                      slot_from=time(10, 0), slot_to=time(22, 0)),
        StaffSchedule(staff_id=2, company_id=1, date=date(2025, 1, 11),
                      slot_from=time(10, 0), slot_to=time(22, 0)),
        PlanMetric(
            period_start=date(2025, 1, 1),
            period_end=date(2025, 1, 31),
            company_id=1,
            staff_id=1,
            staff_category='barber',
            metric_code='clients',
            value=1.0,
            updated_at=datetime(2025, 1, 1),
        ),
    ])
    await async_session.commit()


@pytest.mark.asyncio
async def test_plan_fact_network_opz_matches_overview_even_with_hidden_staff(async_session, client):
    await _seed_plan_fact_normalization_case(async_session)

    branch_response = await client.get(
        '/dashboard/widget/plan_fact',
        params={'start_date': '2025-01-01', 'end_date': '2025-01-31', 'company_id': 1},
    )
    network_response = await client.get(
        '/dashboard/widget/plan_fact',
        params={'start_date': '2025-01-01', 'end_date': '2025-01-31'},
    )
    overview = await get_summary(
        client,
        params={'start_date': '2025-01-01', 'end_date': '2025-01-31'},
    )

    assert branch_response.status_code == 200
    assert network_response.status_code == 200
    branch_cells = {cell['code']: cell for cell in branch_response.json()['data']['parent_group']['metrics']}
    network_groups = network_response.json()['data']['groups']
    network_cells = {cell['code']: cell for cell in network_groups[0]['metrics']}
    network_branch = next(group for group in network_groups if group['scope'] == 'branch')
    network_branch_cells = {cell['code']: cell for cell in network_branch['metrics']}
    overview_metrics = overview.json()['data']['visit_metrics']

    assert network_branch_cells['clients']['fact'] == branch_cells['clients']['fact'] == 2.0
    assert network_branch_cells['opz_qty']['fact'] == branch_cells['opz_qty']['fact'] == 2.0
    assert network_branch_cells['opz_pct']['fact'] == branch_cells['opz_pct']['fact'] == 100.0
    assert network_cells['clients']['fact'] == 2.0
    assert network_cells['opz_qty']['fact'] == overview_metrics['opz_qty'] == 2.0
    assert network_cells['opz_pct']['fact'] == overview_metrics['opz_pct'] == 100.0


@pytest.mark.asyncio
async def test_staff_scoped_plan_fact_omits_branch_average_check_leaderboard(async_session):
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    async_session.add(Staff(id=1, name='Barber', position='Барбер', company_id=1))
    async_session.add(Appointment(
        id=1,
        company_id=1,
        staff_id=1,
        date=date(2025, 1, 10),
        datetime=datetime(2025, 1, 10, 12, 0, 0),
        attendance=1,
    ))
    now = datetime(2025, 1, 1)
    async_session.add_all([
        PlanMetric(
            period_start=date(2025, 1, 1),
            period_end=date(2025, 1, 31),
            company_id=1,
            staff_id=None,
            metric_code='avg_check_total',
            value=50.0,
            updated_at=now,
        ),
        PlanMetric(
            period_start=date(2025, 1, 1),
            period_end=date(2025, 1, 31),
            company_id=1,
            staff_id=1,
            staff_category='barber',
            metric_code='avg_check_total',
            value=100.0,
            updated_at=now,
        ),
    ])
    await async_session.commit()

    result = await fetch_plan_fact(
        async_session,
        date(2025, 1, 1),
        date(2025, 1, 31),
        company_id=1,
        staff_id=1,
        for_ratings=True,
    )

    boards = result['staff_leaderboards']
    assert boards['avg_check_plan_branch'] == []
    assert [row['staff_id'] for row in boards['avg_check_plan_staff']] == [1]


@pytest.mark.asyncio
async def test_plan_fact_excludes_fired_staff(async_session, client):
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    async_session.add(Staff(id=1, name='Active', position='Барбер', company_id=1, fired=0))
    async_session.add(Staff(id=2, name='Fired', position='Барбер', company_id=1, fired=1))
    async_session.add(Staff(id=3, name='лист ожидания', position='Барбер', company_id=1, fired=0))
    async_session.add(Staff(id=4, name='No Plan', position='Барбер', company_id=1, fired=0))
    async_session.add(Staff(id=5, name='Zero Plan', position='Барбер', company_id=1, fired=0))
    async_session.add(Staff(id=6, name='Not Working', position='Барбер', company_id=1, fired=0))
    now = datetime(2025, 1, 1)
    async_session.add_all([
        PlanMetric(
            period_start=date(2025, 1, 1),
            period_end=date(2025, 1, 31),
            company_id=1,
            staff_id=1,
            staff_category='barber',
            metric_code='revenue',
            value=1000.0,
            updated_at=now,
        ),
        PlanMetric(
            period_start=date(2025, 1, 1),
            period_end=date(2025, 1, 31),
            company_id=1,
            staff_id=5,
            staff_category='barber',
            metric_code='revenue',
            value=0.0,
            updated_at=now,
        ),
        PlanMetric(
            period_start=date(2025, 1, 1),
            period_end=date(2025, 1, 31),
            company_id=1,
            staff_id=6,
            staff_category='barber',
            metric_code='revenue',
            value=5000.0,
            updated_at=now,
        ),
        PlanMetric(
            period_start=date(2025, 1, 1),
            period_end=date(2025, 1, 31),
            company_id=1,
            staff_id=6,
            staff_category='barber',
            metric_code='clients',
            value=0.0,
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
    assert [group['title'] for group in groups] == ['Active']


@pytest.mark.asyncio
async def test_plan_fact_includes_fired_admin_with_period_schedule(async_session):
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(portal_account_id=1, id=1, title='Salon', group_id=1),
        Staff(id=1, name='Barber', position='Барбер', company_id=1, fired=0),
        Staff(id=2, name='Former admin', position='Администратор', company_id=1, fired=1),
        *extra_service(1, 10),
        StaffSchedule(
            staff_id=2,
            company_id=1,
            date=date(2025, 1, 10),
            slot_from=time(10),
            slot_to=time(22),
        ),
        SyncSourceState(
            company_id=1,
            source=dashboard_service.STAFF_SCHEDULE_SOURCE,
            period_start=date(2024, 12, 31),
            period_end=date(2025, 1, 31),
        ),
        ManualFactMetric(
            period_start=date(2025, 1, 1),
            period_end=date(2025, 1, 31),
            company_id=1,
            staff_id=2,
            metric_code='reviews_qty',
            value=3,
            source='dashboard',
            updated_at=datetime(2025, 1, 31),
        ),
    ])
    await async_session.flush()
    async_session.add_all([
        Appointment(
            id=1,
            company_id=1,
            staff_id=1,
            date=date(2025, 1, 10),
            datetime=datetime(2025, 1, 10, 7, 30),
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
        date(2025, 1, 1),
        date(2025, 1, 31),
        company_id=1,
    )
    direct_result = await fetch_plan_fact(
        async_session,
        date(2025, 1, 1),
        date(2025, 1, 31),
        staff_id=2,
    )

    admin = next(group for group in result['groups'] if group['staff_id'] == 2)
    cells = {cell['code']: cell for cell in admin['metrics']}
    assert cells['extra_services_qty']['fact'] == 1.0
    assert cells['extra_services_pct']['fact'] == 100.0
    assert cells['reviews_qty']['fact'] == 3.0
    parent_cells = {cell['code']: cell for cell in result['parent_group']['metrics']}
    assert parent_cells['reviews_qty']['fact'] == 3.0
    assert direct_result['selected_staff']['id'] == 2
    direct_cells = {
        cell['code']: cell
        for cell in direct_result['selected_staff_plan']['metrics']
    }
    assert direct_cells['extra_services_qty']['fact'] == 1.0


@pytest.mark.asyncio
async def test_plan_fact_uses_standalone_input_category_for_former_admin(async_session):
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(
            id=1,
            title='Salon',
            group_id=1,
            reporting_start_date=date(2025, 1, 1),
        ),
        Staff(id=2, name='Former admin', position='Барбер', company_id=1, fired=1),
        PlanStaffInput(
            period_start=date(2025, 1, 1),
            period_end=date(2025, 1, 31),
            company_id=1,
            staff_id=2,
            staff_category='administrator',
            extra_services_qty=8,
            extra_services_pct=25,
            updated_at=datetime(2025, 1, 1),
        ),
        ManualFactMetric(
            period_start=date(2025, 1, 15),
            period_end=date(2025, 1, 15),
            company_id=1,
            staff_id=2,
            metric_code='reviews_qty',
            value=3,
            source='dashboard',
            updated_at=datetime(2025, 1, 1),
        ),
    ])
    await async_session.commit()

    result = await fetch_plan_fact(
        async_session,
        date(2025, 1, 1),
        date(2025, 1, 31),
        company_id=1,
    )
    editor = await manual_fact_editor.fetch_manual_review_facts(
        async_session,
        '2025-01-15',
        company_id=1,
        portal_account_id=None,
    )

    admin = next(group for group in result['groups'] if group['staff_id'] == 2)
    cells = {cell['code']: cell for cell in admin['metrics']}
    assert admin['category'] == 'administrator'
    assert cells['extra_services_qty']['plan'] == 8.0
    assert cells['extra_services_pct']['plan'] == 25.0
    assert cells['extra_services_qty']['fact'] == 0.0
    parent_cells = {cell['code']: cell for cell in result['parent_group']['metrics']}
    assert parent_cells['reviews_qty']['fact'] == 3.0
    assert editor['total_value'] == 3.0
    assert editor['rows'][0]['staff_id'] == 2
    assert editor['rows'][0]['is_active'] is True
    assert any(
        item['code'] == 'staff_schedule_coverage'
        for item in result['diagnostics']
    )


@pytest.mark.asyncio
async def test_plan_fact_lists_staff_with_facts_when_staff_plans_are_missing(async_session, client):
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    async_session.add(Staff(id=1, name='Worked', position='Барбер', company_id=1, fired=0))
    async_session.add(Staff(id=2, name='Admin', position='Администратор', company_id=1, fired=0))
    async_session.add(Staff(id=3, name='Idle', position='Барбер', company_id=1, fired=0))
    async_session.add(Staff(id=4, name='Fired', position='Барбер', company_id=1, fired=1))
    async_session.add(
        Appointment(id=1, company_id=1, staff_id=1, date=date(2025, 1, 10), attendance=1)
    )
    now = datetime(2025, 1, 1)
    async_session.add(
        PlanMetric(
            period_start=date(2025, 1, 1),
            period_end=date(2025, 1, 31),
            company_id=1,
            metric_code='revenue',
            value=1000.0,
            updated_at=now,
        )
    )
    await async_session.commit()

    r = await client.get(
        '/dashboard/widget/plan_fact',
        params={'start_date': '2025-01-01', 'end_date': '2025-01-31', 'company_id': 1},
    )

    assert r.status_code == 200
    groups = r.json()['data']['groups']
    assert [group['title'] for group in groups] == ['Admin', 'Worked']
    barber_cells = {cell['code']: cell for cell in groups[1]['metrics']}
    assert barber_cells['revenue']['plan'] is None
    assert barber_cells['clients']['fact'] == 1.0


@pytest.mark.asyncio
async def test_plan_fact_builds_staff_leaderboards_only_when_asked(async_session):
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Salon', group_id=1),
        Staff(id=1, name='Barber', position='Барбер', company_id=1),
    ])
    await async_session.commit()
    window = (date(2025, 1, 1), date(2025, 1, 31))

    for company_id in (None, 1):
        plain = await fetch_plan_fact(async_session, *window, company_id=company_id)
        asked = await fetch_plan_fact(
            async_session, *window, company_id=company_id, for_ratings=True
        )
        assert 'staff_leaderboards' not in plain
        assert 'goods_kpi_execution' in plain
        assert asked['staff_leaderboards']


def test_staff_leaderboard_average_check_is_empty_without_quantity_or_revenue():
    groups = [{
        'staff_id': 1,
        'title': 'No sales',
        'company_id': 1,
        'company_title': 'Salon',
        'category': 'barber',
        'metrics': [
            {'code': 'extra_services_qty', 'plan': None, 'fact': 0.0},
            {'code': 'cosmo_qty', 'plan': None, 'fact': 0.0},
            {'code': 'cosmo_sum', 'plan': None, 'fact': 100.0},
        ],
    }]

    unavailable = staff_leaderboards_payload(groups, extra_revenue_available=False)
    available = staff_leaderboards_payload(groups, extra_revenue_by_staff={1: 500.0})

    assert unavailable['extra_services_barber_rankings']['avg'] == []
    assert available['extra_services_barber_rankings']['qty'] == []
    assert available['cosmo_barber_rankings']['avg'] == []
