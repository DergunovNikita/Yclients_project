"""Who may call `/sync/*`: the sync token, and for a signed-in portal user a role that manages YClients credentials.

`scripts/enqueue-sync.py` calls with the API key and the token and no user: that has to keep working.
"""
import pytest
import pytest_asyncio
from sqlalchemy import func, select

from clock import utcnow
import api
import auth_deps
from conftest import issue_access_token
from helpers import cached_password_hash
from models import PORTAL_ROLES, PortalAccount, PortalUser, SyncJob

SYNC_TOKEN = 'test-sync-token'
API_KEY = 'automation-api-key'

# Literals on purpose: a role added to or dropped from the allowed set must be a decision made here.
SYNC_ROLES = ('platform_admin', 'owner')
REFUSED_ROLES = ('branch_admin', 'manager', 'admin', 'barber')
# Ids of the users `auth_db` (owner 1, manager 2, branch admin 3) and `two_tenants` (platform admin 53) seed,
# plus the two `sync_ready` adds.
USER_IDS = {'platform_admin': 53, 'owner': 1, 'branch_admin': 3, 'manager': 2, 'admin': 4, 'barber': 5}
ROUTES = [
    pytest.param('POST', '/sync/trigger', {'json': {'mode': 'incremental', 'global_sync': True}}, id='trigger'),
    pytest.param('GET', '/sync/status', {}, id='status'),
]


def test_every_portal_role_is_decided_for_the_sync_routes():
    assert set(SYNC_ROLES) | set(REFUSED_ROLES) == set(PORTAL_ROLES)
    assert not set(SYNC_ROLES) & set(REFUSED_ROLES)


@pytest_asyncio.fixture
async def sync_ready(two_tenants, monkeypatch):
    """One signed-in user per portal role (`auth_db` has three of them, `two_tenants` the platform admin)."""
    monkeypatch.setattr(api, 'SYNC_API_TOKEN', SYNC_TOKEN)
    # The sync state lives behind a separate synchronous engine.
    monkeypatch.setattr(api, 'get_sync_status', lambda: {'status': 'idle'})
    for user_id, role in ((4, 'admin'), (5, 'barber')):
        two_tenants.add(PortalUser(
            id=user_id,
            portal_account_id=1,
            email=f'sync-{role}@example.com',
            password_hash=cached_password_hash('Password123!'),
            full_name=role,
            role=role,
            is_active=True,
            email_verified_at=utcnow(),
            created_at=utcnow(),
        ))
    await two_tenants.commit()
    return two_tenants


async def _as(db, role, token: str | None = SYNC_TOKEN) -> dict[str, str]:
    headers = {'Authorization': f'Bearer {await issue_access_token(db, USER_IDS[role], role)}'}
    if token is not None:
        headers['X-Sync-Token'] = token
    return headers


async def _queued_jobs(db) -> int:
    return await db.scalar(select(func.count()).select_from(SyncJob))


@pytest.mark.asyncio
@pytest.mark.parametrize(('method', 'path', 'kwargs'), ROUTES)
@pytest.mark.parametrize('role', REFUSED_ROLES)
async def test_a_user_outside_the_credential_roles_cannot_use_the_sync_routes(
    sync_ready, client, role, method, path, kwargs
):
    response = await client.request(method, path, headers=await _as(sync_ready, role), **kwargs)

    assert response.status_code == 403, response.text
    assert response.json()['detail'] == 'Insufficient permissions'
    assert await _queued_jobs(sync_ready) == 0


@pytest.mark.asyncio
async def test_the_owner_queues_a_sync_for_their_own_tenant_and_reads_its_status(sync_ready, client):
    headers = await _as(sync_ready, 'owner')

    triggered = await client.post('/sync/trigger', json={'mode': 'incremental'}, headers=headers)
    status = await client.get('/sync/status', headers=headers)

    assert triggered.status_code == 200, triggered.text
    assert triggered.json()['portal_account_id'] == 1
    assert status.status_code == 200, status.text
    assert await _queued_jobs(sync_ready) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('company_ids', [[3], [1, 3]], ids=['foreign only', 'own and foreign'])
async def test_an_owner_cannot_queue_a_sync_for_a_branch_of_another_tenant(sync_ready, client, company_ids):
    headers = await _as(sync_ready, 'owner')

    response = await client.post(
        '/sync/trigger', json={'mode': 'incremental', 'company_ids': company_ids}, headers=headers
    )

    assert response.status_code == 403, response.text
    assert await _queued_jobs(sync_ready) == 0


@pytest.mark.asyncio
async def test_an_owner_queues_a_sync_for_exactly_the_branch_they_name(sync_ready, client):
    response = await client.post(
        '/sync/trigger', json={'mode': 'incremental', 'company_ids': [1]}, headers=await _as(sync_ready, 'owner')
    )

    assert response.status_code == 200, response.text
    assert (await sync_ready.scalars(select(SyncJob))).one().company_ids == [1]


