"""Tenants, YClients credentials and onboarding."""

import json

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import func, select

from clock import utcnow
from auth_service import hash_password
from conftest import issue_access_token
from report_helpers import get_summary
from yclients_credentials import decrypt_secret, new_credential
from models import (
    Company,
    PortalAccount,
    PortalAuditEvent,
    PortalBranch,
    PortalUser,
    SyncJob,
    YClientsCredential,
    YClientsCredentialCompany,
)
from auth_helpers import _Api, _bearer


@pytest.mark.asyncio
async def test_platform_admin_me_without_selected_tenant(auth_db, monkeypatch, client):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    platform_admin = PortalUser(
        id=50,
        portal_account_id=None,
        email='platform@example.com',
        password_hash=hash_password('Platform12345!'),
        full_name='Platform Admin',
        role='platform_admin',
        is_active=True,
        email_verified_at=utcnow(),
        created_at=utcnow(),
    )
    auth_db.add(platform_admin)
    await auth_db.commit()

    token = await issue_access_token(auth_db, 50, 'platform_admin')
    me = await client.get('/auth/me', headers={'Authorization': f'Bearer {token}'})

    assert me.status_code == 200
    assert me.json()['data']['role'] == 'platform_admin'
    assert me.json()['data']['portal_account_id'] is None


@pytest.mark.asyncio
async def test_platform_admin_lists_portal_accounts(auth_db, monkeypatch, client):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    platform_admin = PortalUser(
        id=51,
        portal_account_id=None,
        email='platform.list@example.com',
        password_hash=hash_password('Platform12345!'),
        full_name='Platform Admin',
        role='platform_admin',
        is_active=True,
        email_verified_at=utcnow(),
        created_at=utcnow(),
    )
    auth_db.add(platform_admin)
    await auth_db.commit()

    token = await issue_access_token(auth_db, 51, 'platform_admin')
    response = await client.get(
        '/auth/portal-accounts',
        headers={'Authorization': f'Bearer {token}'},
    )

    assert response.status_code == 200
    assert [(row['id'], row['label'], row['branch_count']) for row in response.json()['data']] == [
        (1, 'Default tenant', 2)
    ]


@pytest.mark.asyncio
async def test_platform_admin_yclients_payload_test_requires_and_audits_selected_tenant(auth_db, monkeypatch, client):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    partner_secret = 'platform-partner-secret'
    login_secret = 'platform-login-secret'
    password_secret = 'platform-password-secret'
    platform_admin = PortalUser(
        id=52,
        portal_account_id=None,
        email='platform.credentials@example.com',
        password_hash=hash_password('Platform12345!'),
        full_name='Platform Credentials',
        role='platform_admin',
        is_active=True,
        email_verified_at=utcnow(),
        created_at=utcnow(),
    )
    auth_db.add(platform_admin)
    await auth_db.commit()

    class FakeYClientsAPI:
        def __init__(self, partner_token, login, password):
            self.partner_token = partner_token
            self.login = login
            self.password = password

        def authenticate(self):
            return (
                self.partner_token == partner_secret
                and self.login == login_secret
                and self.password == password_secret
            )

    monkeypatch.setattr('data_sources.YClientsAPI', FakeYClientsAPI)

    token = await issue_access_token(auth_db, 52, 'platform_admin')
    payload = {
        'partner_token': partner_secret,
        'login': login_secret,
        'password': password_secret,
    }
    missing_tenant = await client.post(
        '/auth/admin/yclients-credentials/test',
        headers={'Authorization': f'Bearer {token}'},
        json=payload,
    )
    unknown_tenant = await client.post(
        '/auth/admin/yclients-credentials/test',
        headers={'Authorization': f'Bearer {token}', 'X-Portal-Account-Id': '999'},
        json=payload,
    )
    unknown_tenant_saved_test = await client.post(
        '/auth/admin/yclients-credentials/404/test',
        headers={'Authorization': f'Bearer {token}', 'X-Portal-Account-Id': '999'},
    )
    selected_tenant = await client.post(
        '/auth/admin/yclients-credentials/test',
        headers={'Authorization': f'Bearer {token}', 'X-Portal-Account-Id': '1'},
        json=payload,
    )

    assert missing_tenant.status_code == 400
    assert unknown_tenant.status_code == 404
    assert unknown_tenant_saved_test.status_code == 404
    assert selected_tenant.status_code == 200
    for secret in (partner_secret, login_secret, password_secret):
        assert secret not in missing_tenant.text
        assert secret not in unknown_tenant.text
        assert secret not in unknown_tenant_saved_test.text
        assert secret not in selected_tenant.text
    audits = (
        await auth_db.execute(
            select(PortalAuditEvent)
            .where(PortalAuditEvent.action.in_([
                'yclients_credentials.payload_tested',
                'yclients_credentials.tested',
            ]))
            .order_by(PortalAuditEvent.id.asc())
        )
    ).scalars().all()
    assert all(audit.portal_account_id != 999 for audit in audits)
    assert any(
        audit.action == 'yclients_credentials.payload_tested'
        and audit.portal_account_id is None
        and audit.metadata_json == {
            'success': False,
            'error_type': 'tenant_selection_failed',
            'requested_portal_account_id': 999,
        }
        for audit in audits
    )
    assert any(
        audit.action == 'yclients_credentials.tested'
        and audit.portal_account_id is None
        and audit.metadata_json == {
            'success': False,
            'error_type': 'credential_lookup_failed',
            'requested_portal_account_id': 999,
        }
        for audit in audits
    )
    audit = audits[-1]
    assert audit is not None
    assert audit.actor_user_id == 52
    assert audit.portal_account_id == 1
    assert audit.metadata_json == {'source_type': 'yclients', 'success': True}
    metadata_text = json.dumps(audit.metadata_json, sort_keys=True)
    for secret in (partner_secret, login_secret, password_secret):
        assert secret not in metadata_text


