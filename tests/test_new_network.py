"""A network opened by invitation: the platform admin creates it, the owner accepts and walks an empty tenant."""

import pytest
import pytest_asyncio
from sqlalchemy import func, select

import auth_service
from auth_helpers import _bearer
from clock import utcnow
from dashboard_reports import REPORT_REGISTRY
from models import Base, KpiGroup, PortalAccount, PortalAuditEvent, PortalBranch, Staff

WINDOW = 'start_date=2026-12-01&end_date=2026-12-22'
# Answered without a branch: what the invited owner sees before the wizard is finished.
TENANT_PAGES = [
    '/auth/me', '/dashboard/branches', '/dashboard/kpi-groups', '/dashboard/reports', '/dashboard/widget/sync_status',
    '/dashboard/plan/settings?month=2026-12', '/dashboard/metric-visibility', '/dashboard/branch-order',
    '/auth/admin/meta', '/auth/admin/users', '/auth/admin/initial-passwords', '/auth/admin/yclients-credentials',
]
# Read facts of a branch: 403 until there is one.
BRANCH_PAGES = [
    '/dashboard/staff', '/dashboard/services', f'/dashboard/bundle?{WINDOW}', f'/dashboard/widget/plan_fact?{WINDOW}',
    '/dashboard/plan/reviews_fact?day=2026-12-02', '/dashboard/plan/opz_fact?day=2026-12-02',
    '/dashboard/payments/yandex_pay?month=2026-11', '/dashboard/payments/yandex_pay_daily?day=2026-12-02',
    *[
        f'/dashboard/reports/data?report_id={report_id}&{WINDOW}'
        for report_id in REPORT_REGISTRY if report_id != 'report_usage'  # platform admins only
    ],
]
OTHER_TENANTS = ('Branch 1', 'Branch 2', 'Other tenant branch', 'Tenant B', 'admin@example.com', 'Foreign group',
                 'Foreign barber')


@pytest_asyncio.fixture
async def network(two_tenants, monkeypatch):
    """`two_tenants` with data worth leaking, real mail delivery captured, and the login wall up."""
    async with two_tenants.bind.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    two_tenants.add(KpiGroup(
        id=90, portal_account_id=1, code='kpi_90', title='Foreign group', counts_as_extra=True, is_active=True,
        sort_order=1, created_at=utcnow(), updated_at=utcnow(),
    ))
    two_tenants.add(Staff(id=900, external_id=900, company_id=1, name='Foreign barber', fired=0))
    await two_tenants.commit()
    mails = []
    monkeypatch.setattr(auth_service, 'send_auth_email', lambda to, subject, body: mails.append((to, body)))
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    monkeypatch.setattr('dashboard_routes.get_sync_status', lambda: {'running': False, 'last_run': None})
    monkeypatch.setenv('PORTAL_CREDENTIALS_ENCRYPTION_KEY', 'test-encryption-key')
    return two_tenants, mails


async def _open_network(client, db, **extra):
    platform = await _bearer(db, 53, 'platform_admin')
    body = {'email': 'fresh@example.com', 'role': 'owner', 'portal_account_label': '  Fresh net ', **extra}
    return platform, await client.post('/auth/admin/users', headers=platform, json=body)


async def _invite(client, platform, user):
    header = {**platform, 'X-Portal-Account-Id': str(user['portal_account_id'])}
    response = await client.post('/auth/admin/distribute-credentials', headers=header, json={'user_ids': [user['id']]})
    assert response.json()['data']['sent_count'] == 1, response.text


def _token(mail):
    return mail[1].split('token=')[1].split()[0]


async def _statuses(client, paths):
    statuses = {}
    for path in paths:
        response = await client.get(path)
        leaked = [marker for marker in OTHER_TENANTS if marker in response.text]
        assert not leaked, (path, leaked)
        statuses[path] = response.status_code
    return statuses


