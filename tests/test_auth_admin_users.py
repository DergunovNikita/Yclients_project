"""Portal user administration: who may create, list, change and delete whom, in which tenant and branches."""

import logging

import pytest
from sqlalchemy import func, select

from clock import utcnow
from auth_service import TOKEN_PURPOSE_RESET, create_email_token, hash_password
from conftest import issue_access_token
from models import (
    Company,
    PortalAccount,
    PortalAuditEvent,
    PortalBranch,
    PortalRefreshToken,
    PortalUser,
    PortalUserBranch,
    Staff,
)
from auth_helpers import _Api, _bearer


@pytest.mark.asyncio
async def test_platform_admin_update_clears_platform_admin_tenant(auth_db, monkeypatch, client):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    actor = PortalUser(
        id=55,
        portal_account_id=None,
        email='platform-cleaner@example.com',
        password_hash=hash_password('Platform12345!'),
        full_name='Platform Cleaner',
        role='platform_admin',
        is_active=True,
        email_verified_at=utcnow(),
        created_at=utcnow(),
    )
    dirty_admin = PortalUser(
        id=56,
        portal_account_id=1,
        email='dirty-platform@example.com',
        password_hash=hash_password('Platform12345!'),
        full_name='Dirty Platform',
        role='platform_admin',
        is_active=True,
        email_verified_at=utcnow(),
        created_at=utcnow(),
    )
    auth_db.add_all([actor, dirty_admin])
    auth_db.add(PortalUserBranch(user_id=56, company_id=1))
    await auth_db.commit()

    token = await issue_access_token(auth_db, 55, 'platform_admin')
    updated = await client.patch(
        '/auth/admin/users/56',
        headers={'Authorization': f'Bearer {token}'},
        json={'full_name': 'Clean Platform'},
    )

    assert updated.status_code == 200
    await auth_db.refresh(dirty_admin)
    assert dirty_admin.portal_account_id is None
    branch_rows = (
        await auth_db.execute(select(PortalUserBranch).where(PortalUserBranch.user_id == 56))
    ).scalars().all()
    assert branch_rows == []


@pytest.mark.asyncio
async def test_platform_admin_user_management_is_scoped_to_selected_tenant(auth_db, monkeypatch, client):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    auth_db.add(Company(id=3, external_id=3, title='Branch 3', group_id=1))
    auth_db.add(PortalAccount(id=2, label='Second tenant', created_at=utcnow()))
    auth_db.add(PortalBranch(portal_account_id=2, company_id=3))
    auth_db.add(
        PortalUser(
            id=53,
            portal_account_id=None,
            email='platform.users@example.com',
            password_hash=hash_password('Platform12345!'),
            full_name='Platform Admin',
            role='platform_admin',
            is_active=True,
            email_verified_at=utcnow(),
            created_at=utcnow(),
        )
    )
    auth_db.add(
        PortalUser(
            id=54,
            portal_account_id=2,
            email='tenant-b@example.com',
            password_hash=hash_password('TenantB12345!'),
            full_name='Tenant B',
            role='manager',
            is_active=True,
            email_verified_at=utcnow(),
            created_at=utcnow(),
        )
    )
    auth_db.add(PortalUserBranch(user_id=54, company_id=3))
    auth_db.add(Staff(id=9101, name='Tenant A Staff', email='staff-a@example.com', company_id=1, fired=0))
    auth_db.add(Staff(id=9102, name='Tenant B Staff', email='staff-b@example.com', company_id=3, fired=0))
    await auth_db.commit()

    token = await issue_access_token(auth_db, 53, 'platform_admin')
    headers = {'Authorization': f'Bearer {token}'}
    no_tenant = await client.get('/auth/admin/users', headers=headers)
    tenant_a = await client.get('/auth/admin/users', headers={**headers, 'X-Portal-Account-Id': '1'})
    tenant_b = await client.get('/auth/admin/users', headers={**headers, 'X-Portal-Account-Id': '2'})
    tenant_b_passwords = await client.get(
        '/auth/admin/initial-passwords',
        headers={**headers, 'X-Portal-Account-Id': '2'},
    )

    assert no_tenant.status_code == 400
    assert no_tenant.json()['detail'] == 'X-Portal-Account-Id is required'
    assert tenant_a.status_code == 200
    assert tenant_b.status_code == 200
    tenant_a_emails = {item['email'] for item in tenant_a.json()['data']}
    tenant_b_emails = {item['email'] for item in tenant_b.json()['data']}
    assert 'admin@example.com' in tenant_a_emails
    assert 'staff-a@example.com' in tenant_a_emails
    assert 'tenant-b@example.com' not in tenant_a_emails
    assert 'tenant-b@example.com' in tenant_b_emails
    assert 'staff-b@example.com' in tenant_b_emails
    assert 'admin@example.com' not in tenant_b_emails
    assert tenant_b_passwords.status_code == 200
    pending_invite_emails = {item['email'] for item in tenant_b_passwords.json()['data']}
    assert 'tenant-b@example.com' in pending_invite_emails
    assert 'admin@example.com' not in pending_invite_emails
    for row in tenant_b_passwords.json()['data']:
        assert row['portal_account_id'] == 2
        assert 'initial_password' not in row


@pytest.mark.asyncio
async def test_platform_admin_creates_tenant_users_in_selected_existing_tenant(auth_db, monkeypatch, client):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    platform_admin = PortalUser(
        id=53,
        portal_account_id=None,
        email='platform.create@example.com',
        password_hash=hash_password('Platform12345!'),
        full_name='Platform Admin',
        role='platform_admin',
        is_active=True,
        email_verified_at=utcnow(),
        created_at=utcnow(),
    )
    auth_db.add(platform_admin)
    await auth_db.commit()

    token = await issue_access_token(auth_db, 53, 'platform_admin')
    headers = {'Authorization': f'Bearer {token}'}
    owner = await client.post(
        '/auth/admin/users',
        headers=headers,
        json={
            'email': 'network.owner@example.com',
            'password': 'Owner12345!',
            'full_name': 'Network Owner',
            'role': 'owner',
            'portal_account_id': 1,
            'company_ids': [],
        },
    )
    manager = await client.post(
        '/auth/admin/users',
        headers=headers,
        json={
            'email': 'network.manager@example.com',
            'password': 'Manager12345!',
            'full_name': 'Network Manager',
            'role': 'manager',
            'portal_account_id': 1,
            'company_ids': [1],
        },
    )

    assert owner.status_code == 200
    assert owner.json()['data']['role'] == 'owner'
    assert owner.json()['data']['portal_account_id'] == 1
    assert owner.json()['data']['company_ids'] == [1, 2]
    assert manager.status_code == 200
    assert manager.json()['data']['role'] == 'manager'
    assert manager.json()['data']['portal_account_id'] == 1
    assert manager.json()['data']['company_ids'] == [1]

    account_ids = (await auth_db.execute(select(PortalAccount.id).order_by(PortalAccount.id))).scalars().all()
    assert account_ids == [1]


