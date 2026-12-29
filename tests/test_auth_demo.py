"""Demo tenant: passwordless login, scope, onboarding bypass, read-only guard."""

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

import api
import auth_sessions
from api import app
from auth_sessions import ACCESS_COOKIE_NAME, REFRESH_COOKIE_NAME
from conftest import issue_access_token, session_override
from config import AUTH_CSRF_COOKIE_NAME
from models import PortalRefreshToken, PortalUser
from auth_helpers import _request, _seed_demo_owner


@pytest.mark.asyncio
async def test_demo_login_returns_is_demo_and_scoped_companies(auth_db, client):
    await _seed_demo_owner(auth_db)

    resp = await client.post('/auth/demo-login')
    assert resp.status_code == 200
    user = resp.json()['data']['user']
    assert 'access_token' not in resp.json()['data']
    assert 'token_type' not in resp.json()['data']
    assert user['is_demo'] is True
    assert sorted(user['company_ids']) == [1, 2]
    assert client.cookies.get(ACCESS_COOKIE_NAME)
    assert client.cookies.get(REFRESH_COOKIE_NAME, path='/auth')
    assert client.cookies.get(AUTH_CSRF_COOKIE_NAME)


@pytest.mark.asyncio
async def test_demo_tenant_hides_reports_its_data_cannot_populate(auth_db):
    """Demo is seeded, not synced, so it has no SyncSourceState coverage at all.

    year_over_year certifies whole years against that coverage and can therefore
    only render every metric as unknown for demo — hide it instead of shipping a
    permanently blank report in the showcase.
    """
    await _seed_demo_owner(auth_db)

    override_db = session_override(auth_db)

    app.dependency_overrides[api.get_async_db] = override_db
    transport = ASGITransport(app=app)
    owner_headers = {'Authorization': f'Bearer {await issue_access_token(auth_db, 1, "owner")}'}
    async with AsyncClient(transport=transport, base_url='http://test') as owner_client:
        owner_catalog = await owner_client.get('/dashboard/reports', headers=owner_headers)
    owner_ids = {item['id'] for item in owner_catalog.json()['data']}
    async with AsyncClient(transport=transport, base_url='http://test') as client:
        assert (await client.post('/auth/demo-login')).status_code == 200

        catalog = await client.get('/dashboard/reports')
        assert catalog.status_code == 200
        demo_ids = {item['id'] for item in catalog.json()['data']}
        assert 'year_over_year' in owner_ids
        # Hiding one report must not thin out the rest of the catalog.
        assert demo_ids == owner_ids - {'year_over_year', 'yandex_pay_shifts', 'client_calls'}

        # A bookmarked URL must not bypass the catalog.
        blocked = await client.get('/dashboard/reports/data', params={
            'report_id': 'year_over_year',
            'start_date': '2026-03-01',
            'end_date': '2026-07-31',
        })
        assert blocked.status_code == 404

    # Without a demo session the report stays in the catalog.
    async with AsyncClient(transport=transport, base_url='http://test') as anon:
        full = await anon.get('/dashboard/reports')
        assert 'year_over_year' in {item['id'] for item in full.json()['data']}


@pytest.mark.asyncio
async def test_demo_login_returns_503_when_not_provisioned(auth_db, client):
    resp = await client.post('/auth/demo-login')
    assert resp.status_code == 503
    assert resp.json()['detail'] == 'Demo mode is not available'


@pytest.mark.asyncio
async def test_onboarding_state_done_for_demo_user(auth_db, client):
    # The demo tenant has branches but no YClients credentials, so a non-demo
    # owner would report 'pending_credentials'; 'done' proves the is_demo bypass.
    demo_id = await _seed_demo_owner(auth_db)
    token = await issue_access_token(auth_db, demo_id, 'owner')

    resp = await client.get('/onboarding/state', headers={'Authorization': f'Bearer {token}'})
    assert resp.status_code == 200
    assert resp.json()['data']['step'] == 'done'


@pytest.mark.asyncio
async def test_forbid_demo_blocks_writes_but_allows_reads(auth_db, client):
    demo_id = await _seed_demo_owner(auth_db)
    headers = {'Authorization': f'Bearer {await issue_access_token(auth_db, demo_id, "owner")}'}

    for path in (
        '/sync/trigger',
        '/dashboard/plan/opz_fact',
        '/dashboard/payments/yandex_pay',
        '/onboarding/credentials',
        '/auth/logout-all',
    ):
        resp = await client.post(path, headers=headers, json={})
        assert resp.status_code == 403, (path, resp.status_code, resp.text)
        assert resp.json()['detail'] == 'Demo account is read-only'

    batch = await client.patch(
        '/dashboard/services',
        headers=headers,
        json={'row_changes': []},
    )
    assert batch.status_code == 403
    assert batch.json()['detail'] == 'Demo account is read-only'

    me = await client.get('/auth/me', headers=headers)
    assert me.status_code == 200
    assert me.json()['data']['is_demo'] is True


@pytest.mark.asyncio
async def test_forbid_demo_does_not_block_non_demo_owner(auth_db, client):
    headers = {'Authorization': f'Bearer {await issue_access_token(auth_db, 1, "owner")}'}

    me = await client.get('/auth/me', headers=headers)
    assert me.status_code == 200
    assert me.json()['data']['is_demo'] is False
    logout_all = await client.post('/auth/logout-all', headers=headers)
    assert logout_all.status_code == 200


@pytest.mark.asyncio
async def test_demo_sessions_are_capped_to_the_newest(auth_db, monkeypatch):
    monkeypatch.setattr(auth_sessions, 'DEMO_MAX_ACTIVE_SESSIONS', 3)
    demo_id = await _seed_demo_owner(auth_db)
    demo = await auth_db.get(PortalUser, demo_id)
    ids = []
    for _ in range(5):
        await auth_sessions.issue_session(auth_db, demo, _request(), access_token_fn=lambda *_: 'a')
        await auth_db.commit()
        ids.append(max((await auth_db.scalars(select(PortalRefreshToken.id))).all()))
    remaining = sorted((await auth_db.scalars(
        select(PortalRefreshToken.id).where(PortalRefreshToken.user_id == demo_id)
    )).all())
    assert remaining == ids[-3:]