@pytest.mark.asyncio
async def test_platform_admin_filters_yclients_credentials_by_selected_tenant(auth_db, monkeypatch, client):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    auth_db.add(Company(id=3, external_id=3, title='Branch 3', group_id=1))
    auth_db.add(PortalAccount(id=2, label='Second tenant', created_at=utcnow()))
    auth_db.add(PortalBranch(portal_account_id=2, company_id=3))
    auth_db.add(
        PortalUser(
            id=52,
            portal_account_id=None,
            email='platform.credentials@example.com',
            password_hash=hash_password('Platform12345!'),
            full_name='Platform Admin',
            role='platform_admin',
            is_active=True,
            email_verified_at=utcnow(),
            created_at=utcnow(),
        )
    )
    auth_db.add_all([
        YClientsCredential(
            id=1,
            portal_account_id=1,
            title='Tenant A Credentials',
            partner_token_encrypted='token-a',
            login_encrypted='login-a',
            password_encrypted='password-a',
            is_active=True,
            created_at=utcnow(),
            updated_at=utcnow(),
        ),
        YClientsCredential(
            id=2,
            portal_account_id=2,
            title='Tenant B Credentials',
            partner_token_encrypted='token-b',
            login_encrypted='login-b',
            password_encrypted='password-b',
            is_active=True,
            created_at=utcnow(),
            updated_at=utcnow(),
        ),
        YClientsCredentialCompany(credential_id=1, company_id=1),
        YClientsCredentialCompany(credential_id=2, company_id=3),
    ])
    await auth_db.commit()

    token = await issue_access_token(auth_db, 52, 'platform_admin')
    headers = {'Authorization': f'Bearer {token}'}
    all_credentials = await client.get('/auth/admin/yclients-credentials', headers=headers)
    tenant_b_credentials = await client.get(
        '/auth/admin/yclients-credentials',
        headers={**headers, 'X-Portal-Account-Id': '2'},
    )
    unknown_tenant_credentials = await client.get(
        '/auth/admin/yclients-credentials',
        headers={**headers, 'X-Portal-Account-Id': '999'},
    )

    assert all_credentials.status_code == 400
    assert all_credentials.json()['detail'] == 'portal_account_id is required'
    assert unknown_tenant_credentials.status_code == 404
    assert unknown_tenant_credentials.json()['detail'] == 'Portal account not found'
    assert tenant_b_credentials.status_code == 200
    assert [item['title'] for item in tenant_b_credentials.json()['data']] == ['Tenant B Credentials']
    audits = (
        await auth_db.execute(
            select(PortalAuditEvent)
            .where(PortalAuditEvent.action == 'yclients_credentials.listed')
            .order_by(PortalAuditEvent.id.asc())
        )
    ).scalars().all()
    assert all(audit.portal_account_id != 999 for audit in audits)
    assert any(audit.metadata_json == {'success': False, 'error_type': 'tenant_selection_failed'} for audit in audits)
    assert any(
        audit.portal_account_id is None
        and audit.metadata_json == {
            'success': False,
            'error_type': 'tenant_selection_failed',
            'requested_portal_account_id': 999,
        }
        for audit in audits
    )
    # The successful list of tenant 2 left no row behind.
    assert not any(audit.portal_account_id == 2 for audit in audits)


@pytest.mark.asyncio
async def test_platform_admin_move_yclients_credentials_requires_company_ids(auth_db, monkeypatch, client):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    auth_db.add(Company(id=3, external_id=3, title='Branch 3', group_id=1))
    auth_db.add(PortalAccount(id=2, label='Second tenant', created_at=utcnow()))
    auth_db.add(PortalBranch(portal_account_id=2, company_id=3))
    auth_db.add(
        PortalUser(
            id=53,
            portal_account_id=None,
            email='platform.move.required@example.com',
            password_hash=hash_password('Platform12345!'),
            full_name='Platform Admin',
            role='platform_admin',
            is_active=True,
            email_verified_at=utcnow(),
            created_at=utcnow(),
        )
    )
    auth_db.add(
        YClientsCredential(
            id=3,
            portal_account_id=1,
            title='Tenant A Credentials',
            partner_token_encrypted='token-a',
            login_encrypted='login-a',
            password_encrypted='password-a',
            is_active=True,
            created_at=utcnow(),
            updated_at=utcnow(),
        )
    )
    auth_db.add(YClientsCredentialCompany(credential_id=3, company_id=1))
    await auth_db.commit()

    token = await issue_access_token(auth_db, 53, 'platform_admin')
    response = await client.patch(
        '/auth/admin/yclients-credentials/3',
        headers={
            'Authorization': f'Bearer {token}',
            'X-Portal-Account-Id': '1',
        },
        json={'portal_account_id': 2, 'is_active': True},
    )
    unknown_tenant = await client.patch(
        '/auth/admin/yclients-credentials/3',
        headers={
            'Authorization': f'Bearer {token}',
            'X-Portal-Account-Id': '1',
        },
        json={'portal_account_id': 999, 'company_ids': [], 'is_active': True},
    )

    assert response.status_code == 400
    assert 'company_ids' in response.json()['detail']
    assert unknown_tenant.status_code == 404
    assert unknown_tenant.json()['detail'] == 'Portal account not found'
    credential = await auth_db.get(YClientsCredential, 3)
    assert credential.portal_account_id == 1
    links = (await auth_db.execute(select(YClientsCredentialCompany.company_id))).scalars().all()
    assert links == [1]


