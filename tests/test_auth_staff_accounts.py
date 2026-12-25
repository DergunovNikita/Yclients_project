"""Accounts for CRM staff: create-account, bulk provisioning, invitations and their audit trail."""

import json

import pytest
from sqlalchemy import func, select, update

from clock import utcnow
import auth_admin_routes
from auth_service import hash_password
from conftest import issue_access_token
from models import (
    Company,
    PortalAccount,
    PortalAuditEvent,
    PortalEmailToken,
    PortalBranch,
    PortalUser,
    PortalUserBranch,
    Staff,
)
from auth_helpers import _Api, _bearer
from portal_staff_sync import is_mirror_row


@pytest.mark.asyncio
async def test_create_account_refuses_a_staff_member_another_admin_linked_meanwhile(auth_db):
    """The row was read unlinked, then linked to an existing account: a new account must not take the link over,
    because the link moved that person's hand-entered history to the existing account."""
    from portal_account_provision import ProvisionConflict, provision_staff_account

    auth_db.add(Staff(id=9004, name='Linked Meanwhile', position='master', company_id=1, fired=0, bookable=True))
    await auth_db.commit()
    staff = await auth_db.get(Staff, 9004)
    await auth_db.execute(
        update(Staff).where(Staff.id == 9004).values(portal_user_id=1).execution_options(synchronize_session=False)
    )

    with pytest.raises(ProvisionConflict):
        await provision_staff_account(auth_db, staff, email='late9004@example.com', role='barber')

    assert await auth_db.scalar(select(Staff.portal_user_id).where(Staff.id == 9004)) == 1


async def _link_behind_the_back(db, staff_id):
    """Another admin's link, landing between the read of the row and its provisioning: the loaded object stays stale."""
    await db.execute(
        update(Staff).where(Staff.id == staff_id).values(portal_user_id=1).execution_options(synchronize_session=False)
    )


async def _accounts_and_branch_rows(db, login):
    made = (await db.execute(select(PortalUser.id).where(PortalUser.email == login))).scalars().all()
    return made, await db.scalar(select(func.count()).select_from(PortalUserBranch))


@pytest.mark.asyncio
async def test_a_staff_member_linked_meanwhile_is_refused_by_the_route_and_no_account_is_left(auth_db, monkeypatch):
    """The guarded UPDATE is the only thing between two accounts for one person now that the account's number is not
    the staff number: when it loses, the user inserted a moment earlier must go with the refusal."""
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    auth_db.add(Staff(id=9004, name='Linked Meanwhile', position='master', company_id=1, fired=0, bookable=True))
    await auth_db.commit()
    real = auth_admin_routes.provision_staff_account

    async def linked_first(db, staff, **kwargs):
        await _link_behind_the_back(db, staff.id)
        return await real(db, staff, **kwargs)

    monkeypatch.setattr(auth_admin_routes, 'provision_staff_account', linked_first)
    headers = await _bearer(auth_db, 1, 'owner')
    before = await _accounts_and_branch_rows(auth_db, 'late9004@example.com')

    async with _Api(auth_db) as client:
        invite = {'role': 'barber', 'email': 'late9004@example.com'}
        refused = await client.post('/auth/admin/staff/9004/create-account', headers=headers, json=invite)

    assert refused.status_code == 409, refused.text
    assert await _accounts_and_branch_rows(auth_db, 'late9004@example.com') == before == ([], before[1])


@pytest.mark.asyncio
async def test_a_staff_member_linked_meanwhile_leaves_no_account_in_a_bulk_run_either(auth_db, monkeypatch):
    """In a bulk run the refusal is reported and the run goes on, so the row's savepoint is what takes its user back."""
    import portal_account_provision

    auth_db.add_all([
        Staff(id=9004, name='Linked Meanwhile', email='late9004@example.com', position='master', company_id=1, fired=0,
              bookable=True),
        Staff(id=9005, name='Free', email='free9005@example.com', position='master', company_id=1, fired=0,
              bookable=True),
    ])
    await auth_db.commit()
    real = portal_account_provision.list_unlinked_staff

    async def read_then_linked(db, allowed_company_ids):
        rows = await real(db, allowed_company_ids)
        await _link_behind_the_back(db, 9004)
        return rows

    monkeypatch.setattr(portal_account_provision, 'list_unlinked_staff', read_then_linked)
    _, branch_rows_before = await _accounts_and_branch_rows(auth_db, 'late9004@example.com')

    created, errors = await portal_account_provision.provision_all_unlinked_staff(auth_db, None)
    await auth_db.commit()

    assert ([item.staff_id for item in created], len(errors)) == ([9005], 1)
    # One account and its one branch row were made, for the free person; nothing for the one linked meanwhile.
    assert await _accounts_and_branch_rows(auth_db, 'late9004@example.com') == ([], branch_rows_before + 1)
    assert await auth_db.scalar(select(Staff.portal_user_id).where(Staff.id == 9004)) == 1