@pytest.mark.asyncio
async def test_owner_creates_manager(auth_db, monkeypatch, client):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    token = await issue_access_token(auth_db, 1, 'owner')

    created = await client.post(
        '/auth/admin/users',
        headers={'Authorization': f'Bearer {token}'},
        json={
            'email': 'newmanager@example.com',
            'password': 'Manager12345!',
            'full_name': 'New Manager',
            'role': 'manager',
            'company_ids': [1],
        },
    )
    assert created.status_code == 200
    data = created.json()['data']
    assert data['email'] == 'newmanager@example.com'
    assert data['role'] == 'manager'
    assert data['company_ids'] == [1]
    assert data['email_verified'] is True


@pytest.mark.asyncio
async def test_owner_can_assign_multiple_branches_to_manager_and_branch_admin(auth_db, monkeypatch, client):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    token = await issue_access_token(auth_db, 1, 'owner')

    manager = await client.post(
        '/auth/admin/users',
        headers={'Authorization': f'Bearer {token}'},
        json={
            'email': 'multibranch.manager@example.com',
            'password': 'Manager12345!',
            'full_name': 'Multi Branch Manager',
            'role': 'manager',
            'company_ids': [1, 2],
        },
    )
    viewer = await client.post(
        '/auth/admin/users',
        headers={'Authorization': f'Bearer {token}'},
        json={
            'email': 'multibranch.branch-admin@example.com',
            'password': 'Viewer12345!',
            'full_name': 'Multi Branch Admin',
            'role': 'branch_admin',
            'company_ids': [1, 2],
        },
    )
    updated = await client.patch(
        '/auth/admin/users/2',
        headers={'Authorization': f'Bearer {token}'},
        json={'company_ids': [1, 2]},
    )

    assert manager.status_code == 200
    assert manager.json()['data']['company_ids'] == [1, 2]
    assert viewer.status_code == 200
    assert viewer.json()['data']['company_ids'] == [1, 2]
    assert updated.status_code == 200
    assert updated.json()['data']['company_ids'] == [1, 2]


@pytest.mark.asyncio
async def test_owner_updates_user_email_login(auth_db, monkeypatch, client):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    token = await issue_access_token(auth_db, 1, 'owner')

    updated = await client.patch(
        '/auth/admin/users/2',
        headers={'Authorization': f'Bearer {token}'},
        json={'email': 'New.Manager@Example.COM', 'full_name': 'Manager Renamed'},
    )
    assert updated.status_code == 200
    assert updated.json()['data']['email'] == 'new.manager@example.com'
    assert updated.json()['data']['email_verified'] is True

    old_login = await client.post(
        '/auth/login',
        json={'email': 'manager@example.com', 'password': 'Manager12345!'},
    )
    assert old_login.status_code == 401

    new_login = await client.post(
        '/auth/login',
        json={'email': 'new.manager@example.com', 'password': 'Manager12345!'},
    )
    assert new_login.status_code == 200


@pytest.mark.asyncio
async def test_a_changed_sign_in_address_is_audited_without_the_address(auth_db, monkeypatch, client):
    """Whoever changes the address receives the reset link, so the change has to leave a trace."""
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    headers = {'Authorization': f"Bearer {await issue_access_token(auth_db, 1, 'owner')}"}

    async def audited(**changes) -> dict:
        response = await client.patch('/auth/admin/users/2', headers=headers, json=changes)
        assert response.status_code == 200, response.text
        return await auth_db.scalar(
            select(PortalAuditEvent.metadata_json).where(PortalAuditEvent.action == 'portal_user.updated')
            .order_by(PortalAuditEvent.id.desc()).limit(1)
        )

    # The same address in another case is not a change.
    assert 'email_changed' not in await audited(email='Manager@Example.com')
    changed = await audited(email='new.manager@example.com')
    assert changed['email_changed'] is True
    assert '@' not in str(changed)
    assert 'email_changed' not in await audited(full_name='Renamed')


@pytest.mark.asyncio
async def test_owner_update_user_email_rejects_duplicate(auth_db, monkeypatch, client):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    token = await issue_access_token(auth_db, 1, 'owner')

    updated = await client.patch(
        '/auth/admin/users/2',
        headers={'Authorization': f'Bearer {token}'},
        json={'email': 'branch@example.com'},
    )
    assert updated.status_code == 409


@pytest.mark.asyncio
async def test_an_emptied_name_is_cleared_and_an_absent_one_is_kept(auth_db, monkeypatch, client):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    headers = {'Authorization': f'Bearer {await issue_access_token(auth_db, 1, "owner")}'}

    named = await client.patch('/auth/admin/users/2', headers=headers, json={'full_name': 'Typed By Mistake'})
    untouched = await client.patch('/auth/admin/users/2', headers=headers, json={'is_active': True})
    cleared = await client.patch('/auth/admin/users/2', headers=headers, json={'full_name': ''})

    assert named.status_code == untouched.status_code == cleared.status_code == 200
    assert untouched.json()['data']['full_name'] == 'Typed By Mistake'
    assert cleared.json()['data']['full_name'] is None


@pytest.mark.asyncio
async def test_branch_admin_creates_manager_in_own_branch(auth_db, monkeypatch, client):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    token = await issue_access_token(auth_db, 3, 'branch_admin')

    created = await client.post(
        '/auth/admin/users',
        headers={'Authorization': f'Bearer {token}'},
        json={
            'email': 'viewer@example.com',
            'password': 'Viewer12345!',
            'role': 'manager',
            'company_ids': [1],
        },
    )
    assert created.status_code == 200
    assert created.json()['data']['role'] == 'manager'


