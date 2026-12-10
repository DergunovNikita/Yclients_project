"""Dashboard JSON API, branch and staff scoping: selectors, foreign branches and staff, scope on writes."""

from datetime import datetime

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from clock import utcnow
import api
import auth_deps
import branches
import dashboard_service
from conftest import issue_access_token, session_override
from helpers import cached_password_hash
from api import app
from models import (
    Company,
    Group,
    ManualFactMetric,
    PortalAccount,
    PortalBranch,
    PortalUser,
    PlanBranchSetting,
    PlanStaffInput,
    Staff,
)


@pytest.mark.parametrize(
    'path',
    [
        '/dashboard/widget/plan_fact',
        '/dashboard/bundle',
    ],
)
@pytest.mark.asyncio
async def test_dashboard_widgets_reject_foreign_staff_scope(async_session, monkeypatch, path, client):
    monkeypatch.setattr(auth_deps, 'AUTH_REQUIRE_LOGIN', True)
    async_session.add(Group(id=1, title='Group'))
    async_session.add_all([
        Company(id=1, title='Allowed Branch', group_id=1),
        Company(id=2, title='Foreign Branch', group_id=1),
        Staff(id=10, name='Allowed Staff', company_id=1),
        Staff(id=20, name='Foreign Staff', company_id=2),
        PortalAccount(id=1, label='Tenant', created_at=utcnow()),
        PortalBranch(portal_account_id=1, company_id=1),
        PortalUser(
            id=910,
            portal_account_id=1,
            email='owner-dashboard-scope@example.com',
            password_hash=cached_password_hash('Owner12345!'),
            role='owner',
            is_active=True,
            email_verified_at=utcnow(),
            created_at=utcnow(),
        ),
    ])
    await async_session.commit()

    token = await issue_access_token(async_session, 910, 'owner')
    headers = {'Authorization': f'Bearer {token}'}
    params = {
        'start_date': '2025-01-01',
        'end_date': '2025-01-31',
        'company_id': 1,
        'staff_id': 20,
    }
    response = await client.get(path, params=params, headers=headers)

    monkeypatch.setattr(auth_deps, 'AUTH_REQUIRE_LOGIN', False)

    assert response.status_code == 400
    assert response.json()['detail'] == 'unknown staff_id'


@pytest.mark.asyncio
async def test_dashboard_branches_respects_portal_allowlist(async_session, client):
    async_session.add(Group(id=1, title='G'))
    async_session.add(Company(id=1, title='A', group_id=1))
    async_session.add(Company(id=2, title='B', group_id=1))
    async_session.add(PortalAccount(id=1, label='Tenant', created_at=utcnow()))
    async_session.add(PortalBranch(portal_account_id=1, company_id=2))
    await async_session.commit()

    r = await client.get('/dashboard/branches')

    assert r.status_code == 200
    rows = r.json()['data']
    assert len(rows) == 1
    assert rows[0]['id'] == 2


@pytest.mark.asyncio
async def test_dashboard_branch_scope_applies_to_plan_settings_write(async_session, monkeypatch, client):
    monkeypatch.setattr(auth_deps, 'AUTH_REQUIRE_LOGIN', True)
    now = datetime(2025, 1, 1, 0, 0, 0)
    async_session.add(Group(id=1, title='G'))
    async_session.add_all([
        Company(id=1, title='Allowed', group_id=1),
        Company(id=2, title='Forbidden', group_id=1),
        Staff(id=200, name='Forbidden staff', position='Администратор', company_id=2),
        PortalAccount(id=1, label='Tenant', created_at=now),
        PortalBranch(portal_account_id=1, company_id=1),
        PortalUser(
            id=700,
            portal_account_id=1,
            email='owner-scope@example.com',
            password_hash=cached_password_hash('OwnerScope123!'),
            role='owner',
            is_active=True,
            email_verified_at=now,
            created_at=now,
        ),
    ])
    await async_session.commit()

    token = await issue_access_token(async_session, 700, 'owner')
    headers = {'Authorization': f'Bearer {token}'}
    branches = await client.get('/dashboard/branches', headers=headers)
    allowed_save = await client.post(
        '/dashboard/plan/settings',
        headers=headers,
        json={'month': '2025-05', 'branches': [{'company_id': 1, 'cosmo_pct': 10}], 'staff': []},
    )
    forbidden_save = await client.post(
        '/dashboard/plan/settings',
        headers=headers,
        json={'month': '2025-05', 'branches': [{'company_id': 2, 'cosmo_pct': 10}], 'staff': []},
    )
    forbidden_staff_save = await client.post(
        '/dashboard/plan/settings',
        headers=headers,
        json={
            'month': '2025-05',
            'branches': [{'company_id': 1, 'cosmo_pct': 10}],
            'staff': [{
                'company_id': 2,
                'staff_id': 200,
                'staff_category': 'administrator',
                'extra_services_qty': 5,
            }],
        },
    )

    assert branches.status_code == 200
    assert [row['id'] for row in branches.json()['data']] == [1]
    assert allowed_save.status_code == 200
    assert forbidden_save.status_code == 400
    assert forbidden_save.json()['detail'] == 'company is not allowed: 2'
    assert forbidden_staff_save.status_code == 400
    assert forbidden_staff_save.json()['detail'] == 'staff company is not included in branches: 2'

    forbidden_setting = await async_session.scalar(
        select(PlanBranchSetting).where(PlanBranchSetting.company_id == 2)
    )
    assert forbidden_setting is None
    forbidden_staff_input = await async_session.scalar(
        select(PlanStaffInput).where(PlanStaffInput.company_id == 2)
    )
    assert forbidden_staff_input is None