@pytest.mark.asyncio
async def test_provision_staff_account(auth_db, monkeypatch, client):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    auth_db.add(
        Staff(
            id=9003,
            name='No Account Worker',
            position='master',
            company_id=1,
            fired=0,
            bookable=True,
        )
    )
    await auth_db.commit()
    token = await issue_access_token(auth_db, 1, 'owner')

    created = await client.post(
        '/auth/admin/staff/9003/create-account',
        headers={'Authorization': f'Bearer {token}'},
        json={'role': 'barber'},
    )
    assert created.status_code == 400
    assert 'Real email is required' in created.json()['detail']

    created = await client.post(
        '/auth/admin/staff/9003/create-account',
        headers={'Authorization': f'Bearer {token}'},
        json={'role': 'barber', 'email': 'worker9003@example.com', 'company_ids': [1, 2]},
    )
    assert created.status_code == 200
    data = created.json()['data']
    assert data['email'] == 'worker9003@example.com'
    assert data['staff_id'] == 9003
    # The staff row is what says whose account this is.
    assert await auth_db.scalar(select(Staff.portal_user_id).where(Staff.id == 9003)) == data['user_id']
    assert 'initial_password' not in data
    branch_ids = (
        await auth_db.execute(
            select(PortalUserBranch.company_id)
            .where(PortalUserBranch.user_id == data['user_id'])
            .order_by(PortalUserBranch.company_id.asc())
        )
    ).scalars().all()
    assert branch_ids == [1, 2]

    passwords = await client.get(
        '/auth/admin/initial-passwords',
        headers={'Authorization': f'Bearer {token}'},
    )
    assert passwords.status_code == 200
    pending_invites = passwords.json()['data']
    assert any(row['email'] == 'worker9003@example.com' for row in pending_invites)
    for row in pending_invites:
        assert 'initial_password' not in row


@pytest.mark.asyncio
async def test_an_account_made_for_a_staff_member_signs_in_as_that_person(auth_db, monkeypatch):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    auth_db.add(Staff(id=9003, name='Chair', position='master', company_id=1, fired=0, bookable=True))
    await auth_db.commit()
    headers = await _bearer(auth_db, 1, 'owner')
    invite = {'role': 'barber', 'email': 'chair9003@example.com', 'password': 'Chair9003Password!'}

    async with _Api(auth_db) as client:
        created = await client.post('/auth/admin/staff/9003/create-account', headers=headers, json=invite)
        login = await client.post('/auth/login', json={'email': invite['email'], 'password': invite['password']})
        me = await client.get('/auth/me')

    assert (created.status_code, login.status_code, me.status_code) == (200, 200, 200), created.text + login.text
    assert (me.json()['data']['id'], me.json()['data']['staff_id']) == (created.json()['data']['user_id'], 9003)


@pytest.mark.asyncio
async def test_a_staff_member_whose_number_is_somebody_elses_account_number_still_gets_an_account(auth_db, monkeypatch):
    """The account used to take the staff row's number, so a number already held by another user shut the person out
    for good: «Portal user id N is already taken», with nothing in the product to fix it."""
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    # 2 and 3 are the manager and the branch admin of the fixture.
    auth_db.add_all([
        Staff(id=2, name='Chair Two', position='master', company_id=1, fired=0, bookable=True),
        Staff(id=3, name='Chair Three', email='chair3@example.com', position='master', company_id=1, fired=0,
              bookable=True),
    ])
    await auth_db.commit()
    headers = await _bearer(auth_db, 1, 'owner')

    async with _Api(auth_db) as client:
        invite = {'role': 'barber', 'email': 'chair2@example.com'}
        one = await client.post('/auth/admin/staff/2/create-account', headers=headers, json=invite)
        bulk = await client.post('/auth/admin/provision-accounts', headers=headers)

    assert one.status_code == 200, one.text
    assert (bulk.json()['data']['errors'], [item['staff_id'] for item in bulk.json()['data']['created']]) == ([], [3])
    accounts = dict(
        (
            await auth_db.execute(
                select(Staff.id, PortalUser.email).join(PortalUser, PortalUser.id == Staff.portal_user_id)
            )
        ).all()
    )
    assert accounts == {2: 'chair2@example.com', 3: 'chair3@example.com'}
    # The two people whose numbers these were are who they were.
    holders = (await auth_db.execute(select(PortalUser.id, PortalUser.email).where(PortalUser.id.in_([2, 3])))).all()
    assert sorted(tuple(row) for row in holders) == [(2, 'manager@example.com'), (3, 'branch@example.com')]