@pytest.mark.asyncio
async def test_platform_admin_move_yclients_credentials_updates_company_bindings(auth_db, monkeypatch, client):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    auth_db.add(Company(id=3, external_id=3, title='Branch 3', group_id=1))
    auth_db.add(PortalAccount(id=2, label='Second tenant', created_at=utcnow()))
    auth_db.add(PortalBranch(portal_account_id=2, company_id=3))
    auth_db.add(
        PortalUser(
            id=54,
            portal_account_id=None,
            email='platform.move.valid@example.com',
            password_hash=hash_password('Platform12345!'),
            full_name='Platform Admin',
            role='platform_admin',
            is_active=True,
            email_verified_at=utcnow(),
            created_at=utcnow(),
        )
    )
    auth_db.add(
        YClientsCredential(
            id=4,
            portal_account_id=1,
            title='Tenant A Credentials',
            partner_token_encrypted='token-a',
            login_encrypted='login-a',
            password_encrypted='password-a',
            is_active=True,
            created_at=utcnow(),
            updated_at=utcnow(),
        )
    )
    auth_db.add(YClientsCredentialCompany(credential_id=4, company_id=1))
    await auth_db.commit()

    token = await issue_access_token(auth_db, 54, 'platform_admin')
    response = await client.patch(
        '/auth/admin/yclients-credentials/4',
        headers={
            'Authorization': f'Bearer {token}',
            'X-Portal-Account-Id': '1',
        },
        json={'portal_account_id': 2, 'company_ids': [3], 'is_active': True},
    )

    assert response.status_code == 200
    credential = await auth_db.get(YClientsCredential, 4)
    assert credential.portal_account_id == 2
    links = (await auth_db.execute(select(YClientsCredentialCompany.company_id))).scalars().all()
    assert links == [3]


@pytest.mark.asyncio
async def test_platform_admin_create_yclients_credentials_rejects_unknown_tenant(auth_db, monkeypatch, client):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    platform_admin = PortalUser(
        id=57,
        portal_account_id=None,
        email='platform.create.credentials@example.com',
        password_hash=hash_password('Platform12345!'),
        full_name='Platform Create Credentials',
        role='platform_admin',
        is_active=True,
        email_verified_at=utcnow(),
        created_at=utcnow(),
    )
    auth_db.add(platform_admin)
    await auth_db.commit()

    token = await issue_access_token(auth_db, 57, 'platform_admin')
    response = await client.post(
        '/auth/admin/yclients-credentials',
        headers={'Authorization': f'Bearer {token}', 'X-Portal-Account-Id': '999'},
        json={
            'title': 'Unknown tenant',
            'partner_token': 'create-partner-secret',
            'login': 'create-login-secret',
            'password': 'create-password-secret',
            'company_ids': [],
        },
    )

    assert response.status_code == 404
    assert response.json()['detail'] == 'Portal account not found'
    for secret in ('create-partner-secret', 'create-login-secret', 'create-password-secret'):
        assert secret not in response.text


@pytest.mark.asyncio
async def test_branch_user_cannot_access_other_branch(auth_db, monkeypatch, client):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    token = await issue_access_token(auth_db, 2, 'manager')

    allowed = await client.get(
        '/dashboard/branches',
        headers={'Authorization': f'Bearer {token}'},
    )
    assert allowed.status_code == 200
    assert [item['id'] for item in allowed.json()['data']] == [1]

    forbidden = await get_summary(
        client,
        params={'start_date': '2025-01-01', 'end_date': '2025-01-31', 'company_id': 2},
        headers={'Authorization': f'Bearer {token}'},
    )
    assert forbidden.status_code == 403