@pytest.mark.asyncio
async def test_an_owner_without_branches_queues_nothing(sync_ready, client):
    """An empty scope must not reach the job as «no branch filter», which the worker reads as every branch."""
    sync_ready.add(PortalAccount(id=4, label='Just registered', created_at=utcnow()))
    sync_ready.add(PortalUser(
        id=60, portal_account_id=4, email='new-owner@example.com', password_hash=cached_password_hash('Password123!'),
        role='owner', is_active=True, email_verified_at=utcnow(), created_at=utcnow(),
    ))
    await sync_ready.commit()
    headers = {
        'Authorization': f"Bearer {await issue_access_token(sync_ready, 60, 'owner')}", 'X-Sync-Token': SYNC_TOKEN
    }

    response = await client.post('/sync/trigger', json={'mode': 'incremental'}, headers=headers)

    assert response.status_code == 403, response.text
    assert await _queued_jobs(sync_ready) == 0


@pytest.mark.asyncio
async def test_the_platform_admin_queues_a_sync_for_the_tenant_they_name_and_reads_its_status(sync_ready, client):
    headers = {**await _as(sync_ready, 'platform_admin'), 'X-Portal-Account-Id': '2'}

    triggered = await client.post('/sync/trigger', json={'mode': 'incremental'}, headers=headers)
    status = await client.get('/sync/status', headers=headers)

    assert triggered.status_code == 200, triggered.text
    assert triggered.json()['portal_account_id'] == 2
    assert status.status_code == 200, status.text


@pytest.mark.asyncio
@pytest.mark.parametrize(('method', 'path', 'kwargs'), ROUTES)
async def test_the_api_key_with_the_token_and_no_user_still_passes(
    sync_ready, client, monkeypatch, method, path, kwargs
):
    """`scripts/enqueue-sync.py` comes this way: a role check that needs a user would stop it."""
    monkeypatch.setattr(auth_deps, 'API_KEY', API_KEY)
    monkeypatch.setattr(auth_deps, 'AUTH_REQUIRE_LOGIN', True)

    response = await client.request(
        method, path, headers={'X-API-Key': API_KEY, 'X-Sync-Token': SYNC_TOKEN}, **kwargs
    )

    assert response.status_code == 200, response.text


@pytest.mark.asyncio
@pytest.mark.parametrize(('portal_account_id', 'status', 'jobs'), [(2, 200, 1), (999999, 404, 0)])
async def test_the_api_key_queues_a_sync_only_for_a_tenant_that_exists(
    sync_ready, client, monkeypatch, portal_account_id, status, jobs
):
    """The id goes into a foreign key: PostgreSQL would answer an unknown one with a 500 (SQLite does not check)."""
    monkeypatch.setattr(auth_deps, 'API_KEY', API_KEY)
    monkeypatch.setattr(auth_deps, 'AUTH_REQUIRE_LOGIN', True)

    response = await client.post(
        '/sync/trigger', json={'mode': 'incremental', 'portal_account_id': portal_account_id},
        headers={'X-API-Key': API_KEY, 'X-Sync-Token': SYNC_TOKEN},
    )

    assert response.status_code == status, response.text
    assert await _queued_jobs(sync_ready) == jobs


@pytest.mark.asyncio
@pytest.mark.parametrize(('method', 'path', 'kwargs'), ROUTES)
@pytest.mark.parametrize('role', ['owner', 'barber'])
@pytest.mark.parametrize('token', [None, 'wrong'], ids=['no token', 'wrong token'])
async def test_a_missing_or_wrong_token_is_refused_the_same_way_whatever_the_role(
    sync_ready, client, role, token, method, path, kwargs
):
    """The token is checked before the role: a caller without it learns nothing about their role."""
    response = await client.request(method, path, headers=await _as(sync_ready, role, token), **kwargs)

    assert response.status_code == 401, response.text
    assert response.json()['detail'] == 'Invalid sync token'
    assert await _queued_jobs(sync_ready) == 0


@pytest.mark.asyncio
async def test_the_demo_account_stays_read_only_with_a_valid_token(sync_ready, client):
    sync_ready.add(PortalUser(
        id=90,
        portal_account_id=1,
        email='demo@portal.local',
        password_hash=cached_password_hash('DemoSeed123!'),
        full_name='Demo',
        role='owner',
        is_active=True,
        is_demo=True,
        email_verified_at=utcnow(),
        created_at=utcnow(),
    ))
    await sync_ready.commit()
    headers = {
        'Authorization': f'Bearer {await issue_access_token(sync_ready, 90, "owner")}',
        'X-Sync-Token': SYNC_TOKEN,
    }

    response = await client.post('/sync/trigger', json={'mode': 'incremental'}, headers=headers)

    assert response.status_code == 403
    assert response.json()['detail'] == 'Demo account is read-only'
    assert await _queued_jobs(sync_ready) == 0
