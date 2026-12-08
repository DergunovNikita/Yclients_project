"""Regression tests for the second audit pass over dashboard_service (worker 1)."""

from datetime import date, datetime

import pytest
from sqlalchemy import insert, select

import dashboard_routes
import dashboard_service
import manual_fact_editor
import plan_settings
from api import app
from auth_scope import AccessContext
from kpi_group_admin import save_service_management
from models import (
    AccountCatalog,
    Appointment,
    Company,
    FinancialTransaction,
    Group,
    KpiGroupService,
    ManualFactMetric,
    PortalAccount,
    PortalMetricVisibility,
    PlanBranchSetting,
    ServiceCatalog,
    Staff,
    Transaction,
)


async def _seed_two_barbers(session):
    session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Salon', group_id=1),
        Staff(id=1, name='Own', position='Барбер', company_id=1, fired=0, portal_user_id=7),
        Staff(id=2, name='Colleague', position='Барбер', company_id=1, fired=0),
    ])
    await session.flush()
    for staff_id in (1, 2):
        session.add_all([
            Appointment(id=staff_id, company_id=1, staff_id=staff_id, client_id=staff_id,
                        date=date(2025, 1, 10), attendance=1),
            Transaction(id=staff_id, appointment_id=staff_id, service_id=10, service_title='Cut',
                        amount=1, company_id=1),
            FinancialTransaction(id=staff_id, company_id=1, record_id=staff_id, sold_item_id=10,
                                 sold_item_type='service', master_id=staff_id,
                                 date=datetime(2025, 1, 10, 12, 0), amount=1000.0 * staff_id),
        ])
    await session.commit()


async def _plan_fact(client, ctx):
    async def override_access():
        return ctx

    app.dependency_overrides[dashboard_routes.get_dashboard_access] = override_access
    return await client.get(
        '/dashboard/widget/plan_fact',
        params={'start_date': '2025-01-01', 'end_date': '2025-01-31'},
    )


@pytest.mark.asyncio
async def test_plan_fact_of_a_personal_role_carries_no_branch_totals(async_session, client):
    await _seed_two_barbers(async_session)
    ctx = AccessContext.from_user(
        user_id=7, role='barber', portal_account_id=1, company_ids=[1], staff_id=1, staff_keys=((1, 1),)
    )

    response = await _plan_fact(client, ctx)

    assert response.status_code == 200
    data = response.json()['data']
    assert 'parent_group' not in data
    assert data['diagnostics'] == []
    assert [group['staff_id'] for group in data['groups']] == [1]
    assert data['selected_staff_plan']['staff_id'] == 1
    assert 'Colleague' not in response.text


@pytest.mark.asyncio
async def test_plan_fact_of_a_branch_role_keeps_the_branch_row(async_session, client):
    await _seed_two_barbers(async_session)
    ctx = AccessContext.from_user(user_id=8, role='manager', portal_account_id=1, company_ids=[1])

    async def override_access():
        return ctx

    app.dependency_overrides[dashboard_routes.get_dashboard_access] = override_access
    for params_staff in (None, 1):
        params = {'start_date': '2025-01-01', 'end_date': '2025-01-31', 'company_id': 1}
        if params_staff is not None:
            params['staff_id'] = params_staff
        response = await client.get('/dashboard/widget/plan_fact', params=params)
        assert response.status_code == 200
        assert response.json()['data']['parent_group']['scope'] == 'branch'


@pytest.mark.asyncio
@pytest.mark.parametrize('preset', [None, 'month'])
async def test_client_mix_metrics_match_the_overview(async_session, preset):
    from test_dashboard_service_w3 import NOW, _seed_visits

    await _seed_visits(async_session)
    async_session.add_all([
        Appointment(id=10, company_id=1, staff_id=1, client_id=1, date=date(2024, 12, 20),
                    datetime=datetime(2024, 12, 20, 12, 0), attendance=1),
        Appointment(id=11, company_id=1, staff_id=1, client_id=3, date=date(2024, 12, 21),
                    datetime=datetime(2024, 12, 21, 12, 0), attendance=1),
    ])
    await async_session.commit()
    window = (date(2025, 1, 1), date(2025, 1, 31))

    summary = await dashboard_service.fetch_summary(
        async_session, *window, 1, factual_at=NOW, period_preset=preset
    )
    async_session.info.clear()
    mix = await dashboard_service.fetch_client_mix_metrics(
        async_session, *window, 1, factual_at=NOW, period_preset=preset
    )

    assert mix and all(summary['visit_metrics'][key] == value for key, value in mix.items())
    assert mix['unique_clients'] == 2 and mix['new_clients'] == 1