@pytest.mark.asyncio
async def test_onboarding_branches_queue_full_sync(auth_db, monkeypatch, client):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    monkeypatch.setenv('PORTAL_CREDENTIALS_ENCRYPTION_KEY', 'test-encryption-key')
    token = await issue_access_token(auth_db, 1, 'owner')

    class FakeYClientsAPI:
        def __init__(self, partner_token, login, password):
            self.partner_token = partner_token
            self.login = login
            self.password = password

        def authenticate(self):
            return self.partner_token == 'partner' and self.login == 'login' and self.password == 'password'

        def get_groups(self):
            return [
                {
                    'id': 1,
                    'title': 'G1',
                    'companies': [
                        {'id': 1, 'title': 'Branch 1'},
                        {'id': 2, 'title': 'Branch 2'},
                    ],
                }
            ]

    monkeypatch.setattr('data_sources.YClientsAPI', FakeYClientsAPI)

    credentials = await client.post(
        '/onboarding/credentials',
        headers={'Authorization': f'Bearer {token}'},
        json={'partner_token': 'partner', 'login': 'login', 'password': 'password'},
    )
    assert credentials.status_code == 200
    credential_id = credentials.json()['data']['credential_id']

    branches = await client.post(
        '/onboarding/branches',
        headers={'Authorization': f'Bearer {token}'},
        json={'credential_id': credential_id, 'company_ids': [1, 2]},
    )

    assert branches.status_code == 200
    data = branches.json()['data']
    assert data['source_type'] == 'yclients'
    assert data['company_ids'] == [1, 2]
    assert data['sync_status'] == 'queued'
    assert data['sync_job_id']

    job = await auth_db.get(SyncJob, data['sync_job_id'])
    assert job.mode == 'full'
    assert job.initiator == 'onboarding'
    assert job.portal_account_id == 1
    assert job.credential_id == credential_id
    assert job.company_ids == [1, 2]

    links = (await auth_db.execute(select(YClientsCredentialCompany.company_id))).scalars().all()
    assert sorted(links) == [1, 2]


@pytest.mark.asyncio
async def test_onboarding_credentials_rejects_branch_owned_by_other_tenant(auth_db, monkeypatch, client):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    monkeypatch.setenv('PORTAL_CREDENTIALS_ENCRYPTION_KEY', 'test-encryption-key')
    auth_db.add(Company(id=3, external_id=3, title='Branch 3', group_id=1))
    auth_db.add(PortalAccount(id=2, label='Other tenant', created_at=utcnow()))
    auth_db.add(PortalBranch(portal_account_id=2, company_id=3))
    auth_db.add(PortalUser(
        id=60,
        portal_account_id=2,
        email='other-owner@example.com',
        password_hash=hash_password('Owner12345!'),
        full_name='Other Owner',
        role='owner',
        is_active=True,
        email_verified_at=utcnow(),
        created_at=utcnow(),
    ))
    await auth_db.commit()
    token = await issue_access_token(auth_db, 1, 'owner')

    class FakeYClientsAPI:
        def __init__(self, partner_token, login, password):
            pass

        def authenticate(self):
            return True

        def get_groups(self):
            return [{'id': 1, 'title': 'G1', 'companies': [{'id': 3, 'title': 'Branch 3'}]}]

    monkeypatch.setattr('data_sources.YClientsAPI', FakeYClientsAPI)

    response = await client.post(
        '/onboarding/credentials',
        headers={'Authorization': f'Bearer {token}'},
        json={'partner_token': 'partner', 'login': 'login', 'password': 'password'},
    )

    assert response.status_code == 409


@pytest.mark.asyncio
async def test_onboarding_claims_branch_from_admin_only_tenant_with_active_credential(auth_db, monkeypatch, client):
    """Owner takes over branches from an admin-only tenant even if a platform
    admin previously uploaded YClients credentials for them: the stale
    credential<->company link is detached, and the owner's fresh credential
    becomes the new owner of the company."""
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    monkeypatch.setenv('PORTAL_CREDENTIALS_ENCRYPTION_KEY', 'test-encryption-key')
    auth_db.add(Company(id=3, external_id=3, title='Branch 3', group_id=1))
    auth_db.add(PortalAccount(id=2, label='Prepared tenant', created_at=utcnow()))
    auth_db.add(PortalBranch(portal_account_id=2, company_id=3))
    auth_db.add(
        PortalUser(
            id=62,
            portal_account_id=2,
            email='old-platform-active@example.com',
            password_hash=hash_password('Platform12345!'),
            full_name='Old Platform Admin',
            role='platform_admin',
            is_active=True,
            email_verified_at=utcnow(),
            created_at=utcnow(),
        )
    )
    auth_db.add(
        YClientsCredential(
            id=5,
            portal_account_id=2,
            title='Prepared credential',
            partner_token_encrypted='token',
            login_encrypted='login',
            password_encrypted='password',
            is_active=True,
            created_at=utcnow(),
            updated_at=utcnow(),
        )
    )
    auth_db.add(YClientsCredentialCompany(credential_id=5, company_id=3))
    await auth_db.commit()
    token = await issue_access_token(auth_db, 1, 'owner')

    class FakeYClientsAPI:
        def __init__(self, partner_token, login, password):
            pass

        def authenticate(self):
            return True

        def get_groups(self):
            return [{'id': 1, 'title': 'G1', 'companies': [{'id': 3, 'title': 'Branch 3'}]}]

    monkeypatch.setattr('data_sources.YClientsAPI', FakeYClientsAPI)

    credentials = await client.post(
        '/onboarding/credentials',
        headers={'Authorization': f'Bearer {token}'},
        json={'partner_token': 'partner', 'login': 'login', 'password': 'password'},
    )
    assert credentials.status_code == 200
    credential_id = credentials.json()['data']['credential_id']

    branches = await client.post(
        '/onboarding/branches',
        headers={'Authorization': f'Bearer {token}'},
        json={'credential_id': credential_id, 'company_ids': [3]},
    )

    assert branches.status_code == 200
    branch = (
        await auth_db.execute(select(PortalBranch).where(PortalBranch.company_id == 3))
    ).scalar_one()
    assert branch.portal_account_id == 1
    link = (
        await auth_db.execute(select(YClientsCredentialCompany).where(YClientsCredentialCompany.company_id == 3))
    ).scalar_one()
    assert link.credential_id == credential_id
    assert link.credential_id != 5


