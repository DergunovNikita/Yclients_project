"""`DELETE /auth/admin/yclients-credentials/{id}`: tenant isolation, role and demo gates, audit, persistence."""

from datetime import datetime

import pytest
import pytest_asyncio
from sqlalchemy import select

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
    YClientsCredential,
)

SEEDED_AT = datetime(2026, 1, 1)
OWN_CREDENTIAL, SECOND_OWN_CREDENTIAL, FOREIGN_CREDENTIAL = 1, 2, 3
USER_IDS = {
    'owner': 1,
    'platform_admin': 2,
    'foreign_owner': 3,
    'demo_owner': 4,
    'branch_admin': 5,
    'manager': 6,
    'admin': 7,
    'barber': 8,
}


def _user(role, *, tenant=1, is_demo=False):
    user_id = USER_IDS['demo_owner' if is_demo else role if tenant == 1 else 'foreign_owner']
    return PortalUser(
        id=user_id,
        portal_account_id=None if role == 'platform_admin' else tenant,
        email=f'user{user_id}@example.com',
        password_hash=cached_password_hash('Password12345!'),
        full_name=f'User {user_id}',
        role=role,
        is_active=True,
        is_demo=is_demo,
        email_verified_at=SEEDED_AT,
        created_at=SEEDED_AT,
    )


def _credential(credential_id, tenant):
    return YClientsCredential(
        id=credential_id,
        portal_account_id=tenant,
        title=f'Credential {credential_id}',
        partner_token_encrypted='token',
        login_encrypted='login',
        password_encrypted='password',
        is_active=True,
        created_at=SEEDED_AT,
        updated_at=SEEDED_AT,
    )


@pytest_asyncio.fixture
async def seeded(async_session, monkeypatch):
    """Tenant 1 (two credentials, every role, one demo owner) and tenant 2 (one credential, its owner)."""
    monkeypatch.setattr(auth_deps, 'AUTH_REQUIRE_LOGIN', True)
    async_session.add(Group(id=1, title='G'))
    async_session.add_all([PortalAccount(id=1, label='Tenant', created_at=SEEDED_AT),
                           PortalAccount(id=2, label='Other', created_at=SEEDED_AT)])
    async_session.add_all([Company(id=1, title='Branch 1', group_id=1), Company(id=2, title='Branch 2', group_id=1)])
    await async_session.flush()
    async_session.add_all([
        PortalBranch(portal_account_id=1, company_id=1),
        PortalBranch(portal_account_id=2, company_id=2),
        _user('owner'),
        _user('platform_admin'),
        _user('owner', tenant=2),
        _user('owner', is_demo=True),
        *[_user(role) for role in ('branch_admin', 'manager', 'admin', 'barber')],
        *[PortalUserBranch(user_id=USER_IDS[role], company_id=1) for role in ('branch_admin', 'manager', 'admin')],
        _credential(OWN_CREDENTIAL, 1),
        _credential(SECOND_OWN_CREDENTIAL, 1),
        _credential(FOREIGN_CREDENTIAL, 2),
    ])
    await async_session.commit()
    return async_session


@pytest_asyncio.fixture
async def client(seeded, client):
    """The shared client, with this module's data in place before the first request."""
    return client


async def _delete(client, db, role, credential_id, *, portal_account_header=None):
    user_id = USER_IDS[role]
    token_role = 'owner' if role in ('foreign_owner', 'demo_owner') else role
    headers = {'Authorization': f'Bearer {await issue_access_token(db, user_id, token_role)}'}
    if portal_account_header is not None:
        headers['X-Portal-Account-Id'] = str(portal_account_header)
    return await client.delete(f'/auth/admin/yclients-credentials/{credential_id}', headers=headers)


async def _credential_ids(db):
    return set((await db.execute(select(YClientsCredential.id))).scalars())


async def _delete_audits(db):
    rows = (
        await db.execute(select(PortalAuditEvent).where(PortalAuditEvent.action == 'yclients_credentials.deleted'))
    ).scalars().all()
    return [(row.target_type, row.target_id, row.portal_account_id, row.actor_user_id) for row in rows]