@pytest.mark.asyncio
async def test_invited_owner_of_a_new_network_reaches_every_screen_and_sees_no_one_else(network, client, monkeypatch):
    db, mails = network
    platform, created = await _open_network(client, db)
    assert created.status_code == 200, created.text
    owner = created.json()['data']
    tenant = owner['portal_account_id']
    assert (await db.get(PortalAccount, tenant)).label == 'Fresh net'
    events = (await db.execute(
        select(PortalAuditEvent.action).where(PortalAuditEvent.portal_account_id == tenant)
    )).scalars().all()
    assert 'portal_account.created' in events

    await _invite(client, platform, owner)
    accepted = await client.post('/auth/reset-password', json={'token': _token(mails[-1]), 'password': 'Fresh12345!'})
    assert accepted.status_code == 200
    login = await client.post('/auth/login', json={'email': 'fresh@example.com', 'password': 'Fresh12345!'})
    assert login.status_code == 200
    assert (await client.get('/onboarding/state')).json()['data']['step'] == 'pending_credentials'

    assert set((await _statuses(client, TENANT_PAGES)).values()) == {200}
    assert set((await _statuses(client, BRANCH_PAGES)).values()) == {403}
    # Naming another tenant or its branch gets an owner nothing.
    spoofed = await client.get('/dashboard/kpi-groups', headers={'X-Portal-Account-Id': '1'})
    assert spoofed.json()['data']['groups'] == []
    assert (await client.get(f'/dashboard/bundle?{WINDOW}&company_id=1')).status_code == 403

    class FakeYClientsAPI:
        def __init__(self, partner_token, login, password):
            pass

        def authenticate(self):
            return True

        def get_groups(self):
            return [{'id': 700, 'title': 'Fresh group', 'companies': [{'id': 701, 'title': 'Fresh point'}]}]

    monkeypatch.setattr('data_sources.YClientsAPI', FakeYClientsAPI)
    csrf = {'X-CSRF-Token': client.cookies['portal_csrf']}
    credentials = await client.post(
        '/onboarding/credentials', headers=csrf, json={'partner_token': 'p', 'login': 'l', 'password': 'w'}
    )
    branches = await client.post(
        '/onboarding/branches', headers=csrf,
        json={'credential_id': credentials.json()['data']['credential_id'], 'company_ids': [701]},
    )
    assert branches.status_code == 200, branches.text
    assert (await client.get('/onboarding/state')).json()['data']['step'] == 'done'
    company_id = branches.json()['data']['company_ids'][0]

    # Nothing is synced yet and the tenant has no KPI group, plan or staff: every screen still answers.
    assert set((await _statuses(client, TENANT_PAGES + BRANCH_PAGES)).values()) == {200}
    group = await client.post('/dashboard/kpi-groups', headers=csrf, json={'title': 'Wax'})
    assert group.status_code == 200, group.text
    plan = await client.post('/dashboard/plan/settings', headers=csrf, json={
        'month': '2026-12',
        'branches': [{'company_id': company_id, 'group_pcts': {}, 'cosmo_pct': 10, 'opz_pct': 20, 'cosmo_price': 500}],
        'staff': [],
    })
    assert plan.status_code == 200, plan.text
    assert set((await _statuses(client, TENANT_PAGES + BRANCH_PAGES)).values()) == {200}

    # The older tenant sees nothing of the new one.
    client.cookies.clear()
    existing = await _bearer(db, 1, 'owner')
    for path in ('/dashboard/branches', '/auth/admin/users', '/dashboard/kpi-groups', '/dashboard/branch-order',
                 '/auth/admin/yclients-credentials', f'/dashboard/bundle?{WINDOW}'):
        response = await client.get(path, headers=existing)
        assert response.status_code == 200, (path, response.text)
        assert not any(marker in response.text for marker in ('fresh@example.com', 'Fresh point', 'Wax')), path


@pytest.mark.asyncio
async def test_network_label_is_refused_where_no_network_is_opened(network, client):
    db, _ = network
    platform = await _bearer(db, 53, 'platform_admin')
    label = {'portal_account_label': 'Stray', 'password': 'Stray12345!'}
    for body in (
        {'email': 'a@example.com', 'role': 'owner', 'portal_account_id': 1},
        {'email': 'b@example.com', 'role': 'manager', 'portal_account_id': 1, 'company_ids': [1]},
    ):
        response = await client.post('/auth/admin/users', headers=platform, json={**body, **label})
        assert response.status_code == 400, response.text
    blank = await client.post(
        '/auth/admin/users', headers=platform,
        json={**label, 'email': 'c@example.com', 'role': 'owner', 'portal_account_label': '   '},
    )
    assert blank.status_code == 422

    # An owner cannot open a network, with or without a name for it.
    owner = await _bearer(db, 1, 'owner')
    for extra in ({}, {'portal_account_label': 'Mine'}):
        response = await client.post(
            '/auth/admin/users', headers=owner,
            json={'email': 'd@example.com', 'role': 'owner', 'password': 'Stray12345!', **extra},
        )
        assert response.status_code == 403, response.text
    assert await db.scalar(select(func.count(PortalAccount.id))) == 2


@pytest.mark.asyncio
async def test_taken_email_leaves_no_network_behind(network, client):
    db, _ = network
    _, response = await _open_network(client, db, email='admin@example.com')
    assert response.status_code == 409
    assert await db.scalar(select(func.count(PortalAccount.id))) == 2
    assert await db.scalar(select(func.count(PortalBranch.company_id))) == 3


@pytest.mark.asyncio
async def test_invite_to_a_mistyped_address_stops_working_once_the_address_is_fixed(network, client):
    db, mails = network
    platform, created = await _open_network(client, db, email='frehs@example.com')
    owner = created.json()['data']
    await _invite(client, platform, owner)
    old = _token(mails[-1])

    address = {'email': 'fresh@example.com'}
    fixed = await client.patch(f"/auth/admin/users/{owner['id']}", headers=platform, json=address)
    assert fixed.status_code == 200, fixed.text
    stale = await client.post('/auth/reset-password', json={'token': old, 'password': 'Stranger123!'})
    assert stale.status_code == 400

    await _invite(client, platform, owner)
    assert mails[-1][0] == 'fresh@example.com'
    accepted = await client.post('/auth/reset-password', json={'token': _token(mails[-1]), 'password': 'Fresh12345!'})
    assert accepted.status_code == 200