@pytest.mark.asyncio
async def test_onboarding_waits_on_its_second_step_until_the_tenant_has_a_branch(auth_db, monkeypatch, client):
    """A key is saved and no branch is picked yet: the wizard must not report itself finished."""
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    auth_db.add(PortalAccount(id=7, label='Fresh', created_at=utcnow()))
    auth_db.add(Company(id=3, external_id=3, title='Branch 3', group_id=1))
    await auth_db.flush()
    auth_db.add(
        PortalUser(
            id=70, portal_account_id=7, email='fresh-owner@example.com', password_hash='x', role='owner',
            is_active=True, email_verified_at=utcnow(), created_at=utcnow(),
        )
    )
    auth_db.add(
        YClientsCredential(
            portal_account_id=7, title='Key', partner_token_encrypted='x', login_encrypted='x',
            password_encrypted='x', created_at=utcnow(), updated_at=utcnow(),
        )
    )
    await auth_db.commit()
    headers = {'Authorization': f"Bearer {await issue_access_token(auth_db, 70, 'owner')}"}

    waiting = await client.get('/onboarding/state', headers=headers)
    auth_db.add(PortalBranch(portal_account_id=7, company_id=3))
    await auth_db.commit()
    finished = await client.get('/onboarding/state', headers=headers)

    assert [waiting.json()['data']['step'], finished.json()['data']['step']] == ['pending_branches', 'done']


@pytest.mark.asyncio
async def test_onboarding_credentials_creates_tenant_for_new_owner(auth_db, monkeypatch, client):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    monkeypatch.setenv('PORTAL_CREDENTIALS_ENCRYPTION_KEY', 'test-encryption-key')
    owner = PortalUser(
        id=70,
        portal_account_id=None,
        email='new-owner@example.com',
        password_hash=hash_password('Owner12345!'),
        full_name='New Owner',
        role='owner',
        is_active=True,
        email_verified_at=utcnow(),
        created_at=utcnow(),
    )
    auth_db.add(owner)
    auth_db.add(Company(id=3, external_id=3, title='Branch 3', group_id=1))
    await auth_db.commit()
    token = await issue_access_token(auth_db, 70, 'owner')

    class FakeYClientsAPI:
        def __init__(self, partner_token, login, password):
            pass

        def authenticate(self):
            return True

        def get_groups(self):
            return [{'id': 1, 'title': 'G1', 'companies': [{'id': 3, 'title': 'Branch 3'}]}]

    monkeypatch.setattr('data_sources.YClientsAPI', FakeYClientsAPI)

    state = await client.get('/onboarding/state', headers={'Authorization': f'Bearer {token}'})
    before_count = await auth_db.scalar(select(func.count(PortalAccount.id)))
    credentials = await client.post(
        '/onboarding/credentials',
        headers={'Authorization': f'Bearer {token}'},
        json={'partner_token': 'partner', 'login': 'login', 'password': 'password'},
    )

    assert state.status_code == 200
    assert state.json()['data']['step'] == 'pending_credentials'
    assert before_count == 1
    assert credentials.status_code == 200
    await auth_db.refresh(owner)
    assert owner.portal_account_id is not None
    assert owner.portal_account_id != 1
    account = await auth_db.get(PortalAccount, owner.portal_account_id)
    assert account is not None
    credential_id = credentials.json()['data']['credential_id']
    credential = await auth_db.get(YClientsCredential, credential_id)
    assert credential.portal_account_id == owner.portal_account_id


@pytest.mark.parametrize('phase', ['credential_test', 'company_discovery'])
@pytest.mark.parametrize(('failure_kind', 'expected_status'), [('http', 429), ('unexpected', 500)])
@pytest.mark.asyncio
async def test_create_yclients_credential_failures_are_sanitized_and_audited(
    auth_db,
    monkeypatch,
    phase,
    failure_kind,
    expected_status,
    client,
):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    secret = 'credential-create-secret'
    failure = (
        HTTPException(status_code=429, detail=f'upstream rejected {secret}')
        if failure_kind == 'http'
        else RuntimeError(f'unexpected failure with {secret}')
    )

    class UpstreamFails:
        def __init__(self, partner_token, login, password):
            pass

        def authenticate(self):
            if phase == 'credential_test':
                raise failure
            return True

        def get_groups(self):
            raise failure

    monkeypatch.setattr('data_sources.YClientsAPI', UpstreamFails)
    company_ids = [1] if phase == 'credential_test' else []

    response = await client.post(
        '/auth/admin/yclients-credentials',
        headers={'Authorization': f"Bearer {await issue_access_token(auth_db, 1, 'owner')}"},
        json={
            'title': 'Credential that fails safely',
            'partner_token': secret,
            'login': 'login',
            'password': 'password',
            'company_ids': company_ids,
        },
    )

    assert response.status_code == expected_status
    assert response.json()['detail'] == 'Data source authentication failed'
    assert secret not in response.text
    assert await auth_db.scalar(select(func.count()).select_from(YClientsCredential)) == 0
    audits = list((await auth_db.scalars(
        select(PortalAuditEvent).where(PortalAuditEvent.action == 'yclients_credentials.create_failed')
    )).all())
    assert len(audits) == 1
    assert audits[0].portal_account_id == 1
    assert audits[0].metadata_json == {
        'success': False,
        'error_type': 'HTTPException' if failure_kind == 'http' else 'RuntimeError',
    }