@pytest.mark.asyncio
async def test_branch_admin_cannot_create_peer_role(auth_db, monkeypatch, client):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    token = await issue_access_token(auth_db, 3, 'branch_admin')

    created = await client.post(
        '/auth/admin/users',
        headers={'Authorization': f'Bearer {token}'},
        json={
            'email': 'peer@example.com',
            'password': 'Branch12345!',
            'role': 'branch_admin',
            'company_ids': [1],
        },
    )
    assert created.status_code == 403


@pytest.mark.asyncio
async def test_branch_admin_cannot_create_user_in_foreign_branch(auth_db, monkeypatch, client):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    token = await issue_access_token(auth_db, 3, 'branch_admin')

    created = await client.post(
        '/auth/admin/users',
        headers={'Authorization': f'Bearer {token}'},
        json={
            'email': 'foreign@example.com',
            'password': 'Viewer12345!',
            'role': 'manager',
            'company_ids': [2],
        },
    )
    assert created.status_code == 403


@pytest.mark.asyncio
async def test_owner_lists_same_rank_and_lower(auth_db, monkeypatch, client):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    token = await issue_access_token(auth_db, 1, 'owner')

    payload = await client.get('/auth/admin/users', headers={'Authorization': f'Bearer {token}'})
    assert payload.status_code == 200
    data = payload.json()['data']
    emails = {item['email'] for item in data}
    assert 'admin@example.com' in emails
    assert 'manager@example.com' in emails
    assert 'branch@example.com' in emails


@pytest.mark.asyncio
async def test_manager_cannot_create_or_update_users(auth_db, monkeypatch, client):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    token = await issue_access_token(auth_db, 2, 'manager')

    created = await client.post(
        '/auth/admin/users',
        headers={'Authorization': f'Bearer {token}'},
        json={
            'email': 'blocked@example.com',
            'password': 'Viewer12345!',
            'role': 'barber',
            'company_ids': [1],
        },
    )
    assert created.status_code == 403

    updated = await client.patch(
        '/auth/admin/users/3',
        headers={'Authorization': f'Bearer {token}'},
        json={'full_name': 'Blocked Update'},
    )
    assert updated.status_code == 403

    listed = await client.get('/auth/admin/users', headers={'Authorization': f'Bearer {token}'})
    assert listed.status_code == 403


@pytest.mark.asyncio
async def test_owner_deletes_manager(auth_db, monkeypatch, client):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    token = await issue_access_token(auth_db, 1, 'owner')

    deleted = await client.delete('/auth/admin/users/2', headers={'Authorization': f'Bearer {token}'})
    assert deleted.status_code == 200
    listed = await client.get('/auth/admin/users', headers={'Authorization': f'Bearer {token}'})
    emails = [item['email'] for item in listed.json()['data']]
    assert 'manager@example.com' not in emails


@pytest.mark.asyncio
async def test_cross_tenant_update_and_delete_match_not_found_response(auth_db, monkeypatch, client):
    """A cross-tenant id must be indistinguishable from one that does not exist at all.

    Before the fix, admin_update_user/admin_delete_user returned a distinguishable 403 ("Cannot
    manage/delete user from another tenant") for a row that exists in another tenant, but a 404
    ("User not found") for a genuinely missing id. That difference is an id-enumeration oracle:
    any owner/branch_admin could binary-search the whole PortalUser table across every tenant.
    `_load_credential`/`_load_manageable_staff` already return 404 uniformly for both cases —
    these two endpoints must match that convention.
    """
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    auth_db.add(Company(id=3, external_id=3, title='Branch 3', group_id=1))
    auth_db.add(PortalAccount(id=2, label='Second tenant', created_at=utcnow()))
    auth_db.add(PortalBranch(portal_account_id=2, company_id=3))
    auth_db.add(
        PortalUser(
            id=70,
            portal_account_id=2,
            email='tenant-b-target@example.com',
            password_hash=hash_password('TenantBTarget123!'),
            full_name='Tenant B Target',
            role='manager',
            is_active=True,
            email_verified_at=utcnow(),
            created_at=utcnow(),
        )
    )
    await auth_db.commit()

    token = await issue_access_token(auth_db, 1, 'owner')

    headers = {'Authorization': f'Bearer {token}'}
    missing_patch = await client.patch(
        '/auth/admin/users/999999', headers=headers, json={'full_name': 'Nobody'}
    )
    cross_tenant_patch = await client.patch(
        '/auth/admin/users/70', headers=headers, json={'full_name': 'Hijacked'}
    )
    missing_delete = await client.delete('/auth/admin/users/999998', headers=headers)
    cross_tenant_delete = await client.delete('/auth/admin/users/70', headers=headers)

    assert missing_patch.status_code == 404
    assert cross_tenant_patch.status_code == 404
    assert cross_tenant_patch.json() == missing_patch.json()

    assert missing_delete.status_code == 404
    assert cross_tenant_delete.status_code == 404
    assert cross_tenant_delete.json() == missing_delete.json()


@pytest.mark.asyncio
async def test_created_manager_is_mirrored_but_hidden_from_dashboard_staff(auth_db, monkeypatch, client):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    token = await issue_access_token(auth_db, 1, 'owner')

    created = await client.post(
        '/auth/admin/users',
        headers={'Authorization': f'Bearer {token}'},
        json={
            'email': 'worker@example.com',
            'password': 'Worker12345!',
            'full_name': 'Worker One',
            'role': 'manager',
            'company_ids': [1],
        },
    )
    assert created.status_code == 200
    staff = await client.get('/dashboard/staff', headers={'Authorization': f'Bearer {token}'})
    assert staff.status_code == 200
    names = [row['name'] for row in staff.json()['data']]
    # The mirror row exists (the account is tied to a chair for the portal) but the selectors do not offer it.
    assert 'Worker One' not in names
    assert await auth_db.scalar(select(func.count()).select_from(Staff).where(Staff.name == 'Worker One')) == 1