@pytest.mark.asyncio
async def test_an_account_over_several_branches_has_its_rows_there_before_anyone_opens_the_team_page(
    auth_db, monkeypatch
):
    """The row in the other branch used to appear only when the user list was opened; until then the person was not
    in that branch's filters and had nothing to enter facts against."""
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    auth_db.add(Staff(id=9003, name='Chair', position='master', company_id=1, fired=0, bookable=True, external_id=9003))
    await auth_db.commit()
    headers = await _bearer(auth_db, 1, 'owner')

    async def rows_of(user_id):
        rows = (await auth_db.execute(select(Staff).where(Staff.portal_user_id == user_id))).scalars().all()
        return sorted((row.company_id, row.id, is_mirror_row(row), row.fired) for row in rows)

    async with _Api(auth_db) as client:
        created = await client.post(
            '/auth/admin/staff/9003/create-account',
            headers=headers,
            json={'role': 'barber', 'email': 'chair9003@example.com', 'company_ids': [1, 2]},
        )
        assert created.status_code == 200, created.text
        user_id = created.json()['data']['user_id']
        at_once = await rows_of(user_id)
        assert (await client.get('/auth/admin/users', headers=headers)).status_code == 200
        after_the_list = await rows_of(user_id)

    # Branch 1 keeps the one YClients row and gets no mirror next to it; branch 2 gets the mirror.
    assert [(company, mirror, fired) for company, _, mirror, fired in at_once] == [(1, False, 0), (2, True, 0)]
    assert at_once[0][1] == 9003
    assert after_the_list == at_once


@pytest.mark.asyncio
async def test_initial_passwords_endpoint_lists_pending_invites_without_passwords(auth_db, monkeypatch, client):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    auth_db.add(
        Staff(
            id=9004,
            name='Branch Worker',
            email='branch.worker@example.com',
            position='master',
            company_id=1,
            fired=0,
            bookable=True,
        )
    )
    auth_db.add_all([
        Staff(
            id=9008,
            name='Branch Administrator',
            email='branch.administrator@example.com',
            position='Администратор',
            company_id=1,
            fired=0,
            bookable=True,
        ),
        Staff(
            id=9005,
            name='Other Branch Worker',
            email='other.branch.worker@example.com',
            position='master',
            company_id=2,
            fired=0,
            bookable=True,
        ),
    ])
    await auth_db.commit()
    super_token = await issue_access_token(auth_db, 1, 'owner')
    branch_token = await issue_access_token(auth_db, 3, 'branch_admin')

    await client.post(
        '/auth/admin/provision-accounts',
        headers={'Authorization': f'Bearer {super_token}'},
    )

    pending_invites = await client.get(
        '/auth/admin/initial-passwords',
        headers={'Authorization': f'Bearer {branch_token}'},
    )
    assert pending_invites.status_code == 200
    data = pending_invites.json()['data']
    emails = {row['email'] for row in data}
    assert 'branch.worker@example.com' in emails
    assert 'other.branch.worker@example.com' not in emails
    for row in data:
        assert row['user_id']
        assert 'initial_password' not in row
    branch_row = next(row for row in data if row['email'] == 'branch.worker@example.com')
    assert branch_row['full_name'] == 'Branch Worker'
    assert branch_row['staff_id'] == 9004
    assert branch_row['company_ids'] == [1]
    assert branch_row['password_reset_sent_at'] is None

    # Bulk provisioning asks nobody, so the label has to come from the CRM position — it is
    # what the user list shows and the only thing per-role money visibility can key on.
    roles = dict(
        (
            await auth_db.execute(
                select(Staff.id, PortalUser.role)
                .join(PortalUser, PortalUser.id == Staff.portal_user_id)
                .where(Staff.id.in_([9004, 9008]))
            )
        ).all()
    )
    assert roles == {9004: 'barber', 9008: 'admin'}


