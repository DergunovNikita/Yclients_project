"""An account whose every linked YClients row is fired cannot get in; the state follows `staff.fired` both ways."""

import pytest
from sqlalchemy import select

from auth_helpers import _bearer
from auth_service import hash_password
from clock import utcnow
from models import PortalUser, PortalUserBranch, Staff

PASSWORD = 'Worker12345!'


def _staff(staff_id: int, user_id: int, *, company_id: int = 1, fired: int = 0, source_type: str = 'yclients') -> Staff:
    return Staff(
        id=staff_id, name=f'Person {staff_id}', company_id=company_id, fired=fired, source_type=source_type,
        external_id=staff_id if source_type != 'portal' else None, portal_user_id=user_id,
    )


async def _account(db, user_id: int, role: str, *rows: Staff) -> str:
    email = f'worker{user_id}@example.com'
    db.add(PortalUser(
        id=user_id, portal_account_id=1, email=email, password_hash=hash_password(PASSWORD), role=role,
        is_active=True, email_verified_at=utcnow(), created_at=utcnow(),
    ))
    db.add(PortalUserBranch(user_id=user_id, company_id=1))
    db.add_all(rows)
    await db.commit()
    return email


async def _set_fired(db, staff_id: int, fired: int) -> None:
    row = (await db.execute(select(Staff).where(Staff.id == staff_id))).scalar_one()
    row.fired = fired
    await db.commit()


async def _login(client, email: str, password: str = PASSWORD):
    client.cookies.clear()
    return await client.post('/auth/login', json={'email': email, 'password': password})


def _csrf(client) -> dict:
    return {'X-CSRF-Token': client.cookies.get('portal_csrf')}


@pytest.mark.asyncio
@pytest.mark.parametrize('role', ['admin', 'barber', 'branch_admin', 'manager'])
async def test_dismissal_closes_an_open_session_refresh_and_login_and_a_rehire_reopens_them(
    auth_db, client, monkeypatch, role
):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    email = await _account(auth_db, 40, role, _staff(400, 40))
    assert (await _login(client, email)).status_code == 200
    assert (await client.get('/auth/me')).status_code == 200

    await _set_fired(auth_db, 400, 1)
    assert (await client.get('/auth/me')).status_code == 401
    assert (await client.post('/auth/refresh', headers=_csrf(client))).status_code == 401

    await _set_fired(auth_db, 400, 0)
    assert (await client.get('/auth/me')).status_code == 200
    assert (await client.post('/auth/refresh', headers=_csrf(client))).status_code == 200

    await _set_fired(auth_db, 400, 1)
    refused = await _login(client, email)
    assert refused.status_code == 403
    assert refused.json()['detail'] == 'Account closed: the employee is dismissed in YClients'
    # The reason is only for whoever knows the password.
    assert (await _login(client, email, 'Wrong12345!')).status_code == 401
    await _set_fired(auth_db, 400, 0)
    assert (await _login(client, email)).status_code == 200


@pytest.mark.asyncio
async def test_a_live_mirror_does_not_keep_a_dismissed_account_open(auth_db, client):
    email = await _account(
        auth_db, 40, 'barber', _staff(400, 40, fired=1), _staff(401, 40, company_id=2, source_type='portal')
    )
    assert (await _login(client, email)).status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize('role, rows', [
    # Fired in one branch, working in another.
    ('barber', [(400, 1, 1, 'yclients'), (401, 2, 0, 'yclients')]),
    # Only the portal's own row, fired: the account was never linked.
    ('barber', [(400, 1, 1, 'portal')]),
    ('manager', []),
    ('owner', [(400, 1, 1, 'yclients')]),
])
async def test_accounts_that_dismissal_must_not_close(auth_db, client, monkeypatch, role, rows):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    email = await _account(auth_db, 40, role, *[
        _staff(staff_id, 40, company_id=company_id, fired=fired, source_type=source_type)
        for staff_id, company_id, fired, source_type in rows
    ])
    assert (await _login(client, email)).status_code == 200
    assert (await client.get('/auth/me')).status_code == 200
    assert (await client.post('/auth/refresh', headers=_csrf(client))).status_code == 200


@pytest.mark.asyncio
async def test_team_list_flags_the_dismissed_account_and_unlinking_the_row_reopens_it(auth_db, client, monkeypatch):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    # Branch 2 has no linked row, so without the dismissal the account would read «not linked».
    email = await _account(auth_db, 40, 'barber', _staff(400, 40, fired=1))
    auth_db.add(PortalUserBranch(user_id=40, company_id=2))
    await auth_db.commit()
    owner = await _bearer(auth_db, 1, 'owner')

    async def row() -> dict:
        data = (await client.get('/auth/admin/users', headers=owner)).json()['data']
        return next(item for item in data if item['id'] == 40)

    listed = await row()
    assert (listed['dismissed_in_yclients'], listed['needs_staff_link']) == (True, False)

    assert (await client.delete('/auth/admin/users/40/staff-links/400', headers=owner)).status_code == 200
    listed = await row()
    assert (listed['dismissed_in_yclients'], listed['needs_staff_link']) == (False, True)
    assert (await _login(client, email)).status_code == 200


@pytest.mark.asyncio
async def test_a_dismissed_account_is_listed_as_yet_to_sign_in_only_after_a_rehire(auth_db, client, monkeypatch):
    """The list offers to send an invite, which a dismissed account is refused; only deleting it would clear the row."""
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    await _account(auth_db, 40, 'barber', _staff(400, 40, fired=1))
    await _account(auth_db, 41, 'barber', _staff(410, 41))
    owner = await _bearer(auth_db, 1, 'owner')

    async def listed() -> set[int]:
        response = await client.get('/auth/admin/initial-passwords', headers=owner)
        assert response.status_code == 200, response.text
        return {item['user_id'] for item in response.json()['data']} & {40, 41}

    assert await listed() == {41}
    await _set_fired(auth_db, 400, 0)
    assert await listed() == {40, 41}


@pytest.mark.asyncio
async def test_no_invite_is_sent_to_a_dismissed_account(auth_db, client, monkeypatch):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    await _account(auth_db, 40, 'barber', _staff(400, 40, fired=1))
    sent = []

    async def send(db, user):
        sent.append(user.id)

    monkeypatch.setattr('auth_admin_routes.send_account_invite_email', send)
    response = await client.post(
        '/auth/admin/distribute-credentials', headers=await _bearer(auth_db, 1, 'owner'), json={'user_ids': [40]}
    )
    assert response.status_code == 200
    assert sent == []
    assert [item['user_id'] for item in response.json()['data']['errors']] == [40]