@pytest.mark.asyncio
async def test_only_active_users_below_the_tenant_owner_get_a_staff_mirror_row(auth_db, monkeypatch, client):
    """An owner on the staff selector would be offered as a chair; a deactivated account must stop being one."""
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    auth_db.add(
        PortalUser(
            id=53, portal_account_id=None, email='platform.mirror@example.com',
            password_hash=hash_password('Platform12345!'), full_name='Platform Admin', role='platform_admin',
            is_active=True, email_verified_at=utcnow(), created_at=utcnow(),
        )
    )
    await auth_db.commit()
    headers = {'Authorization': f'Bearer {await issue_access_token(auth_db, 53, "platform_admin")}'}

    async def create(email, role):
        response = await client.post(
            '/auth/admin/users',
            headers=headers,
            json={
                'email': email, 'password': 'Passw0rd!xyz', 'full_name': email, 'role': role,
                'portal_account_id': 1, 'company_ids': [] if role == 'owner' else [1],
            },
        )
        assert response.status_code == 200, response.text
        return response.json()['data']['id']

    async def live_mirror_rows(user_id):
        auth_db.expire_all()
        return await auth_db.scalar(
            select(func.count()).select_from(Staff).where(Staff.portal_user_id == user_id, Staff.fired == 0)
        )

    owner_id = await create('mirror.owner@example.com', 'owner')
    branch_admin_id = await create('mirror.branch-admin@example.com', 'branch_admin')

    assert await live_mirror_rows(owner_id) == 0
    assert await live_mirror_rows(branch_admin_id) == 1

    disabled = await client.patch(f'/auth/admin/users/{branch_admin_id}', headers=headers, json={'is_active': False})

    assert disabled.status_code == 200, disabled.text
    assert await live_mirror_rows(branch_admin_id) == 0


def test_access_context_money_metric_helpers():
    from auth_scope import (
        AccessContext,
        can_view_financials,
        can_view_money_metric,
        hidden_money_codes,
    )

    api_ctx = AccessContext.api_key()
    assert can_view_financials(api_ctx) is True
    assert hidden_money_codes(api_ctx) == frozenset()

    # A manager gets the average check by default, but never the branch revenue — and
    # `can_view_financials` asks about revenue, so it stays False.
    manager = AccessContext.from_user(1, 'manager', 1, [1])
    assert manager.money_metrics == frozenset({'avg_check'})
    assert can_view_financials(manager) is False
    # Only codes that own keys of the Overview / Plan-fact / ratings payloads count: `yandex_pay` has none.
    assert hidden_money_codes(manager) == frozenset({'revenue', 'cosmo_sum'})

    barber = AccessContext.from_user(4, 'barber', 1, [1])
    admin = AccessContext.from_user(5, 'admin', 1, [1])
    assert barber.money_metrics == frozenset()
    # Equal rank, different sight: an administrator reads the branch and so sees cosmetics money; a barber sees none.
    assert admin.money_metrics == frozenset({'cosmo_sum'})

    every_money_metric = frozenset({'revenue', 'avg_check', 'cosmo_sum', 'yandex_pay'})
    branch_admin = AccessContext.from_user(2, 'branch_admin', 1, [1])
    assert branch_admin.money_metrics == every_money_metric
    assert can_view_financials(branch_admin) is True
    owner = AccessContext.from_user(1, 'owner', 1, [1])
    platform_admin = AccessContext.from_user(6, 'platform_admin', None, [])
    assert owner.money_metrics == every_money_metric
    assert platform_admin.money_metrics == every_money_metric
    assert can_view_financials(owner) is True
    assert can_view_financials(platform_admin) is True

    partial = AccessContext.from_user(3, 'manager', 1, [1], money_metrics=frozenset({'avg_check'}))
    assert can_view_money_metric(partial, 'avg_check') is True
    assert can_view_money_metric(partial, 'revenue') is False
    assert can_view_financials(partial) is False
    assert hidden_money_codes(partial) == frozenset({'revenue', 'cosmo_sum'})


async def _create_then_relabel(client, token: str, email: str, role: str) -> dict:
    """A portal-only admin/barber: create-user refuses the pair now, but older accounts got there by a role edit."""
    headers = {'Authorization': f'Bearer {token}'}
    created = await client.post(
        '/auth/admin/users',
        headers=headers,
        json={'email': email, 'password': 'PairTest12345!', 'full_name': email, 'role': 'manager', 'company_ids': [1]},
    )
    assert created.status_code == 200, created.text
    user_id = created.json()['data']['id']
    relabeled = await client.patch(f'/auth/admin/users/{user_id}', headers=headers, json={'role': role})
    assert relabeled.status_code == 200, relabeled.text
    return relabeled.json()['data']


@pytest.mark.asyncio
async def test_create_user_refuses_barber_and_administrator(auth_db, monkeypatch, client):
    """Made here they would get an empty mirror staff row and read zeros; they come from their YClients row."""
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    token = await issue_access_token(auth_db, 1, 'owner')

    statuses = [
        (
            await client.post(
                '/auth/admin/users',
                headers={'Authorization': f'Bearer {token}'},
                json={'email': f'{role}.refused@example.com', 'role': role, 'company_ids': [1]},
            )
        ).status_code
        for role in ('admin', 'barber')
    ]

    assert statuses == [400, 400]
    refused = await auth_db.execute(select(PortalUser).where(PortalUser.email.like('%.refused@example.com')))
    assert refused.scalars().all() == []