@pytest.mark.asyncio
async def test_create_account_without_a_role_takes_it_from_the_crm_position(auth_db, monkeypatch, client):
    """The row-menu shortcut skips the modal, so nobody picks a role — the server must.

    Deriving it in the browser instead would make the answer depend on which button was
    pressed: the two implementations cannot agree on a mixed title like «Барбер-администратор».
    """
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    auth_db.add_all([
        Staff(
            id=9101,
            name='Front Desk',
            email='front.desk@example.com',
            position='Администратор',
            company_id=1,
            fired=0,
            bookable=True,
        ),
        Staff(
            id=9102,
            name='Chair',
            email='chair@example.com',
            position='Барбер',
            company_id=1,
            fired=0,
            bookable=True,
        ),
    ])
    await auth_db.commit()
    token = await issue_access_token(auth_db, 1, 'owner')

    roles = {}
    # The modal preselects from this rather than deriving the role a second time.
    listing = await client.get('/auth/admin/users', headers={'Authorization': f'Bearer {token}'})
    assert listing.status_code == 200
    suggested = {
        row['staff_id']: row['suggested_role']
        for row in listing.json()['data']
        if row.get('staff_id') in (9101, 9102) and not row['is_portal_user']
    }
    assert suggested == {9101: 'admin', 9102: 'barber'}

    for staff_id in (9101, 9102):
        created = await client.post(
            f'/auth/admin/staff/{staff_id}/create-account',
            headers={'Authorization': f'Bearer {token}'},
            json={'company_ids': [1]},
        )
        assert created.status_code == 200, created.text
        roles[staff_id] = created.json()['data']['role']

    assert roles == {9101: 'admin', 9102: 'barber'}


@pytest.mark.asyncio
async def test_create_account_takes_only_admin_or_barber(auth_db, monkeypatch):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    auth_db.add(
        Staff(id=9031, name='Chair', email='chair31@example.com', position='Барбер', company_id=1, fired=0,
              bookable=True)
    )
    await auth_db.commit()
    headers = await _bearer(auth_db, 1, 'owner')

    async with _Api(auth_db) as client:
        refused = await client.post('/auth/admin/staff/9031/create-account', headers=headers, json={'role': 'manager'})
        accepted = await client.post('/auth/admin/staff/9031/create-account', headers=headers, json={'role': 'admin'})

    assert refused.status_code == 400
    assert accepted.status_code == 200, accepted.text


@pytest.mark.asyncio
async def test_service_staff_rows_are_never_offered_or_given_an_account(auth_db, monkeypatch):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    auth_db.add_all([
        Staff(id=9041, name='Лист ожидания', email='waitlist@example.com', company_id=1, fired=0, bookable=True),
        Staff(id=9042, name='Администратор Branch A', email='desk@example.com', company_id=1, fired=0,
              bookable=True),
        Staff(id=9043, name='Real Barber', email='real.barber@example.com', position='Барбер', company_id=1, fired=0,
              bookable=True),
    ])
    await auth_db.commit()
    headers = await _bearer(auth_db, 1, 'owner')

    async with _Api(auth_db) as client:
        listing = await client.get('/auth/admin/users', headers=headers)
        direct = []
        for staff_id in (9041, 9042):
            response = await client.post(
                f'/auth/admin/staff/{staff_id}/create-account', headers=headers, json={'role': 'barber'}
            )
            direct.append(response.status_code)
        bulk = await client.post('/auth/admin/provision-accounts', headers=headers)

    unlinked = {row['staff_id'] for row in listing.json()['data'] if not row['is_portal_user']}
    assert 9043 in unlinked and not {9041, 9042} & unlinked
    assert direct == [400, 400]
    assert [item['staff_id'] for item in bulk.json()['data']['created']] == [9043]
    assert bulk.json()['data']['errors'] == []
    rows = {row.id: row.portal_user_id for row in (await auth_db.execute(select(Staff))).scalars() if row.id > 9000}
    assert rows[9041] is None and rows[9042] is None


def test_email_is_deliverable_only_when_smtp_mail_really_leaves(monkeypatch):
    import auth_service

    monkeypatch.setattr(auth_service, 'AUTH_CONSOLE_EMAIL', False)
    monkeypatch.setattr(auth_service, 'smtp_is_configured', lambda: True)
    assert auth_service.email_is_deliverable() is True

    monkeypatch.setattr(auth_service, 'smtp_is_configured', lambda: False)
    assert auth_service.email_is_deliverable() is False

    monkeypatch.setattr(auth_service, 'smtp_is_configured', lambda: True)
    monkeypatch.setattr(auth_service, 'AUTH_CONSOLE_EMAIL', True)
    assert auth_service.email_is_deliverable() is False


@pytest.mark.asyncio
@pytest.mark.parametrize('deliverable', [True, False])
async def test_admin_meta_says_whether_invites_are_delivered(auth_db, monkeypatch, deliverable):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    monkeypatch.setattr(auth_admin_routes, 'email_is_deliverable', lambda: deliverable)
    headers = await _bearer(auth_db, 1, 'owner')

    async with _Api(auth_db) as client:
        meta = await client.get('/auth/admin/meta', headers=headers)

    assert meta.status_code == 200
    assert meta.json()['data']['invites_deliverable'] is deliverable