@pytest.mark.asyncio
async def test_owner_deletes_one_credential_and_the_audit_row_is_committed_with_it(client, seeded):
    """Catches a delete that spares the row, deletes a neighbour, forgets the audit, or never commits either.

    The test shares one session with the app, so the rollback below is what proves the commit: an uncommitted
    delete would be undone by it.
    """
    response = await _delete(client, seeded, 'owner', OWN_CREDENTIAL)
    await seeded.rollback()

    assert response.status_code == 200
    assert response.json()['success'] is True
    assert await _credential_ids(seeded) == {SECOND_OWN_CREDENTIAL, FOREIGN_CREDENTIAL}
    assert await _delete_audits(seeded) == [('yclients_credential', str(OWN_CREDENTIAL), 1, USER_IDS['owner'])]


@pytest.mark.asyncio
async def test_platform_admin_deletes_the_credential_of_the_tenant_it_selected(client, seeded):
    response = await _delete(client, seeded, 'platform_admin', FOREIGN_CREDENTIAL, portal_account_header=2)

    assert response.status_code == 200
    assert await _credential_ids(seeded) == {OWN_CREDENTIAL, SECOND_OWN_CREDENTIAL}
    # The audit row belongs to the credential's tenant, not to the (tenant-less) actor.
    assert await _delete_audits(seeded) == [
        ('yclients_credential', str(FOREIGN_CREDENTIAL), 2, USER_IDS['platform_admin'])
    ]


@pytest.mark.asyncio
async def test_an_owner_cannot_delete_another_tenants_credential(client, seeded):
    """Catches a lookup that is not scoped to the caller's tenant: it would let one owner wipe another's secrets."""
    response = await _delete(client, seeded, 'foreign_owner', OWN_CREDENTIAL)

    assert response.status_code == 404
    assert await _credential_ids(seeded) == {OWN_CREDENTIAL, SECOND_OWN_CREDENTIAL, FOREIGN_CREDENTIAL}
    assert await _delete_audits(seeded) == []


@pytest.mark.asyncio
async def test_a_platform_admin_cannot_delete_a_credential_outside_the_selected_tenant(client, seeded):
    """The selected tenant, not the credential id alone, decides what the platform admin may touch."""
    response = await _delete(client, seeded, 'platform_admin', OWN_CREDENTIAL, portal_account_header=2)

    assert response.status_code == 404
    assert await _credential_ids(seeded) == {OWN_CREDENTIAL, SECOND_OWN_CREDENTIAL, FOREIGN_CREDENTIAL}
    assert await _delete_audits(seeded) == []


@pytest.mark.asyncio
async def test_a_platform_admin_without_a_selected_tenant_is_refused_and_deletes_nothing(client, seeded):
    response = await _delete(client, seeded, 'platform_admin', OWN_CREDENTIAL)

    assert response.status_code == 400
    assert await _credential_ids(seeded) == {OWN_CREDENTIAL, SECOND_OWN_CREDENTIAL, FOREIGN_CREDENTIAL}
    assert await _delete_audits(seeded) == []


@pytest.mark.asyncio
async def test_deleting_a_credential_that_does_not_exist_is_a_404(client, seeded):
    response = await _delete(client, seeded, 'owner', 9999)

    assert response.status_code == 404
    assert await _delete_audits(seeded) == []


@pytest.mark.asyncio
async def test_the_demo_owner_cannot_delete_credentials(client, seeded):
    """The shared demo account is read-only: a missing `forbid_demo` would let any visitor delete the demo secrets."""
    response = await _delete(client, seeded, 'demo_owner', OWN_CREDENTIAL)

    assert response.status_code == 403
    assert await _credential_ids(seeded) == {OWN_CREDENTIAL, SECOND_OWN_CREDENTIAL, FOREIGN_CREDENTIAL}
    assert await _delete_audits(seeded) == []


@pytest.mark.asyncio
@pytest.mark.parametrize('role', ['branch_admin', 'manager', 'admin', 'barber'])
async def test_only_owners_and_platform_admins_delete_credentials(client, seeded, role):
    """Credentials are tenant-level secrets: a branch-scoped role must not reach them even inside its own tenant."""
    response = await _delete(client, seeded, role, OWN_CREDENTIAL)

    assert response.status_code == 403
    assert await _credential_ids(seeded) == {OWN_CREDENTIAL, SECOND_OWN_CREDENTIAL, FOREIGN_CREDENTIAL}
    assert await _delete_audits(seeded) == []