@pytest.mark.asyncio
async def test_admin_and_barber_are_one_rank_under_two_names(auth_db, monkeypatch, client):
    """Two labels, one level of access: the picker names the job, it does not grant anything."""
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    token = await issue_access_token(auth_db, 1, 'owner')

    created = {}
    for role in ('admin', 'barber'):
        created[role] = await _create_then_relabel(client, token, f'{role}.pair@example.com', role)

    # The rank tie is what makes the pair equal, so nothing about the name `admin` may
    # read as an administrator: the gates are membership in USER_ADMIN_ROLES, not a string.
    admin_headers = {
        'Authorization': f'Bearer {await issue_access_token(auth_db, created["admin"]["id"], "admin")}'
    }
    barber_headers = {
        'Authorization': f'Bearer {await issue_access_token(auth_db, created["barber"]["id"], "barber")}'
    }
    # A tie in rank: neither of the pair can create the other.
    creations = []
    for headers, role in ((admin_headers, 'barber'), (barber_headers, 'admin')):
        response = await client.post(
            '/auth/admin/users',
            headers=headers,
            json={
                'email': f'{role}.child@example.com',
                'password': 'PairTest12345!',
                'full_name': f'Child {role}',
                'role': role,
                'company_ids': [1],
            },
        )
        creations.append(response.status_code)
    visibility = await client.get('/dashboard/metric-visibility', headers={'Authorization': f'Bearer {token}'})
    refusals = {
        '/auth/admin/users': (await client.get('/auth/admin/users', headers=admin_headers)).status_code,
        '/auth/admin/meta': (await client.get('/auth/admin/meta', headers=admin_headers)).status_code,
        '/dashboard/plan/settings': (
            await client.get(
                '/dashboard/plan/settings',
                params={'month': '2025-01', 'company_id': 1},
                headers=admin_headers,
            )
        ).status_code,
    }

    assert creations == [403, 403]
    assert visibility.status_code == 200
    default_money = visibility.json()['data']['roles']
    assert default_money['barber'] == [] and default_money['admin'] == ['cosmo_sum']
    assert created['admin']['company_ids'] == created['barber']['company_ids'] == [1]
    # Both appear in the «Работник» filter; only the label they carry differs.
    positions = {
        row.position: row.portal_user_id
        for row in (
            await auth_db.execute(
                select(Staff).where(Staff.portal_user_id.in_([created['admin']['id'], created['barber']['id']]))
            )
        ).scalars().all()
    }
    assert set(positions) == {'admin', 'barber'}
    assert refusals == {
        '/auth/admin/users': 403,
        '/auth/admin/meta': 403,
        '/dashboard/plan/settings': 403,
    }


@pytest.mark.asyncio
async def test_the_label_is_what_opens_the_manual_fact_tabs(auth_db, monkeypatch, client):
    """The pair's only asymmetry, end to end.

    The role lands in `staff.position` (portal_staff_sync), `normalize_staff_category` reads
    `admin` as administrator, and that is what `manual_fact_scope` answers from. The chain runs
    through three modules and none of them mentions the other two, so it is exactly the kind of
    rule a readability cleanup — "write a human label into `position`" — breaks in silence.
    """
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    owner_token = await issue_access_token(auth_db, 1, 'owner')

    scopes = {}
    for role in ('admin', 'barber'):
        user_id = (await _create_then_relabel(client, owner_token, f'{role}.tabs@example.com', role))['id']
        me = await client.get(
            '/auth/me',
            headers={'Authorization': f'Bearer {await issue_access_token(auth_db, user_id, role)}'},
        )
        assert me.status_code == 200
        scopes[role] = me.json()['data']['manual_fact_scope']

    # Same rank, same gates, same money — and still only one of them may enter reviews / OPZ.
    assert scopes == {'admin': 'self', 'barber': 'none'}


@pytest.mark.asyncio
async def test_portal_staff_sync_keeps_yclients_row_of_out_of_scope_branch(auth_db):
    """Branch scoping must not fire the CRM record the portal account was made from."""
    from portal_staff_sync import sync_portal_user_staff

    user = PortalUser(
        id=9101,
        portal_account_id=1,
        email='worker9101@example.com',
        password_hash=hash_password('Worker12345!'),
        full_name='Worker',
        role='manager',
        is_active=True,
        email_verified_at=utcnow(),
        created_at=utcnow(),
    )
    auth_db.add(user)
    auth_db.add_all([
        # CRM record the account was provisioned from: staff id == portal user id.
        Staff(id=9101, name='Worker', position='Администратор', company_id=1,
              fired=0, bookable=True, portal_user_id=9101, external_id=9101),
        # Mirror row created by the portal for a branch that is being dropped.
        Staff(id=9102, name='Worker', position='manager', company_id=2,
              fired=0, bookable=True, portal_user_id=9101, source_type='portal'),
    ])
    await auth_db.commit()

    await sync_portal_user_staff(auth_db, user, [])
    await auth_db.commit()

    rows = (
        await auth_db.execute(select(Staff).where(Staff.portal_user_id == 9101).order_by(Staff.id))
    ).scalars().all()
    assert [(row.id, row.fired) for row in rows] == [(9101, 0), (9102, 1)]


@pytest.mark.asyncio
async def test_a_mirror_row_whose_id_collides_with_its_user_is_still_portal_owned(auth_db):
    """Mirror rows and portal user ids share one number space; only `source_type` tells the mirror from the CRM row."""
    from portal_staff_sync import detach_portal_user_staff, sync_portal_user_staff

    user = PortalUser(
        id=9111,
        portal_account_id=1,
        email='worker9111@example.com',
        password_hash=hash_password('Worker12345!'),
        full_name='Worker',
        role='manager',
        is_active=True,
        email_verified_at=utcnow(),
        created_at=utcnow(),
    )
    auth_db.add(user)
    # Fresh mirror row that took max(id)+1 and landed on its own user's id.
    auth_db.add(Staff(id=9111, name='Worker', position='manager', company_id=1, fired=0, bookable=True,
                      portal_user_id=9111, source_type='portal'))
    await auth_db.commit()

    user.role = 'branch_admin'
    assert await sync_portal_user_staff(auth_db, user, [1]) is True
    await auth_db.commit()
    assert await auth_db.scalar(select(Staff.position).where(Staff.id == 9111)) == 'branch_admin'

    user.is_active = False
    assert await sync_portal_user_staff(auth_db, user, [1]) is True
    await auth_db.commit()
    auth_db.expire_all()
    assert await auth_db.scalar(select(Staff.fired).where(Staff.id == 9111)) == 1

    await detach_portal_user_staff(auth_db, 9111)
    await auth_db.commit()
    auth_db.expire_all()
    # Fired, not unlinked: the row is the portal's own, not a CRM record to release.
    assert tuple((await auth_db.execute(select(Staff.portal_user_id, Staff.fired).where(Staff.id == 9111))).one()) == (
        9111, 1
    )