async def _seed_departed_branch(session):
    session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Stays', group_id=1),
        Company(id=2, title='Left', group_id=1, reporting_end_date=date(2025, 8, 31)),
        Staff(id=11, name='Admin', position='Администратор', company_id=1, fired=0),
        ServiceCatalog(company_id=2, service_id=10, title='Cut', updated_at=datetime(2025, 1, 1)),
        ServiceCatalog(company_id=1, service_id=10, title='Cut', updated_at=datetime(2025, 1, 1)),
    ])
    await session.commit()


@pytest.mark.asyncio
async def test_service_management_refuses_a_branch_that_left_the_tenant(async_session):
    await _seed_departed_branch(async_session)

    with pytest.raises(ValueError, match='company is not allowed'):
        await save_service_management(
            async_session,
            row_changes=[{'company_id': 2, 'service_id': 10, 'kpi_group_id': None}],
            allowed_company_ids=[1, 2],
            actor_user_id=None,
            portal_account_id=None,
        )
    assert (await async_session.execute(select(KpiGroupService))).scalars().all() == []

    saved = await save_service_management(
        async_session,
        row_changes=[{'company_id': 1, 'service_id': 10, 'kpi_group_id': None}],
        allowed_company_ids=[1, 2],
        actor_user_id=None,
        portal_account_id=None,
    )
    assert [row['company_id'] for row in saved['rows']] == [1]


@pytest.mark.asyncio
async def test_plan_settings_refuse_a_month_after_the_branch_left(async_session):
    await _seed_departed_branch(async_session)

    async def save(month, branch_id):
        return await plan_settings.save_plan_settings(
            async_session, month, [{'company_id': branch_id, 'cosmo_pct': 10}], [],
            allowed_company_ids=[1, 2], actor_user_id=None, portal_account_id=None,
        )

    with pytest.raises(ValueError, match='left the tenant before 2025-09'):
        await save('2025-09', 2)
    assert (await async_session.execute(select(PlanBranchSetting))).scalars().all() == []

    await save('2025-08', 2)
    await save('2025-09', 1)
    assert {row.company_id for row in (await async_session.execute(select(PlanBranchSetting))).scalars()} == {1, 2}


@pytest.mark.asyncio
@pytest.mark.parametrize('end, month', [(date(2025, 8, 15), '2025-08'), (date(2025, 9, 1), '2025-09')])
async def test_plan_settings_accept_a_month_the_branch_ended_in_or_on_the_first_day_of(async_session, end, month):
    """A branch whose window ends inside a month, or on its first day, can still be planned for that month.

    Catches the month being judged by its last day or the end day counting as already gone: the tenant would lose the
    plan of a month the branch still belonged to it for.
    """
    await _seed_departed_branch(async_session)
    (await async_session.get(Company, 2)).reporting_end_date = end
    await async_session.commit()

    await plan_settings.save_plan_settings(
        async_session, month, [{'company_id': 2, 'cosmo_pct': 10}], [],
        allowed_company_ids=[1, 2], actor_user_id=None, portal_account_id=None,
    )

    assert {row.company_id for row in (await async_session.execute(select(PlanBranchSetting))).scalars()} == {2}


@pytest.mark.asyncio
async def test_duplicate_plan_rows_are_a_validation_error_not_a_conflict(async_session):
    await _seed_departed_branch(async_session)
    staff_row = {'company_id': 1, 'staff_id': 11, 'staff_category': 'administrator', 'reviews_qty': 3}

    for branches, staff, message in (
        ([{'company_id': 1, 'cosmo_pct': 10}, {'company_id': 1, 'cosmo_pct': 11}], [], 'duplicate branch setting'),
        ([{'company_id': 1, 'cosmo_pct': 10}], [staff_row, dict(staff_row)], 'duplicate staff input'),
    ):
        with pytest.raises(ValueError, match=message):
            await plan_settings.save_plan_settings(
                async_session, '2025-01', branches, staff,
                allowed_company_ids=[1], actor_user_id=None, portal_account_id=None,
            )