@pytest.mark.asyncio
async def test_without_delivered_mail_an_account_needs_a_password_and_bulk_is_refused(auth_db, monkeypatch):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    monkeypatch.setattr(auth_admin_routes, 'email_is_deliverable', lambda: False)
    auth_db.add_all([
        Staff(id=9051, name='Chair', email='chair51@example.com', position='Барбер', company_id=1, fired=0,
              bookable=True),
        Staff(id=9052, name='Chair Two', email='chair52@example.com', position='Барбер', company_id=1, fired=0,
              bookable=True),
    ])
    await auth_db.commit()
    headers = await _bearer(auth_db, 1, 'owner')

    async with _Api(auth_db) as client:
        no_password = await client.post(
            '/auth/admin/staff/9051/create-account', headers=headers, json={'role': 'barber'}
        )
        with_password = await client.post(
            '/auth/admin/staff/9051/create-account',
            headers=headers,
            json={'role': 'barber', 'password': 'Chair51Password!'},
        )
        bulk = await client.post('/auth/admin/provision-accounts', headers=headers)
        login = await client.post('/auth/login', json={'email': 'chair51@example.com', 'password': 'Chair51Password!'})

    assert no_password.status_code == 400
    assert with_password.status_code == 200, with_password.text
    assert bulk.status_code == 400
    # The refused bulk run made nothing, and the account made with a password can be signed into.
    assert await auth_db.scalar(select(PortalUser.id).where(PortalUser.email == 'chair52@example.com')) is None
    assert login.status_code == 200, login.text


@pytest.mark.asyncio
async def test_a_user_without_a_password_is_refused_when_mail_cannot_leave(auth_db, monkeypatch):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    monkeypatch.setattr(auth_admin_routes, 'email_is_deliverable', lambda: False)
    headers = await _bearer(auth_db, 1, 'owner')
    body = {'email': 'new.manager@example.com', 'full_name': 'New Manager', 'role': 'manager', 'company_ids': [1]}

    async with _Api(auth_db) as client:
        no_password = await client.post('/auth/admin/users', headers=headers, json=body)
        with_password = await client.post(
            '/auth/admin/users', headers=headers, json={**body, 'password': 'Manager12345!'}
        )
        login = await client.post('/auth/login', json={'email': body['email'], 'password': 'Manager12345!'})

    assert no_password.status_code == 400
    assert with_password.status_code == 200, with_password.text
    assert login.status_code == 200, login.text


@pytest.mark.asyncio
async def test_distribute_credentials_is_refused_when_mail_cannot_leave(auth_db, monkeypatch):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    monkeypatch.setattr(auth_admin_routes, 'email_is_deliverable', lambda: False)
    sent = []

    async def fake_send(db, user):
        sent.append(user.email)

    monkeypatch.setattr(auth_admin_routes, 'send_account_invite_email', fake_send)
    auth_db.add(
        PortalUser(
            id=14,
            portal_account_id=1,
            email='invitee@example.com',
            password_hash=hash_password('Invitee123!'),
            full_name='Invitee',
            role='manager',
            is_active=True,
            email_verified_at=utcnow(),
            created_at=utcnow(),
        )
    )
    auth_db.add(PortalUserBranch(user_id=14, company_id=1))
    await auth_db.commit()
    headers = await _bearer(auth_db, 1, 'owner')

    async with _Api(auth_db) as client:
        response = await client.post('/auth/admin/distribute-credentials', headers=headers, json={'user_ids': [14]})

    assert response.status_code == 400
    assert response.json()['detail'] == 'Invite e-mails need e-mail delivery'
    assert sent == []


@pytest.mark.asyncio
async def test_mass_provision_requires_real_staff_email(auth_db, monkeypatch, client):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    auth_db.add(
        Staff(
            id=9006,
            name='Worker With Email',
            email='worker.with.email@example.com',
            position='master',
            company_id=1,
            fired=0,
            bookable=True,
        )
    )
    auth_db.add(
        Staff(
            id=9007,
            name='Worker Without Email',
            position='master',
            company_id=1,
            fired=0,
            bookable=True,
        )
    )
    await auth_db.commit()
    token = await issue_access_token(auth_db, 1, 'owner')

    response = await client.post(
        '/auth/admin/provision-accounts',
        headers={'Authorization': f'Bearer {token}'},
    )

    assert response.status_code == 200
    data = response.json()['data']
    assert data['created_count'] == 1
    assert data['created'][0]['email'] == 'worker.with.email@example.com'
    assert any('Real email is required for staff 9007' in error for error in data['errors'])