@pytest.mark.asyncio
async def test_create_credential_does_not_save_one_when_the_group_listing_fails(auth_db, monkeypatch):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)

    class GroupListingFails:
        def __init__(self, *args, **kwargs):
            pass

        def authenticate(self):
            return True

        def get_groups(self):
            return None

    monkeypatch.setattr('data_sources.YClientsAPI', GroupListingFails)

    async with _Api(auth_db) as client:
        response = await client.post(
            '/auth/admin/yclients-credentials',
            headers=await _bearer(auth_db, 1, 'owner'),
            json={'title': 'No listing', 'partner_token': 'p', 'login': 'l', 'password': 'w', 'company_ids': []},
        )

    assert response.status_code == 400
    assert response.json()['detail'] == 'Data source authentication failed'
    assert await auth_db.scalar(select(func.count()).select_from(YClientsCredential)) == 0


PARTNER_SECRET = 'partner-secret-value'
LOGIN_SECRET = 'login-secret-value'
PASSWORD_SECRET = 'password-secret-value'
BAD_PARTNER_SECRET = 'bad-partner-secret-value'
BAD_LOGIN_SECRET = 'bad-login-secret-value'
BAD_PASSWORD_SECRET = 'bad-password-secret-value'
VALIDATION_SECRET = 'validation-secret-value'
ALL_SECRET_VALUES = (
    PARTNER_SECRET,
    LOGIN_SECRET,
    PASSWORD_SECRET,
    BAD_PARTNER_SECRET,
    BAD_LOGIN_SECRET,
    BAD_PASSWORD_SECRET,
    VALIDATION_SECRET,
)
RAW_SECRET_KEYS = {
    'partner_token',
    'login',
    'password',
    'partner_token_encrypted',
    'login_encrypted',
    'password_encrypted',
}


def _assert_no_raw_secret_fields(value):
    if isinstance(value, dict):
        for key, item in value.items():
            assert key not in RAW_SECRET_KEYS
            assert not key.endswith('_encrypted')
            _assert_no_raw_secret_fields(item)
    elif isinstance(value, list):
        for item in value:
            _assert_no_raw_secret_fields(item)
    elif isinstance(value, str):
        for secret in ALL_SECRET_VALUES:
            assert secret not in value


@pytest_asyncio.fixture
async def owner_credential_flow(auth_db, monkeypatch, client):
    """The owner tests, saves, edits and lists a credential; every response of the walk, keyed by step."""
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    monkeypatch.setenv('PORTAL_CREDENTIALS_ENCRYPTION_KEY', 'test-encryption-key')
    headers = {'Authorization': f'Bearer {await issue_access_token(auth_db, 1, "owner")}'}

    class FakeYClientsAPI:
        def __init__(self, partner_token, login, password):
            self.partner_token = partner_token
            self.login = login
            self.password = password

        def authenticate(self):
            return (
                self.partner_token == PARTNER_SECRET
                and self.login == LOGIN_SECRET
                and self.password == PASSWORD_SECRET
            )

    monkeypatch.setattr('data_sources.YClientsAPI', FakeYClientsAPI)
    good = {'partner_token': PARTNER_SECRET, 'login': LOGIN_SECRET, 'password': PASSWORD_SECRET}
    test_url = '/auth/admin/yclients-credentials/test'
    steps = {}
    steps['payload_test'] = await client.post(test_url, headers=headers, json=good)
    steps['missing_payload_test'] = await client.post(test_url, headers=headers, json={})
    steps['unsupported_source_test'] = await client.post(
        test_url, headers=headers, json={'source_type': 'unsupported', **good}
    )
    steps['bad_payload_test'] = await client.post(
        test_url,
        headers=headers,
        json={'partner_token': BAD_PARTNER_SECRET, 'login': BAD_LOGIN_SECRET, 'password': BAD_PASSWORD_SECRET},
    )
    steps['invalid_create'] = await client.post(
        '/auth/admin/yclients-credentials',
        headers=headers,
        json={
            'title': 'Invalid credential',
            'partner_token': VALIDATION_SECRET * 300,
            'login': VALIDATION_SECRET,
            'password': VALIDATION_SECRET,
            'company_ids': [1],
        },
    )
    steps['created'] = await client.post(
        '/auth/admin/yclients-credentials',
        headers=headers,
        json={'title': 'Main credential', **good, 'company_ids': [1]},
    )
    credential_url = f"/auth/admin/yclients-credentials/{steps['created'].json()['data']['id']}"
    steps['checked'] = await client.post(f'{credential_url}/test', headers=headers)
    steps['updated'] = await client.patch(
        credential_url, headers=headers, json={'title': 'Updated credential', 'company_ids': [2], 'is_active': True}
    )
    steps['checked_after_update'] = await client.post(f'{credential_url}/test', headers=headers)
    steps['listed'] = await client.get('/auth/admin/yclients-credentials', headers=headers)
    return steps


