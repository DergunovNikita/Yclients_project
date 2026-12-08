"""How a route picks the tenant it acts on, and what it answers when it cannot.

Four places do it — the admin user routes, the YClients credential routes, the dashboard settings routes
(`X-Portal-Account-Id` of a platform admin; the API-key case is pinned in `test_dashboard_routes_refactor.py`)
and `require_tenant_context` — and they answer with
different statuses and texts on purpose: the SPA prints `detail` verbatim and an operator reads it, and the
credential routes keep "not yours" (404 / 403) apart from "who are you acting for" (400). A refactor that routes all
of them through one helper must leave every answer below as it is.
"""

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import select

from auth_scope import AccessContext, require_tenant_context
from clock import utcnow
from conftest import issue_access_token
from models import PortalAccount, PortalUser, YClientsCredential

PLATFORM_ADMIN = (53, 'platform_admin')  # `two_tenants`: no tenant of its own
OWNER = (1, 'owner')  # tenant 1
OWNER_WITHOUT_TENANT = (60, 'owner')  # registered, not onboarded yet
UNKNOWN_TENANT = '999'

HEADER_REQUIRED = (400, 'X-Portal-Account-Id is required')
ADMIN_UNKNOWN_TENANT = (400, 'Unknown portal_account_id')
CREDENTIAL_ACCOUNT_REQUIRED = (400, 'portal_account_id is required')
CREDENTIAL_UNKNOWN_TENANT = (404, 'Portal account not found')
TENANT_ACCOUNT_REQUIRED = (403, 'Tenant account is required')
VISIBILITY_UNKNOWN_TENANT = (400, 'unknown X-Portal-Account-Id')
CREDENTIAL_NOT_FOUND = (404, 'YClients credentials not found')


@pytest.fixture(autouse=True)
def login_required(monkeypatch):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)


@pytest_asyncio.fixture
async def seeded(two_tenants):
    two_tenants.add(
        PortalUser(
            id=OWNER_WITHOUT_TENANT[0],
            portal_account_id=None,
            email='owner.without.tenant@example.com',
            password_hash='unused',
            full_name='Not Onboarded',
            role='owner',
            is_active=True,
            email_verified_at=utcnow(),
            created_at=utcnow(),
        )
    )
    for credential_id, account_id in ((1, 1), (2, 2)):
        two_tenants.add(
            YClientsCredential(
                id=credential_id,
                portal_account_id=account_id,
                title=f'Tenant {account_id}',
                partner_token_encrypted='token',
                login_encrypted='login',
                password_encrypted='password',
                is_active=True,
                created_at=utcnow(),
                updated_at=utcnow(),
            )
        )
    await two_tenants.commit()
    return two_tenants


async def _answer(client, db, actor, method, path, *, tenant=None, json=None):
    user_id, role = actor
    headers = {'Authorization': f'Bearer {await issue_access_token(db, user_id, role)}'}
    if tenant is not None:
        headers['X-Portal-Account-Id'] = tenant
    response = await client.request(method, path, headers=headers, json=json)
    detail = response.json().get('detail') if response.status_code >= 400 else None
    return response.status_code, detail


async def _answers(client, db, actor, routes, *, tenant=None):
    """`{route: (status, detail)}` for one actor, so a failure prints the whole table."""
    return {
        (method, path): await _answer(client, db, actor, method, path, tenant=tenant, json=body)
        for method, path, body in routes
    }


ADMIN_ROUTES = [
    ('GET', '/auth/admin/users', None),
    ('GET', '/auth/admin/initial-passwords', None),
    ('POST', '/auth/admin/provision-accounts', None),
    ('POST', '/auth/admin/distribute-credentials', {'user_ids': [1]}),
    ('POST', '/auth/admin/staff/9101/create-account', {}),
]


@pytest.mark.asyncio
async def test_admin_routes_make_a_platform_admin_name_an_existing_tenant(seeded, client):
    """Without a tenant of its own it has to name one; the same two answers on every admin route."""
    unnamed = await _answers(client, seeded, PLATFORM_ADMIN, ADMIN_ROUTES)
    unknown = await _answers(client, seeded, PLATFORM_ADMIN, ADMIN_ROUTES, tenant=UNKNOWN_TENANT)

    assert unnamed == {route: HEADER_REQUIRED for route in [(m, p) for m, p, _ in ADMIN_ROUTES]}
    assert unknown == {route: ADMIN_UNKNOWN_TENANT for route in [(m, p) for m, p, _ in ADMIN_ROUTES]}


@pytest.mark.asyncio
async def test_admin_routes_take_the_tenant_of_a_tenant_user_and_ignore_the_header(seeded, client):
    named = await _answers(client, seeded, OWNER, ADMIN_ROUTES[:2], tenant=UNKNOWN_TENANT)
    without_tenant = await client.get(
        '/auth/admin/users',
        headers={'Authorization': f'Bearer {await issue_access_token(seeded, *OWNER_WITHOUT_TENANT)}'},
    )

    assert named == {('GET', '/auth/admin/users'): (200, None), ('GET', '/auth/admin/initial-passwords'): (200, None)}
    # An owner who has not onboarded has no tenant: nothing to list, and not the rows of every other such owner.
    assert without_tenant.status_code == 200
    assert without_tenant.json()['data'] == []