@pytest.mark.asyncio
async def test_duplicate_manual_fact_rows_are_refused(async_session):
    await _seed_departed_branch(async_session)

    with pytest.raises(ValueError, match='duplicate row for staff 11'):
        await manual_fact_editor.save_manual_facts(
            async_session, '2025-01-15', 'reviews_qty', None, None,
            [
                {'company_id': 1, 'staff_id': 11, 'value': 3, 'previous_value': None},
                {'company_id': 1, 'staff_id': 11, 'value': 4, 'previous_value': None},
            ],
            allowed_company_ids=[1], actor_user_id=None, portal_account_id=None,
        )
    assert (await async_session.execute(select(ManualFactMetric))).scalars().all() == []


@pytest.mark.asyncio
async def test_first_concurrent_metric_visibility_save_answers_409_and_the_retry_wins(
    async_session,
    monkeypatch,
    client,
):
    async_session.add(PortalAccount(id=1, label='Tenant', created_at=datetime(2025, 1, 1)))
    await async_session.commit()
    ctx = AccessContext.from_user(user_id=5, role='owner', portal_account_id=1, company_ids=[1])
    real_audit = dashboard_routes.log_portal_audit
    rival = {'armed': True}

    async def audit_after_a_rival_insert(db, **kwargs):
        # The competing first save lands between our read (no row) and our commit.
        if rival['armed']:
            rival['armed'] = False
            with db.sync_session.no_autoflush:
                await db.execute(insert(PortalMetricVisibility).values(
                    portal_account_id=1, role='manager', visible_codes=['revenue'], updated_at=datetime(2025, 1, 1)
                ))
        await real_audit(db, **kwargs)

    monkeypatch.setattr(dashboard_routes, 'log_portal_audit', audit_after_a_rival_insert)

    async def override_access():
        return ctx

    app.dependency_overrides[dashboard_routes.get_dashboard_access] = override_access
    body = {'role': 'manager', 'visible_codes': ['avg_check']}
    raced = await client.put('/dashboard/metric-visibility', json=body)
    retried = await client.put('/dashboard/metric-visibility', json=body)

    assert raced.status_code == 409
    assert raced.json()['detail'] == dashboard_routes.METRIC_VISIBILITY_CONFLICT_DETAIL
    assert retried.status_code == 200
    rows = (await async_session.execute(select(PortalMetricVisibility))).scalars().all()
    assert [(row.role, row.visible_codes) for row in rows] == [('manager', ['avg_check'])]


@pytest.mark.asyncio
async def test_account_and_expense_markers_ignore_the_case_of_cyrillic_titles(async_session):
    from test_dashboard_service_w3 import NOW

    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Salon', group_id=1),
        Staff(id=1, name='Master', position='Барбер', company_id=1, fired=0),
        AccountCatalog(company_id=1, account_id=1, title='Основная касса', updated_at=datetime(2025, 1, 1)),
        AccountCatalog(company_id=1, account_id=2, title='БОНУСНЫЙ СЧЕТ', updated_at=datetime(2025, 1, 1)),
        AccountCatalog(company_id=1, account_id=3, title='Подарочный Сертификат', updated_at=datetime(2025, 1, 1)),
    ])
    await async_session.flush()
    rows = (
        # id, account, sold_item_type, expense_title, amount
        (1, 1, 'goods_transaction', None, 100.0),
        (2, 2, 'goods_transaction', None, 1000.0),
        (3, 3, 'goods_transaction', None, 2000.0),
        (4, 1, 'account_expense', 'ПОПОЛНЕНИЕ СЧЕТА', 10.0),
        (5, 1, 'account_expense', 'Личный депозит', 20.0),
        (6, 1, 'account_expense', 'Аренда', 400.0),
    )
    async_session.add_all(
        FinancialTransaction(
            id=row_id, company_id=1, account_id=account, sold_item_type=item_type, expense_title=expense,
            master_id=1, date=datetime(2025, 1, 10, 12, 0), amount=amount,
        )
        for row_id, account, item_type, expense, amount in rows
    )
    await async_session.commit()

    summary = await dashboard_service.fetch_summary(
        async_session, date(2025, 1, 1), date(2025, 1, 31), 1, factual_at=NOW
    )
    block = summary['average_check']

    # Bonus and certificate accounts are not cash whatever their capitalisation; the two top-ups are
    # recognised from their expense titles, the rent is neither goods nor a top-up.
    assert block['goods_revenue'] == 100.0
    assert block['topup_revenue'] == 30.0