@pytest.mark.asyncio
async def test_unonboarded_owner_sees_no_users_from_other_tenants(auth_db, monkeypatch, client):
    """`portal_account_id IS NULL` must not become a shared bucket for every fresh owner.

    An owner who registered but has not onboarded yet has `portal_account_id = None`. A tenant
    filter pushed into SQL as a plain `== active_portal_account_id` would compile to `IS NULL`
    for this actor and match every other not-yet-onboarded owner across every tenant — the leak
    this test pins closed for both admin listing endpoints.
    """
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    auth_db.add(
        PortalUser(
            id=55,
            portal_account_id=None,
            email='fresh.owner@example.com',
            password_hash=hash_password('Fresh12345!'),
            full_name='Fresh Owner',
            role='owner',
            is_active=True,
            email_verified_at=utcnow(),
            created_at=utcnow(),
        )
    )
    auth_db.add(
        PortalUser(
            id=56,
            portal_account_id=None,
            email='other.fresh.owner@example.com',
            password_hash=hash_password('OtherFresh12345!'),
            full_name='Other Fresh Owner',
            role='owner',
            is_active=True,
            email_verified_at=utcnow(),
            created_at=utcnow(),
        )
    )
    await auth_db.commit()

    token = await issue_access_token(auth_db, 55, 'owner')
    headers = {'Authorization': f'Bearer {token}'}
    users = await client.get('/auth/admin/users', headers=headers)
    passwords = await client.get('/auth/admin/initial-passwords', headers=headers)

    assert users.status_code == 200
    assert users.json()['data'] == []
    assert passwords.status_code == 200
    assert passwords.json()['data'] == []


@pytest.mark.asyncio
async def test_admin_list_users_staff_repair_is_scoped_to_its_own_tenant(auth_db, monkeypatch, client):
    """The Staff mirror-row repair on GET /admin/users must not reach across tenants.

    `provision_staff_account` can assign a staff member to multiple branches without syncing
    the synthetic Staff mirror rows itself (see portal_account_provision.py); today that drift
    is repaired by GET /admin/users. Scoping the repair to the caller's own tenant must not
    strand tenant B's drift unrepaired forever — it stays reachable the next time tenant B's
    own admin opens tenant B's own Users page.
    """
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    auth_db.add(Company(id=3, external_id=3, title='Branch 3', group_id=1))
    auth_db.add(PortalAccount(id=2, label='Second tenant', created_at=utcnow()))
    auth_db.add(PortalBranch(portal_account_id=2, company_id=3))
    auth_db.add(
        PortalUser(
            id=60,
            portal_account_id=2,
            email='tenant-b-owner@example.com',
            password_hash=hash_password('TenantBOwner12345!'),
            full_name='Tenant B Owner',
            role='owner',
            is_active=True,
            email_verified_at=utcnow(),
            created_at=utcnow(),
        )
    )
    auth_db.add(
        PortalUser(
            id=62,
            portal_account_id=2,
            email='tenant-b-manager@example.com',
            password_hash=hash_password('TenantBManager12345!'),
            full_name='Tenant B Manager',
            role='manager',
            is_active=True,
            email_verified_at=utcnow(),
            created_at=utcnow(),
        )
    )
    # No Staff row yet — the drift `provision_staff_account` leaves behind for a
    # multi-branch assignment, waiting on the next sync to create the mirror row.
    auth_db.add(PortalUserBranch(user_id=62, company_id=3))
    await auth_db.commit()

    tenant_a_token = await issue_access_token(auth_db, 1, 'owner')
    tenant_b_token = await issue_access_token(auth_db, 60, 'owner')
    from_tenant_a = await client.get(
        '/auth/admin/users',
        headers={'Authorization': f'Bearer {tenant_a_token}'},
    )
    repaired_by_a = await auth_db.scalar(
        select(func.count()).select_from(Staff).where(Staff.portal_user_id == 62)
    )

    from_tenant_b = await client.get(
        '/auth/admin/users',
        headers={'Authorization': f'Bearer {tenant_b_token}'},
    )

    assert from_tenant_a.status_code == 200
    # Tenant A's admin opening their own page must not write tenant B's Staff mirror row.
    assert repaired_by_a == 0

    assert from_tenant_b.status_code == 200
    repaired_row = (
        await auth_db.execute(select(Staff).where(Staff.portal_user_id == 62))
    ).scalar_one()
    # Tenant B's own admin opening their own page still repairs tenant B's own drift.
    assert repaired_row.company_id == 3
    assert repaired_row.fired == 0


@pytest.mark.asyncio
async def test_the_user_list_names_in_the_log_the_accounts_it_had_to_repair(auth_db, monkeypatch, client, caplog):
    """A repair on this GET means some path left an account without its staff rows; the line is how it is found."""
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    # The `yclients` logger does not propagate to root (see api.py), so caplog needs it to for this test.
    monkeypatch.setattr(logging.getLogger('yclients'), 'propagate', True)
    without_rows = set((await auth_db.execute(
        select(PortalUserBranch.user_id).where(
            PortalUserBranch.user_id.not_in(select(Staff.portal_user_id).where(Staff.portal_user_id.is_not(None)))
        )
    )).scalars())
    assert without_rows  # the fixture's manager and branch admin have branches and no staff row yet
    # A YClients row tied to an account, not open for booking: the hourly sync writes that flag from the CRM, so
    # "repairing" it here would write, commit and report it after every sync.
    auth_db.add(PortalUser(
        id=70, portal_account_id=1, email='linked.barber@example.com', password_hash='x', full_name='Linked',
        role='barber', is_active=True, email_verified_at=utcnow(), created_at=utcnow(),
    ))
    auth_db.add(PortalUserBranch(user_id=70, company_id=1))
    auth_db.add(Staff(id=9300, name='Linked', position='Барбер', company_id=1, fired=0, bookable=False,
                      portal_user_id=70, external_id=9300))
    await auth_db.commit()
    headers = {'Authorization': f'Bearer {await issue_access_token(auth_db, 1, "owner")}'}

    def repairs():
        return [
            record.args for record in caplog.records
            if record.name == 'yclients.auth' and record.levelno == logging.INFO
        ]

    with caplog.at_level(logging.INFO, logger='yclients.auth'):
        assert (await client.get('/auth/admin/users', headers=headers)).status_code == 200
        first = repairs()
        caplog.clear()
        assert (await client.get('/auth/admin/users', headers=headers)).status_code == 200
        second = repairs()

    assert [(account_id, set(user_ids)) for account_id, user_ids in first] == [(1, without_rows)]
    assert (await auth_db.get(Staff, 9300)).bookable is False
    # Nothing left to repair: a quiet log is the evidence that no path forgets the rows.
    assert second == []