CREATE_USER_BODY = {'email': 'created@example.com', 'password': 'Created12345!', 'company_ids': [3]}


async def _create_user(client, db, **body):
    return await _answer(
        client, db, PLATFORM_ADMIN, 'POST', '/auth/admin/users', json={**CREATE_USER_BODY, **body}
    )


@pytest.mark.asyncio
async def test_creating_a_user_as_a_platform_admin_refuses_a_missing_or_unknown_tenant(seeded, client):
    answers = {
        'tenant user, no tenant': await _create_user(client, seeded, role='manager'),
        'tenant user, unknown tenant': await _create_user(client, seeded, role='manager', portal_account_id=999),
        'owner, unknown tenant': await _create_user(
            client, seeded, role='owner', portal_account_id=999, company_ids=[]
        ),
    }

    assert answers == {
        'tenant user, no tenant': (400, 'portal_account_id is required for tenant users'),
        'tenant user, unknown tenant': ADMIN_UNKNOWN_TENANT,
        'owner, unknown tenant': ADMIN_UNKNOWN_TENANT,
    }
    assert (await seeded.execute(select(PortalUser).where(PortalUser.email == 'created@example.com'))).first() is None


@pytest.mark.asyncio
async def test_creating_a_user_as_a_platform_admin_lands_in_the_tenant_it_names(seeded, client):
    """A tenant user goes to the named tenant, an owner to it or to a fresh one."""
    accounts_before = len((await seeded.execute(select(PortalAccount.id))).scalars().all())
    cases = {
        'manager': {'role': 'manager', 'portal_account_id': 2},
        'owner of a named tenant': {'role': 'owner', 'portal_account_id': 2, 'company_ids': []},
        'owner of a new tenant': {'role': 'owner', 'company_ids': []},
    }
    landed = {}
    for index, (name, body) in enumerate(cases.items()):
        status, _ = await _create_user(client, seeded, email=f'lands{index}@example.com', **body)
        user = (
            await seeded.execute(select(PortalUser).where(PortalUser.email == f'lands{index}@example.com'))
        ).scalar_one()
        landed[name] = (status, user.portal_account_id)

    new_tenant = max((await seeded.execute(select(PortalAccount.id))).scalars().all())
    assert landed == {
        'manager': (200, 2),
        'owner of a named tenant': (200, 2),
        'owner of a new tenant': (200, new_tenant),
    }
    assert new_tenant > 2
    assert len((await seeded.execute(select(PortalAccount.id))).scalars().all()) == accounts_before + 1


CREDENTIAL_PAYLOAD = {'title': 'T', 'partner_token': 'p', 'login': 'l', 'password': 's'}
CREDENTIAL_TENANT_ROUTES = [
    ('GET', '/auth/admin/yclients-credentials', None),
    ('POST', '/auth/admin/yclients-credentials', CREDENTIAL_PAYLOAD),
    ('POST', '/auth/admin/yclients-credentials/test', CREDENTIAL_PAYLOAD),
]
CREDENTIAL_TENANT_KEYS = [(method, path) for method, path, _ in CREDENTIAL_TENANT_ROUTES]


@pytest.mark.asyncio
async def test_credential_routes_ask_a_platform_admin_for_a_tenant_in_their_own_words(seeded, client):
    unnamed = await _answers(client, seeded, PLATFORM_ADMIN, CREDENTIAL_TENANT_ROUTES)
    unknown = await _answers(client, seeded, PLATFORM_ADMIN, CREDENTIAL_TENANT_ROUTES, tenant=UNKNOWN_TENANT)

    assert unnamed == {key: CREDENTIAL_ACCOUNT_REQUIRED for key in CREDENTIAL_TENANT_KEYS}
    assert unknown == {key: CREDENTIAL_UNKNOWN_TENANT for key in CREDENTIAL_TENANT_KEYS}


@pytest.mark.asyncio
async def test_credential_routes_refuse_a_tenant_user_without_a_tenant_or_with_another_one(seeded, client):
    """A 403, not a 400: this is not a missing parameter but an actor who may not act there."""
    without_tenant = await _answers(client, seeded, OWNER_WITHOUT_TENANT, CREDENTIAL_TENANT_ROUTES)
    other_tenant = await _answers(client, seeded, OWNER, CREDENTIAL_TENANT_ROUTES, tenant='2')
    own_tenant = await _answer(client, seeded, OWNER, 'GET', '/auth/admin/yclients-credentials', tenant='1')

    assert without_tenant == {key: TENANT_ACCOUNT_REQUIRED for key in CREDENTIAL_TENANT_KEYS}
    assert other_tenant == {
        key: (403, 'Cannot manage credentials for another tenant') for key in CREDENTIAL_TENANT_KEYS
    }
    assert own_tenant == (200, None)


