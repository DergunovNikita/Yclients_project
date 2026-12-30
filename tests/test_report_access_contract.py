"""The report catalog and the report data route are two copies of one rule: they must never disagree.

A card the role may not open leads to a 403 page; data served to a role whose catalog does not list the
report bypasses the catalog. Whatever the rule is, "in the catalog" and "the data route lets you in" must
be the same question for every role and every report.
"""
from datetime import datetime

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

import api
import dashboard_reports
import dashboard_routes
from api import app
from auth_scope import AccessContext
from models import Company, Group, PortalAccount, PortalBranch, Staff
from conftest import session_override

PERIOD = {'start_date': '2026-06-01', 'end_date': '2026-06-30'}
BARBER_ROW = ((1, 1),)


def _ctx(role, money_metrics=None, **extra):
    return AccessContext.from_user(
        user_id=11, role=role, portal_account_id=1, company_ids=[1], money_metrics=money_metrics, **extra
    )


CONTEXTS = {
    'owner': _ctx('owner'),
    'branch_admin': _ctx('branch_admin'),
    'manager': _ctx('manager'),
    'manager without revenue': _ctx('manager', frozenset()),
    'manager with yandex pay': _ctx('manager', frozenset({'yandex_pay'})),
    'admin': _ctx('admin'),
    'admin with revenue': _ctx('admin', frozenset({'revenue'})),
    'barber': _ctx('barber', staff_id=1, staff_keys=BARBER_ROW),
    'platform admin in a tenant': _ctx('platform_admin'),
    'demo': _ctx('owner', is_demo=True),
    'api key': AccessContext.api_key(),
}


@pytest_asyncio.fixture
async def seeded(async_session):
    async_session.add_all([
        Group(id=1, title='G'),
        PortalAccount(id=1, label='Tenant', created_at=datetime(2026, 1, 1)),
        Company(id=1, title='Alpha', group_id=1),
    ])
    await async_session.flush()
    async_session.add_all([
        PortalBranch(portal_account_id=1, company_id=1),
        Staff(id=1, name='Barber', position='Барбер', company_id=1),
    ])
    await async_session.commit()
    return async_session


async def _in_catalog_and_status(seeded, ctx, report_ids=None):
    override_db = session_override(seeded)

    app.dependency_overrides[api.get_async_db] = override_db
    app.dependency_overrides[dashboard_routes.get_dashboard_access] = lambda: ctx
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
            catalog = {item['id'] for item in (await client.get('/dashboard/reports')).json()['data']}
            statuses = {}
            for report_id in report_ids or dashboard_reports.REPORT_REGISTRY:
                response = await client.get('/dashboard/reports/data', params={'report_id': report_id, **PERIOD})
                statuses[report_id] = response.status_code
    finally:
        app.dependency_overrides.clear()
    return catalog, statuses


def _refused(ctx, status):
    return status == 403 or (status == 404 and ctx.is_demo)


@pytest.mark.asyncio
@pytest.mark.parametrize('who', list(CONTEXTS))
async def test_a_report_is_in_the_catalog_exactly_when_its_data_is_reachable(seeded, who):
    ctx = CONTEXTS[who]

    catalog, statuses = await _in_catalog_and_status(seeded, ctx)

    disagree = {
        report_id: status
        for report_id, status in statuses.items()
        if (report_id in catalog) == _refused(ctx, status)
    }
    assert not disagree, f'catalog and data route disagree for {who}: {disagree}'
    # Reachable means the report ran or rejected the request's own parameters, not that it crashed.
    assert all(status in (200, 400) for report_id, status in statuses.items() if report_id in catalog), statuses


@pytest.mark.asyncio
@pytest.mark.parametrize('who', list(CONTEXTS))
async def test_a_retired_report_id_is_refused_exactly_when_the_report_it_became_is(seeded, who):
    ctx = CONTEXTS[who]
    ids = [*dashboard_reports.REPORT_REGISTRY, *dashboard_reports.REPORT_ALIASES]

    _, statuses = await _in_catalog_and_status(seeded, ctx, ids)

    dodged = {
        alias: (statuses[alias], statuses[canonical])
        for alias, canonical in dashboard_reports.REPORT_ALIASES.items()
        if _refused(ctx, statuses[alias]) != _refused(ctx, statuses[canonical])
    }
    assert not dodged, f'an alias is gated differently from its report for {who}: {dodged}'


@pytest.mark.asyncio
async def test_the_gates_that_matter_most_hold_in_both_places(seeded):
    demo_catalog, demo_statuses = await _in_catalog_and_status(seeded, CONTEXTS['demo'])
    blind_catalog, blind_statuses = await _in_catalog_and_status(seeded, CONTEXTS['manager without revenue'])
    pay_catalog, pay_statuses = await _in_catalog_and_status(seeded, CONTEXTS['manager with yandex pay'])
    admin_catalog, admin_statuses = await _in_catalog_and_status(seeded, CONTEXTS['admin with revenue'])
    platform_catalog, platform_statuses = await _in_catalog_and_status(seeded, CONTEXTS['platform admin in a tenant'])
    owner_catalog, owner_statuses = await _in_catalog_and_status(seeded, CONTEXTS['owner'])

    assert 'yandex_pay_shifts' not in demo_catalog and demo_statuses['yandex_pay_shifts'] == 404
    assert 'financial_overview' not in blind_catalog and blind_statuses['financial_overview'] == 403
    assert 'peak_load' in blind_catalog and blind_statuses['peak_load'] == 200
    # An open revenue code never opens the branch cash totals to the stand and the chair.
    assert 'payment_methods' not in admin_catalog and admin_statuses['payment_methods'] == 403
    assert 'payment_methods' in owner_catalog and owner_statuses['payment_methods'] == 200
    assert 'yandex_pay_shifts' in pay_catalog and pay_statuses['yandex_pay_shifts'] == 200
    assert 'yandex_pay_shifts' not in blind_catalog and blind_statuses['yandex_pay_shifts'] == 403
    # The call report counts every colleague's calls: not for the stand and the chair, whose group capability
    # is on by default, and not in the demo network, which can have no call.
    assert 'client_calls' not in admin_catalog and admin_statuses['client_calls'] == 403
    assert 'client_calls' in blind_catalog and blind_statuses['client_calls'] == 200
    assert 'client_calls' in owner_catalog and owner_statuses['client_calls'] == 200
    assert 'client_calls' not in demo_catalog and demo_statuses['client_calls'] == 404
    # The usage report is the platform admin's alone.
    assert 'report_usage' in platform_catalog and platform_statuses['report_usage'] == 200
    assert 'report_usage' not in owner_catalog and owner_statuses['report_usage'] == 403