@pytest.mark.asyncio
async def test_distribute_credentials_sends_real_email_only(auth_db, monkeypatch, client):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    sent = []

    async def _capture_send(db, user):
        sent.append(user.email)

    monkeypatch.setattr('auth_admin_routes.send_account_invite_email', _capture_send)

    auth_db.add(
        PortalUser(
            id=10,
            portal_account_id=1,
            email='real.user@example.com',
            password_hash=hash_password('RealUser123!'),
            full_name='Real User',
            role='barber',
            is_active=True,
            email_verified_at=utcnow(),
            created_at=utcnow(),
        )
    )
    auth_db.add(PortalUserBranch(user_id=10, company_id=1))
    auth_db.add(
        PortalUser(
            id=11,
            portal_account_id=1,
            email='fake.worker.99@portal.local',
            password_hash=hash_password('FakeWorker123!'),
            full_name='Fake Worker',
            role='barber',
            is_active=True,
            email_verified_at=utcnow(),
            created_at=utcnow(),
        )
    )
    auth_db.add(PortalUserBranch(user_id=11, company_id=1))
    await auth_db.commit()

    token = await issue_access_token(auth_db, 1, 'owner')

    response = await client.post(
        '/auth/admin/distribute-credentials',
        headers={'Authorization': f'Bearer {token}'},
        json={'user_ids': [10, 11]},
    )
    assert response.status_code == 200
    data = response.json()['data']
    assert data['sent_count'] == 1
    assert len(data['skipped']) == 1
    assert sent == ['real.user@example.com']


@pytest.mark.asyncio
async def test_distribute_credentials_reports_invite_failures_after_rollback(auth_db, monkeypatch, client):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)

    for user_id in (12, 13):
        auth_db.add(
            PortalUser(
                id=user_id,
                portal_account_id=1,
                email=f'invite{user_id}@example.com',
                password_hash=hash_password('Rollback123!'),
                full_name='Invite',
                role='barber',
                is_active=True,
                email_verified_at=utcnow(),
                created_at=utcnow(),
            )
        )
        auth_db.add(PortalUserBranch(user_id=user_id, company_id=1))
    await auth_db.commit()
    attempts = []

    async def _fail_first_after_rollback(db, user):
        attempts.append(user.id)
        if len(attempts) == 1:
            await db.rollback()
            raise RuntimeError('smtp unavailable')

    monkeypatch.setattr('auth_admin_routes.send_account_invite_email', _fail_first_after_rollback)
    token = await issue_access_token(auth_db, 1, 'owner')

    response = await client.post(
        '/auth/admin/distribute-credentials',
        headers={'Authorization': f'Bearer {token}'},
        json={'user_ids': [12, 13]},
    )

    # The rollback expires the loaded rows; the second recipient must still be processed, not 500 the batch.
    assert response.status_code == 200
    data = response.json()['data']
    assert data['sent_count'] == 1
    assert [item['user_id'] for item in data['sent']] == [13]
    # The exception text (SMTP host, DB internals) stays server-side.
    assert data['errors'] == [
        {'user_id': 12, 'email': 'invite12@example.com', 'reason': 'Email delivery failed'}
    ]
    assert 'smtp unavailable' not in response.text


@pytest.mark.asyncio
async def test_distribute_credentials_does_not_leak_cross_tenant_email(auth_db, monkeypatch, client):
    """The select behind distribute-credentials must be tenant-scoped.

    Before the fix, PortalUser rows were fetched with no tenant filter at all, and the target's
    email was read into the `errors` entry before the `_same_tenant` check rejected it. Any
    owner/branch_admin could POST arbitrary ids (they are small sequential integers) and harvest
    the email of every user in every other tenant from the response.
    """
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    auth_db.add(Company(id=3, external_id=3, title='Branch 3', group_id=1))
    auth_db.add(PortalAccount(id=2, label='Second tenant', created_at=utcnow()))
    auth_db.add(PortalBranch(portal_account_id=2, company_id=3))
    auth_db.add(
        PortalUser(
            id=71,
            portal_account_id=2,
            email='tenant-b-secret@example.com',
            password_hash=hash_password('TenantBSecret123!'),
            full_name='Tenant B Secret',
            role='manager',
            is_active=True,
            email_verified_at=utcnow(),
            created_at=utcnow(),
        )
    )
    await auth_db.commit()

    token = await issue_access_token(auth_db, 1, 'owner')

    response = await client.post(
        '/auth/admin/distribute-credentials',
        headers={'Authorization': f'Bearer {token}'},
        json={'user_ids': [71]},
    )

    assert response.status_code == 200
    # No trace of the tenant-B user's email anywhere in the payload, not just outside `errors`.
    assert 'tenant-b-secret@example.com' not in response.text
    data = response.json()['data']
    assert data['errors'] == [{'user_id': 71, 'reason': 'User not found'}]
    assert data['sent'] == []
    assert data['skipped'] == []