# ---------- AUTH-2: peers are managed only inside the actor's own branches ----------

def test_can_manage_peer_only_when_every_peer_branch_is_the_actors():
    from auth_hierarchy import can_list_user, can_manage_user

    # Overlap alone still lists the peer ...
    assert can_list_user('branch_admin', [1, 2], 'branch_admin', [2, 3]) is True
    # ... but a peer with a branch the actor does not hold cannot be changed or deleted.
    assert can_manage_user('branch_admin', [1, 2], 'branch_admin', [2, 3]) is False
    assert can_manage_user('branch_admin', [1, 2], 'branch_admin', [2]) is True
    assert can_manage_user('branch_admin', [1, 2], 'manager', [3]) is False
    assert can_manage_user('branch_admin', [1, 2], 'manager', [1]) is True
    assert can_manage_user('owner', [1], 'owner', [2]) is True
    assert can_manage_user('platform_admin', [], 'platform_admin', []) is True
    assert can_manage_user('manager', [1], 'manager', [1]) is False


@pytest.mark.asyncio
async def test_branch_admin_cannot_take_over_a_peer_with_extra_branches(auth_db, monkeypatch):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    auth_db.add(
        PortalUser(
            id=30,
            portal_account_id=1,
            email='peer@example.com',
            password_hash=hash_password('Peer12345!'),
            full_name='Peer',
            role='branch_admin',
            is_active=True,
            email_verified_at=utcnow(),
            created_at=utcnow(),
        )
    )
    auth_db.add_all([PortalUserBranch(user_id=30, company_id=1), PortalUserBranch(user_id=30, company_id=2)])
    await auth_db.commit()
    headers = await _bearer(auth_db, 3, 'branch_admin')  # holds branch 1 only

    async with _Api(auth_db) as client:
        listed = await client.get('/auth/admin/users', headers=headers)
        patched = await client.patch('/auth/admin/users/30', headers=headers, json={'email': 'attacker@example.com'})
        deleted = await client.delete('/auth/admin/users/30', headers=headers)

    peer_row = next(item for item in listed.json()['data'] if item['id'] == 30)
    assert peer_row['manageable'] is False
    assert patched.status_code == 403
    assert deleted.status_code == 403
    assert await auth_db.scalar(select(PortalUser.email).where(PortalUser.id == 30)) == 'peer@example.com'


@pytest.mark.asyncio
async def test_platform_admin_cannot_attach_another_tenants_branch_to_a_user(two_tenants, monkeypatch):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    headers = await _bearer(two_tenants, 53, 'platform_admin')
    async with _Api(two_tenants) as client:
        foreign = await client.patch('/auth/admin/users/2', headers=headers, json={'company_ids': [3]})
        mixed = await client.patch('/auth/admin/users/2', headers=headers, json={'company_ids': [1, 3]})
        own = await client.patch('/auth/admin/users/2', headers=headers, json={'company_ids': [2]})

    assert foreign.status_code == 403
    assert mixed.status_code == 403
    assert own.status_code == 200
    rows = (
        await two_tenants.execute(select(PortalUserBranch.company_id).where(PortalUserBranch.user_id == 2))
    ).scalars()
    assert sorted(rows) == [2]


@pytest.mark.asyncio
async def test_owner_cannot_attach_a_branch_outside_the_tenant_on_update(two_tenants, monkeypatch):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    async with _Api(two_tenants) as client:
        response = await client.patch(
            '/auth/admin/users/2', headers=await _bearer(two_tenants, 1, 'owner'), json={'company_ids': [3]}
        )

    assert response.status_code == 403


# ---------- AUTH-20: bounds ----------

@pytest.mark.asyncio
async def test_admin_update_rejects_oversized_inputs_with_422(auth_db, monkeypatch):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    async with _Api(auth_db) as client:
        long_name = await client.patch(
            '/auth/admin/users/2', headers=await _bearer(auth_db, 1, 'owner'), json={'full_name': 'x' * 10_000}
        )
        many_ids = await client.patch(
            '/auth/admin/users/2',
            headers=await _bearer(auth_db, 1, 'owner'),
            json={'company_ids': list(range(1, 5_001))},
        )

    assert long_name.status_code == 422
    assert many_ids.status_code == 422


# ---------- Admin lifecycle: deleting, demoting and re-addressing users ----------

