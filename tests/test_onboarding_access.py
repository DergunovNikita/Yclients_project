"""Onboarding is an owner-only wizard that can be run once: who may call it and when it closes."""

from datetime import datetime

import pytest
import pytest_asyncio
from sqlalchemy import delete, func, select

import auth_deps
from conftest import issue_access_token
from helpers import cached_password_hash
from models import (
    Company,
    Group,
    PortalAccount,
    PortalAuditEvent,
    PortalBranch,
    PortalUser,
    PortalUserBranch,
    SyncJob,
    YClientsCredential,
)
from yclients_credentials import new_credential

SEEDED_AT = datetime(2026, 1, 1)
USER_IDS = {
    'owner': 1, 'completed_owner': 2, 'manager': 3, 'branch_admin': 4, 'admin': 5, 'barber': 6, 'platform_admin': 7,
}
NOT_OWNERS = ['manager', 'branch_admin', 'admin', 'barber', 'platform_admin']
PREFIXES = ['/onboarding', '/dashboard/onboarding']
CREDENTIALS_BODY = {'partner_token': 'partner', 'login': 'login', 'password': 'password'}
BRANCHES_BODY = {'credential_id': 1, 'company_ids': [101]}
STEPS = {
    'state': ('GET', '/state', None),
    'credentials': ('POST', '/credentials', CREDENTIALS_BODY),
    'branches': ('POST', '/branches', BRANCHES_BODY),
}


class _FakeYClients:
    """A YClients that accepts anything; every construction is recorded, so a test can tell the wizard went out."""

    constructed: list = []

    def __init__(self, partner_token, login, password):
        type(self).constructed.append(login)

    def authenticate(self):
        return True

    def get_groups(self):
        return [{'id': 10, 'title': 'Network', 'companies': [{'id': 101, 'title': 'Branch'}]}]


def _user(role, **fields):
    user_id = USER_IDS[role]
    return PortalUser(
        id=user_id,
        portal_account_id=None if role in ('platform_admin', 'owner') else 1,  # the wizard gives a new owner its tenant
        email=f'user{user_id}@example.com',
        password_hash=cached_password_hash('Password12345!'),
        full_name=f'User {user_id}',
        role='owner' if role == 'completed_owner' else role,
        is_active=True,
        email_verified_at=SEEDED_AT,
        created_at=SEEDED_AT,
        **fields,
    )


@pytest_asyncio.fixture
async def seeded(async_session, monkeypatch):
    """One tenant with a stored credential and a finished owner, every other role, and a new owner without a tenant."""
    monkeypatch.setattr(auth_deps, 'AUTH_REQUIRE_LOGIN', True)
    monkeypatch.setenv('PORTAL_CREDENTIALS_ENCRYPTION_KEY', 'test-encryption-key')
    _FakeYClients.constructed = []
    monkeypatch.setattr('data_sources.YClientsAPI', _FakeYClients)
    async_session.add(Group(id=1, title='G'))
    async_session.add(PortalAccount(id=1, label='Tenant', created_at=SEEDED_AT))
    async_session.add(Company(id=1, title='Branch 1', group_id=1))
    await async_session.flush()
    async_session.add_all([
        PortalBranch(portal_account_id=1, company_id=1),
        _user('owner'),
        _user('completed_owner', onboarding_completed_at=SEEDED_AT),
        *[_user(role) for role in ('manager', 'branch_admin', 'admin', 'barber', 'platform_admin')],
        *[PortalUserBranch(user_id=USER_IDS[role], company_id=1) for role in ('manager', 'branch_admin', 'admin')],
    ])
    credential = new_credential(1, 'Stored', 'partner', 'login', 'password')
    credential.id = 1
    async_session.add(credential)
    await async_session.commit()
    return async_session


@pytest_asyncio.fixture
async def client(seeded, client):
    """The shared client, with this module's data in place before the first request."""
    return client


async def _call(client, db, role, prefix, step):
    method, suffix, body = STEPS[step]
    token_role = 'owner' if role == 'completed_owner' else role
    headers = {'Authorization': f'Bearer {await issue_access_token(db, USER_IDS[role], token_role)}'}
    return await client.request(method, f'{prefix}{suffix}', headers=headers, json=body)


async def _count(db, model):
    return await db.scalar(select(func.count()).select_from(model))