# ---------- admin account actions leave an audit trail ----------

async def _audit_events(auth_db, action):
    auth_db.expire_all()
    return (await auth_db.execute(select(PortalAuditEvent).where(PortalAuditEvent.action == action))).scalars().all()


def _add_staff(auth_db, staff_id, email=None):
    auth_db.add(
        Staff(id=staff_id, name=f'Worker {staff_id}', email=email, position='master', company_id=1, fired=0,
              bookable=True)
    )


def _add_invitable_user(auth_db, user_id):
    auth_db.add(
        PortalUser(
            id=user_id,
            portal_account_id=1,
            email=f'invite{user_id}@example.com',
            password_hash=hash_password('Invite12345!'),
            full_name='Invite',
            role='barber',
            is_active=True,
            email_verified_at=utcnow(),
            created_at=utcnow(),
        )
    )
    auth_db.add(PortalUserBranch(user_id=user_id, company_id=1))


@pytest.mark.asyncio
async def test_create_staff_account_writes_an_audit_event_without_the_email(auth_db, monkeypatch):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    _add_staff(auth_db, 9101)
    await auth_db.commit()
    owner = (await auth_db.execute(select(PortalUser).where(PortalUser.id == 1))).scalar_one()
    tenant_id = owner.portal_account_id
    headers = await _bearer(auth_db, 1, 'owner')

    async with _Api(auth_db) as client:
        created = await client.post(
            '/auth/admin/staff/9101/create-account',
            headers=headers,
            json={'role': 'barber', 'email': 'audited.worker@example.com', 'company_ids': [1]},
        )

    assert created.status_code == 200, created.text
    user_id = created.json()['data']['user_id']
    (event,) = await _audit_events(auth_db, 'portal_user.created')
    assert event.actor_user_id == 1
    assert event.portal_account_id == tenant_id
    assert event.target_type == 'portal_user'
    assert event.target_id == str(user_id)
    assert event.metadata_json == {'role': 'barber', 'company_ids': [1], 'staff_id': 9101}
    assert 'audited.worker@example.com' not in json.dumps(event.metadata_json)


@pytest.mark.asyncio
async def test_refused_create_account_writes_no_audit_event(auth_db, monkeypatch):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    _add_staff(auth_db, 9102)
    await auth_db.commit()
    headers = await _bearer(auth_db, 1, 'owner')

    async with _Api(auth_db) as client:
        wrong_role = await client.post(
            '/auth/admin/staff/9102/create-account',
            headers=headers,
            json={'role': 'manager', 'email': 'wrong.role@example.com'},
        )
        taken = await client.post(
            '/auth/admin/staff/9102/create-account',
            headers=headers,
            json={'role': 'barber', 'email': 'admin@example.com'},
        )

    assert wrong_role.status_code == 400
    assert taken.status_code == 409
    assert await _audit_events(auth_db, 'portal_user.created') == []


@pytest.mark.asyncio
async def test_bulk_provision_writes_one_event_per_created_account(auth_db, monkeypatch):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    _add_staff(auth_db, 9111, 'bulk.one@example.com')
    _add_staff(auth_db, 9112, 'bulk.two@example.com')
    _add_staff(auth_db, 9113)
    await auth_db.commit()
    headers = await _bearer(auth_db, 1, 'owner')

    async with _Api(auth_db) as client:
        response = await client.post('/auth/admin/provision-accounts', headers=headers)

    assert response.status_code == 200, response.text
    data = response.json()['data']
    assert data['created_count'] == 2
    assert any('9113' in error for error in data['errors'])
    events = await _audit_events(auth_db, 'portal_user.created')
    assert {event.target_id for event in events} == {str(item['user_id']) for item in data['created']}
    assert all(event.metadata_json['bulk'] is True and event.actor_user_id == 1 for event in events)
    assert all('@' not in json.dumps(event.metadata_json) for event in events)

    async with _Api(auth_db) as client:
        again = await client.post('/auth/admin/provision-accounts', headers=headers)
    assert again.json()['data']['created_count'] == 0
    assert len(await _audit_events(auth_db, 'portal_user.created')) == 2


@pytest.mark.asyncio
async def test_distribute_credentials_audits_each_sent_invite(auth_db, monkeypatch):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    for user_id in (21, 22):
        _add_invitable_user(auth_db, user_id)
    await auth_db.commit()
    monkeypatch.setattr('auth_service.send_auth_email', lambda *args, **kwargs: None)
    headers = await _bearer(auth_db, 1, 'owner')

    async with _Api(auth_db) as client:
        response = await client.post('/auth/admin/distribute-credentials', headers=headers, json={'user_ids': [21, 22]})

    assert response.status_code == 200, response.text
    events = await _audit_events(auth_db, 'portal_user.invite_sent')
    assert {event.target_id for event in events} == {'21', '22'}
    assert all(event.actor_user_id == 1 and event.metadata_json == {'role': 'barber'} for event in events)