async def failing_branch_lookup(db):
    raise RuntimeError('the portal_branches lookup failed')


@pytest.mark.asyncio
async def test_plan_settings_save_rejects_foreign_company_when_branch_company_ids_raises(async_session, monkeypatch):
    """A full-access caller (no auth headers here) with no explicit scope falls back to
    `branch_company_ids(db)` to learn which companies are configured portal branches. Make
    that lookup fail. The failure must propagate instead of being read as "no restriction",
    or a company with no portal branch at all would silently accept this write.
    """
    async_session.add(Group(id=1, title='G'))
    async_session.add(Company(id=1, title='Foreign', group_id=1))
    await async_session.commit()
    monkeypatch.setattr(branches, 'branch_company_ids', failing_branch_lookup)

    override_db = session_override(async_session)

    app.dependency_overrides[api.get_async_db] = override_db
    # The unhandled-exception handler (api.py) is what turns this into a 500 for a real
    # client; ASGITransport's default re-raises app exceptions instead of returning them,
    # which is for debugging the app itself, not for observing what a caller gets back.
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url='http://test') as client:
        response = await client.post(
            '/dashboard/plan/settings',
            json={'month': '2025-05', 'branches': [{'company_id': 1, 'cosmo_pct': 10}], 'staff': []},
        )

    assert response.status_code == 500
    written = await async_session.scalar(
        select(PlanBranchSetting).where(PlanBranchSetting.company_id == 1)
    )
    assert written is None


@pytest.mark.asyncio
async def test_manual_facts_save_rejects_foreign_company_when_branch_company_ids_raises(async_session, monkeypatch):
    """Same fallback and the same forced failure as the plan/settings sibling test above, but
    through `_write_manual_facts`, the shared write path behind both the reviews and the extra
    OPZ editors.
    """
    async_session.add(Group(id=1, title='G'))
    async_session.add(Company(id=1, title='Foreign', group_id=1))
    async_session.add(Staff(id=2, name='Admin', position='Администратор', company_id=1, fired=0))
    await async_session.commit()
    monkeypatch.setattr(branches, 'branch_company_ids', failing_branch_lookup)

    override_db = session_override(async_session)

    app.dependency_overrides[api.get_async_db] = override_db
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url='http://test') as client:
        response = await client.post(
            '/dashboard/plan/reviews_fact',
            json={
                'day': '2025-05-15',
                'company_id': 1,
                'items': [{'company_id': 1, 'staff_id': 2, 'value': 7}],
            },
        )

    assert response.status_code == 500
    written = await async_session.scalar(
        select(ManualFactMetric).where(ManualFactMetric.company_id == 1)
    )
    assert written is None


@pytest.mark.asyncio
async def test_dashboard_staff_filter_excludes_waitlist_and_fired_staff(async_session, client):
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon 1', group_id=1))
    async_session.add(Company(id=2, title='Salon 2', group_id=1))
    async_session.add(Staff(id=10, name='Active', position='Барбер', company_id=1, fired=0))
    async_session.add(Staff(id=20, name='Fired', position='Барбер', company_id=1, fired=1))
    async_session.add(Staff(id=30, name='Лист ожидания', position='Системный', company_id=1, fired=0))
    async_session.add(Staff(id=40, name='Admin', position='Администратор', company_id=2, fired=0))
    async_session.add(Staff(id=50, name='Администратор Branch A', position='Администратор', company_id=2, fired=0))
    await async_session.commit()

    all_staff = await client.get('/dashboard/staff')
    branch_staff = await client.get('/dashboard/staff', params={'company_id': 1})

    assert all_staff.status_code == 200
    assert [row['name'] for row in all_staff.json()['data']] == ['Active', 'Admin']
    assert branch_staff.status_code == 200
    assert [row['name'] for row in branch_staff.json()['data']] == ['Active']


@pytest.mark.asyncio
async def test_dashboard_staff_selector_hides_portal_owner_and_manager_mirror_rows(async_session, client):
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon 1', group_id=1))
    async_session.add_all([
        Staff(id=10, name='Admin A', position='Администратор', company_id=1, fired=0),
        Staff(id=11, name='Admin A', position='branch_admin', company_id=1, fired=0),
        Staff(id=12, name='Менеджер', position='manager', company_id=1, fired=0),
        Staff(id=13, name='Владелец', position='owner', company_id=1, fired=0),
        Staff(id=14, name='Платформа', position='platform_admin', company_id=1, fired=0),
        Staff(id=15, name='Стойка', position='admin', company_id=1, fired=0),
        Staff(id=16, name='Кресло', position='barber', company_id=1, fired=0),
        Staff(id=17, name='Без должности', position=None, company_id=1, fired=0),
    ])
    await async_session.commit()

    response = await client.get('/dashboard/staff')

    assert response.status_code == 200
    assert sorted(row['id'] for row in response.json()['data']) == [10, 15, 16, 17]
    # The service never lists them either: plan settings and the editors read the same staff.
    assert sorted(row['id'] for row in await dashboard_service.fetch_staff(async_session)) == [10, 15, 16, 17]


@pytest.mark.asyncio
@pytest.mark.parametrize('allowed', [[], None])
async def test_a_portal_principal_without_branches_sees_none(async_session, allowed):
    """A principal with no branches (`force_allowed`) must get an empty scope, not the whole database."""
    async_session.add_all([Company(id=1, title='A'), Company(id=2, title='B')])
    await async_session.commit()

    assert await branches.fetch_branches(async_session, allowed, force_allowed=True) == []
    assert await branches.resolve_allowed_company_ids(async_session, allowed, True) == []