@pytest.mark.asyncio
@pytest.mark.parametrize('step', list(STEPS))
@pytest.mark.parametrize('role', NOT_OWNERS)
async def test_only_an_owner_can_use_any_onboarding_step(client, seeded, role, step):
    """Catches a step that forgets the owner gate: a manager could then attach credentials or branches to a tenant.

    With the gate gone the fake YClients accepts the call, so a leak shows as a stored credential, a completed
    onboarding or a queued sync, not only as a status code.
    """
    response = await _call(client, seeded, role, '/onboarding', step)

    assert response.status_code == 403
    assert _FakeYClients.constructed == []
    assert await _count(seeded, YClientsCredential) == 1
    assert await _count(seeded, SyncJob) == 0
    assert await _count(seeded, PortalAccount) == 1
    user = await seeded.get(PortalUser, USER_IDS[role])
    assert user.onboarding_completed_at is None
    assert await _count(seeded, PortalAuditEvent) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize('step', ['credentials', 'branches'])
async def test_a_finished_onboarding_cannot_be_run_again(client, seeded, step):
    """The wizard is one-shot: a repeat must not add credentials, take branches or queue a second full sync."""
    response = await _call(client, seeded, 'completed_owner', '/onboarding', step)

    assert response.status_code == 409
    assert _FakeYClients.constructed == []
    assert await _count(seeded, YClientsCredential) == 1
    assert await _count(seeded, SyncJob) == 0
    assert await _count(seeded, PortalBranch) == 1


@pytest.mark.asyncio
async def test_the_state_of_a_finished_onboarding_stays_readable(client, seeded):
    """The SPA asks for the state on every login to decide where to go; closing it would lock owners out."""
    response = await _call(client, seeded, 'completed_owner', '/onboarding', 'state')

    assert response.status_code == 200
    assert response.json()['data']['step'] == 'done'


@pytest.mark.asyncio
async def test_a_finished_owner_without_a_credential_is_not_sent_back_into_the_closed_wizard(client, seeded):
    """The wizard's POSTs answer 409 once finished, so any other step would trap an owner who is re-keying."""
    owner = await seeded.get(PortalUser, USER_IDS['completed_owner'])
    owner.portal_account_id = 1
    await seeded.execute(delete(YClientsCredential))
    await seeded.execute(delete(PortalBranch))
    await seeded.commit()

    response = await _call(client, seeded, 'completed_owner', '/onboarding', 'state')

    assert response.json()['data']['step'] == 'done'


@pytest.mark.asyncio
@pytest.mark.parametrize('prefix', PREFIXES)
async def test_an_owner_mid_onboarding_is_let_through_every_step(client, seeded, prefix):
    """The gates must stop the wrong caller only: the owner still passes `state`, `credentials` and `branches`."""
    state = await _call(client, seeded, 'owner', prefix, 'state')
    credentials = await _call(client, seeded, 'owner', prefix, 'credentials')
    token = await issue_access_token(seeded, USER_IDS['owner'], 'owner')
    branches = await client.post(
        f'{prefix}/branches',
        headers={'Authorization': f'Bearer {token}'},
        json={'credential_id': credentials.json()['data']['credential_id'], 'company_ids': [101]},
    )

    assert (state.status_code, credentials.status_code, branches.status_code) == (200, 200, 200)
    owner = await seeded.get(PortalUser, USER_IDS['owner'])
    assert owner.onboarding_completed_at is not None


@pytest.mark.asyncio
async def test_state_stamps_an_onboarding_that_the_data_already_completed(client, seeded):
    """An owner whose tenant already holds a credential and a branch is finished the moment the state is read.

    Catches the stamp being flushed but never committed: the SPA would then ask for the state again on every login.
    """
    owner = await seeded.get(PortalUser, USER_IDS['owner'])
    owner.portal_account_id = 1
    await seeded.commit()

    response = await _call(client, seeded, 'owner', '/onboarding', 'state')

    assert response.status_code == 200
    assert response.json()['data']['step'] == 'done'
    stamped = await seeded.scalar(
        select(PortalUser.onboarding_completed_at).where(PortalUser.id == USER_IDS['owner'])
    )
    assert stamped is not None


@pytest.mark.asyncio
async def test_a_failed_reauthentication_is_remembered_on_the_credential(client, seeded, monkeypatch):
    """The 400 must not roll back the failure mark, or the owner is never asked to re-enter the credential."""
    monkeypatch.setattr(_FakeYClients, 'authenticate', lambda self: False)
    owner = await seeded.get(PortalUser, USER_IDS['owner'])
    owner.portal_account_id = 1
    await seeded.commit()
    token = await issue_access_token(seeded, USER_IDS['owner'], 'owner')

    response = await client.post(
        '/onboarding/branches', headers={'Authorization': f'Bearer {token}'}, json=BRANCHES_BODY
    )

    assert response.status_code == 400
    needs_reauth = await seeded.scalar(select(YClientsCredential.needs_reauth).where(YClientsCredential.id == 1))
    assert needs_reauth is True
    assert await _count(seeded, PortalBranch) == 1