@pytest.mark.asyncio
async def test_owner_manages_yclients_credentials_without_any_secret_in_a_response(owner_credential_flow):
    steps = owner_credential_flow

    assert steps['payload_test'].status_code == 200
    assert steps['payload_test'].json()['source_type'] == 'yclients'
    assert steps['bad_payload_test'].status_code == 400
    assert steps['missing_payload_test'].status_code == 400
    assert steps['missing_payload_test'].json()['detail'] == 'Invalid credential request'
    assert steps['unsupported_source_test'].status_code == 400
    assert steps['unsupported_source_test'].json()['detail'] == 'Unsupported credential source type'
    assert steps['invalid_create'].status_code == 422
    assert steps['invalid_create'].json()['detail'] == 'Invalid credential request'
    for refused in ('missing_payload_test', 'invalid_create'):
        for identifier in ('partner_token', 'login', 'password'):
            assert identifier not in steps[refused].text

    assert steps['created'].status_code == 200
    data = steps['created'].json()['data']
    assert data['title'] == 'Main credential'
    assert data['company_ids'] == [1]
    assert data['has_partner_token'] is True
    assert data['has_login'] is True
    assert data['has_password'] is True
    assert steps['checked'].status_code == 200
    assert steps['updated'].status_code == 200
    updated_row = next(item for item in steps['updated'].json()['data'] if item['id'] == data['id'])
    assert updated_row['title'] == 'Updated credential'
    assert updated_row['company_ids'] == [2]
    assert steps['checked_after_update'].status_code == 200
    assert steps['listed'].status_code == 200
    assert steps['listed'].json()['data'][0]['company_ids'] == [2]

    for response in steps.values():
        _assert_no_raw_secret_fields(response.json())
        for secret in ALL_SECRET_VALUES:
            assert secret not in response.text


@pytest.mark.asyncio
async def test_every_credential_action_is_audited_and_the_audit_holds_no_secret(auth_db, owner_credential_flow):
    audits = (
        await auth_db.execute(
            select(PortalAuditEvent)
            .where(PortalAuditEvent.action.in_([
                'yclients_credentials.payload_tested',
                'yclients_credentials.created',
                'yclients_credentials.tested',
                'yclients_credentials.updated',
                'yclients_credentials.listed',
            ]))
            .order_by(PortalAuditEvent.id.asc())
        )
    ).scalars().all()
    actions = [audit.action for audit in audits]

    assert 'yclients_credentials.payload_tested' in actions
    assert 'yclients_credentials.created' in actions
    assert actions.count('yclients_credentials.tested') == 2
    assert 'yclients_credentials.updated' in actions
    # A successful list is a read of masked payloads: it writes no audit row (only a refused tenant selection does).
    assert 'yclients_credentials.listed' not in actions
    metadata_text = json.dumps([audit.metadata_json for audit in audits], sort_keys=True)
    for secret in ALL_SECRET_VALUES:
        assert secret not in metadata_text


@pytest.mark.asyncio
async def test_failed_and_refused_credential_payload_tests_are_audited_by_reason(auth_db, owner_credential_flow):
    audits = (
        await auth_db.execute(
            select(PortalAuditEvent).where(PortalAuditEvent.action == 'yclients_credentials.payload_tested')
        )
    ).scalars().all()
    metadata = [audit.metadata_json for audit in audits]

    assert {'source_type': 'yclients', 'success': True} in metadata
    assert {'source_type': 'yclients', 'success': False, 'error_type': 'HTTPException'} in metadata
    assert {'source_type': 'yclients', 'success': False, 'reason': 'invalid_payload'} in metadata
    assert {'source_type': 'invalid', 'success': False, 'error_type': 'unsupported_source_type'} in metadata