@pytest.mark.asyncio
async def test_demoting_an_owner_needs_explicit_branches(two_tenants, monkeypatch):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    headers = await _bearer(two_tenants, 53, 'platform_admin')
    async with _Api(two_tenants) as client:
        bare = await client.patch('/auth/admin/users/1', headers=headers, json={'role': 'manager'})
        assert (await two_tenants.scalar(select(PortalUser.role).where(PortalUser.id == 1))) == 'owner'
        with_branches = await client.patch(
            '/auth/admin/users/1', headers=headers, json={'role': 'manager', 'company_ids': [1]}
        )

    assert bare.status_code == 400
    assert with_branches.status_code == 200
    assert await two_tenants.scalar(select(PortalUserBranch.company_id).where(PortalUserBranch.user_id == 1)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('change', [{'email': 'new.manager@example.com'}, {'is_active': False}])
async def test_changing_a_users_address_or_disabling_them_ends_their_sessions(auth_db, monkeypatch, change):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    old_token = await issue_access_token(auth_db, 2, 'manager')
    reset_token = await create_email_token(auth_db, 2, TOKEN_PURPOSE_RESET)
    async with _Api(auth_db) as client:
        assert (await client.get('/auth/me', headers={'Authorization': f'Bearer {old_token}'})).status_code == 200
        patched = await client.patch('/auth/admin/users/2', headers=await _bearer(auth_db, 1, 'owner'), json=change)
        after = await client.get('/auth/me', headers={'Authorization': f'Bearer {old_token}'})

    assert patched.status_code == 200
    assert after.status_code == 401
    assert await auth_db.scalar(select(PortalRefreshToken.id).where(PortalRefreshToken.user_id == 2)) is None
    if 'email' in change:
        from auth_service import consume_email_token
        assert await consume_email_token(auth_db, reset_token, TOKEN_PURPOSE_RESET) is None


@pytest.mark.asyncio
async def test_a_role_or_branch_change_keeps_the_users_sessions(auth_db, monkeypatch):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    token = await issue_access_token(auth_db, 2, 'manager')
    async with _Api(auth_db) as client:
        patched = await client.patch(
            '/auth/admin/users/2', headers=await _bearer(auth_db, 1, 'owner'), json={'company_ids': [1, 2]}
        )
        after = await client.get('/auth/me', headers={'Authorization': f'Bearer {token}'})

    assert patched.status_code == 200
    assert after.status_code == 200


@pytest.mark.asyncio
async def test_the_user_list_names_the_live_staff_row_of_a_user_with_several(auth_db, monkeypatch):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    auth_db.add_all([
        Staff(id=9400, name='Left', position='master', company_id=1, fired=1, portal_user_id=2),
        Staff(id=9600, name='Second branch', position='master', company_id=2, fired=0, portal_user_id=2),
        Staff(id=9500, name='First branch', position='master', company_id=1, fired=0, portal_user_id=2),
    ])
    await auth_db.commit()

    async with _Api(auth_db) as client:
        listed = await client.get('/auth/admin/users', headers=await _bearer(auth_db, 1, 'owner'))

    assert listed.status_code == 200
    manager = next(row for row in listed.json()['data'] if row.get('is_portal_user') and row['id'] == 2)
    assert manager['staff_id'] == 9500


OWN_ACCOUNT_HERE = 'Cannot manage your own account here'
# Every route that changes one portal account: the checks run in one order and a refusal changes nothing.
TARGET_USER_ROUTES = [
    ('PATCH', '/auth/admin/users/{id}', {'full_name': 'Renamed'}, OWN_ACCOUNT_HERE),
    ('DELETE', '/auth/admin/users/{id}', None, 'Cannot delete your own account'),
    ('GET', '/auth/admin/users/{id}/staff-links', None, OWN_ACCOUNT_HERE),
    ('POST', '/auth/admin/users/{id}/staff-links', {'staff_id': 1}, OWN_ACCOUNT_HERE),
    ('DELETE', '/auth/admin/users/{id}/staff-links/1', None, OWN_ACCOUNT_HERE),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(('method', 'path', 'body', 'own_account'), TARGET_USER_ROUTES)
async def test_a_target_user_is_checked_in_the_same_order_on_every_route(
    auth_db, monkeypatch, client, method, path, body, own_account
):
    """Missing, yourself, another tenant, then what the actor may do — and the answers of a refusal never differ.

    Another tenant's account looks missing (404), or its ids could be probed; it is answered before the rank check,
    so a branch admin gets no 403 that confirms a foreign owner exists. Yourself comes first of the rest: an owner who
    has not onboarded has no tenant, and would read "another tenant" on their own row. The wording for yourself
    differs by route and is shown to the user as is.
    """
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    auth_db.add(Company(id=3, external_id=3, title='Branch 3', group_id=1))
    auth_db.add(PortalAccount(id=2, label='Second tenant', created_at=utcnow()))
    auth_db.add(PortalBranch(portal_account_id=2, company_id=3))
    for user_id, role, account in ((70, 'manager', 2), (72, 'owner', 2), (71, 'owner', None)):
        auth_db.add(
            PortalUser(
                id=user_id,
                portal_account_id=account,
                email=f'target{user_id}@example.com',
                password_hash=hash_password('Target12345!'),
                full_name=f'Target {user_id}',
                role=role,
                is_active=True,
                email_verified_at=utcnow(),
                created_at=utcnow(),
            )
        )
    auth_db.add(PortalUserBranch(user_id=70, company_id=3))
    await auth_db.commit()

    async def users():
        rows = (await auth_db.execute(select(PortalUser))).scalars()
        return sorted((row.id, row.full_name, row.role, row.is_active) for row in rows)

    before = await users()
    owner, branch_admin, unonboarded_owner = (1, 'owner'), (3, 'branch_admin'), (71, 'owner')

    async def answer(actor, target):
        headers = {'Authorization': f'Bearer {await issue_access_token(auth_db, *actor)}'}
        response = await client.request(method, path.format(id=target), headers=headers, json=body)
        return response.status_code, response.json()['detail']

    answers = {
        'missing': await answer(owner, 999999),
        'yourself': await answer(owner, 1),
        'yourself, no tenant': await answer(unonboarded_owner, 71),
        'another tenant': await answer(owner, 70),
        'another tenant, above the actor': await answer(branch_admin, 72),
        'same tenant, above the actor': await answer(branch_admin, 1),
    }

    assert answers == {
        'missing': (404, 'User not found'),
        'yourself': (403, own_account),
        'yourself, no tenant': (403, own_account),
        'another tenant': (404, 'User not found'),
        'another tenant, above the actor': (404, 'User not found'),
        'same tenant, above the actor': (403, 'Cannot manage this user'),
    }
    assert await users() == before


@pytest.mark.asyncio
async def test_a_branch_admin_cannot_mail_a_sign_in_link_to_the_owner(auth_db, client, monkeypatch):
    """The link signs its holder in as the recipient, so inviting somebody above you is a way into their account."""
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    auth_db.add(PortalUser(
        id=40, portal_account_id=1, email='own-barber@example.com', password_hash=hash_password('Barber12345!'),
        role='barber', is_active=True, email_verified_at=utcnow(), created_at=utcnow(),
    ))
    auth_db.add(PortalUserBranch(user_id=40, company_id=1))
    await auth_db.commit()
    sent = []

    async def send(db, user):
        sent.append(user.id)

    monkeypatch.setattr('auth_admin_routes.send_account_invite_email', send)
    response = await client.post(
        '/auth/admin/distribute-credentials',
        headers={'Authorization': f"Bearer {await issue_access_token(auth_db, 3, 'branch_admin')}"},
        json={'user_ids': [1, 40]},
    )

    assert response.status_code == 200, response.text
    assert sent == [40]
    assert [(item['user_id'], item['reason']) for item in response.json()['data']['errors']] == [(1, 'Access denied')]