CREDENTIAL_ROUTES = [
    ('PATCH', '/auth/admin/yclients-credentials/{id}', {'title': 'Renamed'}),
    ('DELETE', '/auth/admin/yclients-credentials/{id}', None),
    ('POST', '/auth/admin/yclients-credentials/{id}/test', None),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(('method', 'path', 'body'), CREDENTIAL_ROUTES)
async def test_a_credential_of_another_tenant_looks_like_one_that_does_not_exist(seeded, client, method, path, body):
    """404 for "not yours" — never a 403 — so the id cannot be probed; the 400 for a missing header needs a real id."""
    async def call(actor, credential_id, tenant=None):
        return await _answer(client, seeded, actor, method, path.format(id=credential_id), tenant=tenant, json=body)

    answers = {
        'owner, other tenant': await call(OWNER, 2),
        'owner, missing': await call(OWNER, 99),
        'owner without tenant': await call(OWNER_WITHOUT_TENANT, 1),
        'platform, other tenant': await call(PLATFORM_ADMIN, 2, tenant='1'),
        'platform, no tenant': await call(PLATFORM_ADMIN, 2),
        # The lookup comes first, so a missing id is a 404 even when no tenant was named.
        'platform, no tenant, missing': await call(PLATFORM_ADMIN, 99),
    }

    assert answers == {
        'owner, other tenant': CREDENTIAL_NOT_FOUND,
        'owner, missing': CREDENTIAL_NOT_FOUND,
        'owner without tenant': CREDENTIAL_NOT_FOUND,
        'platform, other tenant': CREDENTIAL_NOT_FOUND,
        'platform, no tenant': HEADER_REQUIRED,
        'platform, no tenant, missing': CREDENTIAL_NOT_FOUND,
    }


VISIBILITY_ROUTES = [
    ('GET', '/dashboard/metric-visibility', None),
    ('GET', '/dashboard/branch-order', None),
    ('GET', '/dashboard/kpi-groups', None),
]
VISIBILITY_KEYS = [(method, path) for method, path, _ in VISIBILITY_ROUTES]


@pytest.mark.asyncio
async def test_dashboard_settings_routes_need_the_tenant_a_platform_admin_names(seeded, client):
    unnamed = await _answers(client, seeded, PLATFORM_ADMIN, VISIBILITY_ROUTES)
    unknown = await _answers(client, seeded, PLATFORM_ADMIN, VISIBILITY_ROUTES, tenant=UNKNOWN_TENANT)
    named = await _answers(client, seeded, PLATFORM_ADMIN, VISIBILITY_ROUTES, tenant='2')

    assert unnamed == {key: HEADER_REQUIRED for key in VISIBILITY_KEYS}
    # Lowercase `unknown`, unlike the admin routes: a different message from a different layer, kept as it is.
    assert unknown == {key: VISIBILITY_UNKNOWN_TENANT for key in VISIBILITY_KEYS}
    assert named == {key: (200, None) for key in VISIBILITY_KEYS}


@pytest.mark.asyncio
async def test_dashboard_settings_routes_use_the_tenant_of_a_tenant_user(seeded, client):
    ignoring_header = await _answers(client, seeded, OWNER, VISIBILITY_ROUTES, tenant=UNKNOWN_TENANT)
    without_tenant = await _answers(client, seeded, OWNER_WITHOUT_TENANT, VISIBILITY_ROUTES)

    assert ignoring_header == {key: (200, None) for key in VISIBILITY_KEYS}
    # Still a 400 asking for the header, not the 403 of `require_tenant_context`: here nobody can name one.
    assert without_tenant == {key: HEADER_REQUIRED for key in VISIBILITY_KEYS}


def _refusal(ctx, **kwargs):
    with pytest.raises(HTTPException) as caught:
        require_tenant_context(ctx, **kwargs)
    return caught.value.status_code, caught.value.detail


def test_require_tenant_context_answers_each_missing_tenant_its_own_way():
    """No existence check here (the context was built from the token); three refusals, each with its own meaning."""
    api_key = AccessContext.api_key()
    platform_admin = AccessContext.from_user(53, 'platform_admin', None, None)
    unonboarded_owner = AccessContext.from_user(60, 'owner', None, [])

    assert _refusal(api_key) == (400, 'Tenant scope is required')
    assert require_tenant_context(api_key, allow_full_access=True) is None
    assert _refusal(platform_admin) == HEADER_REQUIRED
    assert _refusal(unonboarded_owner) == TENANT_ACCOUNT_REQUIRED
    assert require_tenant_context(AccessContext.from_user(53, 'platform_admin', 2, [3])) == 2
    assert require_tenant_context(AccessContext.from_user(1, 'owner', 1, [1, 2])) == 1


@pytest.mark.asyncio
async def test_the_sync_status_widget_asks_for_a_tenant_the_same_way(seeded, client):
    """The route-level view of `require_tenant_context`, through the dashboard access context."""
    platform_admin = await _answer(client, seeded, PLATFORM_ADMIN, 'GET', '/dashboard/widget/sync_status')
    unonboarded_owner = await _answer(client, seeded, OWNER_WITHOUT_TENANT, 'GET', '/dashboard/widget/sync_status')

    assert platform_admin == HEADER_REQUIRED
    assert unonboarded_owner == TENANT_ACCOUNT_REQUIRED