@pytest.mark.asyncio
async def test_saved_yclients_credentials_test_failures_are_sanitized(auth_db, monkeypatch, client):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    monkeypatch.setenv('PORTAL_CREDENTIALS_ENCRYPTION_KEY', 'test-encryption-key')
    partner_secret = 'saved-partner-secret'
    login_secret = 'saved-login-secret'
    password_secret = 'saved-password-secret'
    token = await issue_access_token(auth_db, 1, 'owner')
    credential = new_credential(
        portal_account_id=1,
        title='Saved credential',
        partner_token=partner_secret,
        login=login_secret,
        password=password_secret,
        is_active=True,
    )
    auth_db.add(credential)
    await auth_db.commit()
    await auth_db.refresh(credential)

    class FailingYClientsAPI:
        def __init__(self, partner_token, login, password):
            self.partner_token = partner_token
            self.login = login
            self.password = password

        def authenticate(self):
            return False

    monkeypatch.setattr('data_sources.YClientsAPI', FailingYClientsAPI)

    failed = await client.post(
        f'/auth/admin/yclients-credentials/{credential.id}/test',
        headers={'Authorization': f'Bearer {token}'},
    )
    listed_after_failed = await client.get(
        '/auth/admin/yclients-credentials',
        headers={'Authorization': f'Bearer {token}'},
    )

    credential.partner_token_encrypted = 'not-a-valid-fernet-token'
    await auth_db.commit()

    corrupt = await client.post(
        f'/auth/admin/yclients-credentials/{credential.id}/test',
        headers={'Authorization': f'Bearer {token}'},
    )
    listed_after_corrupt = await client.get(
        '/auth/admin/yclients-credentials',
        headers={'Authorization': f'Bearer {token}'},
    )

    assert failed.status_code == 400
    assert failed.json()['detail'] == 'Data source authentication failed'
    assert corrupt.status_code == 500
    assert corrupt.json()['detail'] == 'Stored credentials could not be decrypted'
    failed_row = listed_after_failed.json()['data'][0]
    corrupt_row = listed_after_corrupt.json()['data'][0]
    assert failed_row['last_error'] == 'Data source authentication failed'
    assert corrupt_row['last_error'] == 'Stored credentials could not be decrypted'
    for response in (failed, listed_after_failed, corrupt, listed_after_corrupt):
        for secret in (partner_secret, login_secret, password_secret):
            assert secret not in response.text
    for response in (failed, corrupt):
        for identifier in ('partner_token', 'login', 'password'):
            assert identifier not in response.text

    audits = (
        await auth_db.execute(
            select(PortalAuditEvent)
            .where(PortalAuditEvent.action == 'yclients_credentials.tested')
            .order_by(PortalAuditEvent.id.asc())
        )
    ).scalars().all()
    assert len(audits) == 2
    assert audits[0].metadata_json == {'source_type': 'yclients', 'success': False, 'error_type': 'HTTPException'}
    assert audits[1].metadata_json['source_type'] == 'yclients'
    assert audits[1].metadata_json['success'] is False
    assert audits[1].metadata_json['error_type']
    metadata_text = json.dumps([audit.metadata_json for audit in audits], sort_keys=True)
    for secret in (partner_secret, login_secret, password_secret):
        assert secret not in metadata_text


@pytest.mark.asyncio
async def test_branch_admin_cannot_manage_yclients_credentials(auth_db, monkeypatch, client):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    token = await issue_access_token(auth_db, 3, 'branch_admin')

    listed = await client.get('/auth/admin/yclients-credentials', headers={'Authorization': f'Bearer {token}'})
    assert listed.status_code == 403


@pytest_asyncio.fixture
async def broken_credential(auth_db, monkeypatch):
    """A saved credential YClients refused: the sync skips it until somebody enters working keys."""
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    monkeypatch.setenv('PORTAL_CREDENTIALS_ENCRYPTION_KEY', 'test-encryption-key')
    credential = new_credential(
        portal_account_id=1, title='Main', partner_token='partner-1', login='login-1', password='password-1'
    )
    credential.needs_reauth = True
    credential.last_error = 'YClients authentication failed'
    credential.last_error_at = utcnow()
    auth_db.add(credential)
    await auth_db.commit()
    return credential


def _keys(credential) -> tuple[str, str, str]:
    return (
        decrypt_secret(credential.partner_token_encrypted),
        decrypt_secret(credential.login_encrypted),
        decrypt_secret(credential.password_encrypted),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(('changes', 'keys'), [
    ({'password': ' new pass '}, ('partner-1', 'login-1', ' new pass ')),
    ({'partner_token': ' partner-2 ', 'login': ' login-2 '}, ('partner-2', 'login-2', 'password-1')),
], ids=['password as typed', 'token and login trimmed'])
async def test_new_keys_replace_only_what_was_sent_and_let_the_sync_try_again(
    auth_db, broken_credential, client, changes, keys
):
    response = await client.patch(
        f'/auth/admin/yclients-credentials/{broken_credential.id}', headers=await _bearer(auth_db, 1, 'owner'),
        json=changes,
    )

    assert response.status_code == 200, response.text
    await auth_db.refresh(broken_credential)
    assert _keys(broken_credential) == keys
    assert (broken_credential.needs_reauth, broken_credential.last_error, broken_credential.last_error_at) == (
        False, None, None
    )


@pytest.mark.asyncio
async def test_renaming_a_credential_does_not_claim_its_keys_work_again(auth_db, broken_credential, client):
    response = await client.patch(
        f'/auth/admin/yclients-credentials/{broken_credential.id}', headers=await _bearer(auth_db, 1, 'owner'),
        json={'title': 'Renamed'},
    )

    assert response.status_code == 200, response.text
    await auth_db.refresh(broken_credential)
    assert broken_credential.title == 'Renamed'
    assert _keys(broken_credential) == ('partner-1', 'login-1', 'password-1')
    assert broken_credential.needs_reauth is True
    assert broken_credential.last_error == 'YClients authentication failed'