@pytest.mark.asyncio
async def test_distribute_credentials_failed_send_leaves_no_audit_event_or_token(auth_db, monkeypatch):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    for user_id in (23, 24):
        _add_invitable_user(auth_db, user_id)
    await auth_db.commit()

    def _smtp_down_for_the_first(to_email, *args, **kwargs):
        if to_email == 'invite23@example.com':
            raise OSError('smtp unavailable')

    monkeypatch.setattr('auth_service.send_auth_email', _smtp_down_for_the_first)
    headers = await _bearer(auth_db, 1, 'owner')

    async with _Api(auth_db) as client:
        response = await client.post('/auth/admin/distribute-credentials', headers=headers, json={'user_ids': [23, 24]})

    assert response.status_code == 200, response.text
    assert [error['user_id'] for error in response.json()['data']['errors']] == [23]
    assert [event.target_id for event in await _audit_events(auth_db, 'portal_user.invite_sent')] == ['24']
    token_owners = (await auth_db.execute(select(PortalEmailToken.user_id))).scalars().all()
    assert token_owners == [24]


@pytest.mark.asyncio
async def test_deleting_a_provisioned_user_releases_the_crm_staff_row(auth_db, monkeypatch):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    auth_db.add(Staff(
        id=9003, name='Worker', position='master', company_id=1, fired=0, bookable=True, external_id=9003
    ))
    await auth_db.commit()
    headers = await _bearer(auth_db, 1, 'owner')
    invite = {'role': 'barber', 'email': 'worker9003@example.com'}

    async with _Api(auth_db) as client:
        created = await client.post('/auth/admin/staff/9003/create-account', headers=headers, json=invite)
        assert created.status_code == 200
        user_id = created.json()['data']['user_id']
        assert (await client.delete(f'/auth/admin/users/{user_id}', headers=headers)).status_code == 200
        released = (await auth_db.execute(select(Staff.portal_user_id, Staff.fired).where(Staff.id == 9003))).one()
        listed = await client.get('/auth/admin/users', headers=headers)
        again = await client.post('/auth/admin/staff/9003/create-account', headers=headers, json=invite)

    assert tuple(released) == (None, 0)
    assert any(row.get('staff_id') == 9003 and not row['is_portal_user'] for row in listed.json()['data'])
    assert again.status_code == 200


@pytest.mark.asyncio
async def test_synced_staff_rows_cannot_be_edited_or_deleted_through_the_portal(two_tenants, monkeypatch):
    # YClients owns these rows: the next sync would revert an edit, or duplicate a row moved between branches.
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    two_tenants.add(Staff(id=9301, name='Synced', position='master', company_id=1, fired=0, bookable=True))
    await two_tenants.commit()
    headers = await _bearer(two_tenants, 1, 'owner')
    async with _Api(two_tenants) as client:
        patched = await client.patch('/auth/admin/staff/9301', headers=headers, json={'full_name': 'Renamed'})
        deleted = await client.delete('/auth/admin/staff/9301', headers=headers)

    assert [patched.status_code, deleted.status_code] == [404, 404]
    row = (await two_tenants.execute(select(Staff.name, Staff.fired).where(Staff.id == 9301))).one()
    assert tuple(row) == ('Synced', 0)


@pytest.mark.asyncio
async def test_staff_outside_the_actors_branches_is_not_found_for_every_role(two_tenants, monkeypatch):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    two_tenants.add_all([
        Staff(id=9301, name='Elsewhere', position='master', company_id=2, fired=0, bookable=True),
        Staff(id=9302, name='Other tenant', position='master', company_id=3, fired=0, bookable=True),
    ])
    await two_tenants.commit()
    branch_admin = await _bearer(two_tenants, 3, 'branch_admin')  # branch 1 only
    owner = await _bearer(two_tenants, 1, 'owner')  # branches 1 and 2
    async with _Api(two_tenants) as client:
        results = [
            await client.post('/auth/admin/staff/9301/create-account', headers=branch_admin, json={'role': 'barber'}),
            await client.post('/auth/admin/staff/9302/create-account', headers=owner, json={'role': 'barber'}),
            await client.post('/auth/admin/staff/9999/create-account', headers=owner, json={'role': 'barber'}),
        ]

    assert [response.status_code for response in results] == [404, 404, 404]
    assert len({response.json()['detail'] for response in results}) == 1
