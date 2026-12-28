"""Portal sessions: login, refresh rotation, logout, CSRF, `/me` and the access contract of every route."""

import logging
import re
from datetime import timedelta

import pytest
from fastapi import HTTPException, Request
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from starlette.datastructures import Headers

from clock import utcnow
import api
import auth_sessions
from api import app
from auth_sessions import ACCESS_COOKIE_NAME, REFRESH_COOKIE_NAME
from auth_service import create_access_token, hash_password
from conftest import issue_access_token, session_override
from config import AUTH_CSRF_COOKIE_NAME, AUTH_CSRF_HEADER_NAME
from report_helpers import get_summary
from models import PortalRefreshToken, PortalUser, PortalUserBranch, Staff
from auth_helpers import _request


@pytest.mark.asyncio
async def test_login_and_me(auth_db, monkeypatch, client):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)

    login = await client.post('/auth/login', json={'email': 'admin@example.com', 'password': 'Admin12345!'})
    assert login.status_code == 200
    payload = login.json()
    assert 'access_token' not in payload['data']
    assert 'token_type' not in payload['data']
    assert client.cookies.get(ACCESS_COOKIE_NAME)
    assert client.cookies.get(REFRESH_COOKIE_NAME, path='/auth')
    assert client.cookies.get(AUTH_CSRF_COOKIE_NAME)
    set_cookie_headers = login.headers.get_list('set-cookie')
    assert any(f'{ACCESS_COOKIE_NAME}=' in item and 'HttpOnly' in item for item in set_cookie_headers)
    assert any(f'{REFRESH_COOKIE_NAME}=' in item and 'HttpOnly' in item for item in set_cookie_headers)
    assert any(f'{AUTH_CSRF_COOKIE_NAME}=' in item and 'HttpOnly' not in item for item in set_cookie_headers)

    me = await client.get('/auth/me')
    assert me.status_code == 200
    assert me.json()['data']['role'] == 'owner'


@pytest.mark.asyncio
async def test_a_disabled_account_is_told_so_and_gets_no_session(auth_db, client):
    """Without the check the login answers 200 and the next request 401: the person is thrown back to the form."""
    user = await auth_db.get(PortalUser, 2)
    user.is_active = False
    await auth_db.commit()

    refused = await client.post('/auth/login', json={'email': 'manager@example.com', 'password': 'Manager12345!'})
    wrong_password = await client.post('/auth/login', json={'email': 'manager@example.com', 'password': 'Guess12345!'})

    assert (refused.status_code, refused.json()['detail']) == (403, 'Account disabled')
    # Only the owner of the password learns that the account exists and is disabled.
    assert wrong_password.status_code == 401
    assert refused.headers.get_list('set-cookie') == []
    assert await auth_db.scalar(select(func.count()).select_from(PortalRefreshToken)) == 0
    await auth_db.refresh(user)
    assert user.last_login_at is None


@pytest.mark.asyncio
async def test_refresh_keeps_cookie_session_without_returning_access_token(auth_db, monkeypatch, client):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)

    login = await client.post('/auth/login', json={'email': 'admin@example.com', 'password': 'Admin12345!'})
    assert login.status_code == 200
    initial_session = (await auth_db.scalars(
        select(PortalRefreshToken).where(PortalRefreshToken.user_id == 1)
    )).one()
    initial_session_id = initial_session.id
    initial_token_hash = initial_session.token_hash
    missing_csrf = await client.post('/auth/refresh')
    bearer_without_csrf = await client.post(
        '/auth/refresh',
        headers={'Authorization': 'Bearer not-a-valid-session-choice'},
    )
    csrf = client.cookies.get(AUTH_CSRF_COOKIE_NAME)
    refresh = await client.post('/auth/refresh', headers={'X-CSRF-Token': csrf})
    rotated_sessions = list((await auth_db.scalars(
        select(PortalRefreshToken).where(PortalRefreshToken.user_id == 1)
    )).all())

    assert missing_csrf.status_code == 403
    assert bearer_without_csrf.status_code == 403
    assert refresh.status_code == 200
    payload = refresh.json()
    assert 'access_token' not in payload['data']
    assert 'token_type' not in payload['data']
    assert payload['data']['user']['email'] == 'admin@example.com'
    assert len(rotated_sessions) == 1
    assert rotated_sessions[0].id == initial_session_id
    assert rotated_sessions[0].token_hash != initial_token_hash
    set_cookie_headers = refresh.headers.get_list('set-cookie')
    assert any(f'{ACCESS_COOKIE_NAME}=' in item and 'HttpOnly' in item for item in set_cookie_headers)
    assert any(f'{REFRESH_COOKIE_NAME}=' in item and 'HttpOnly' in item for item in set_cookie_headers)
    assert any(f'{AUTH_CSRF_COOKIE_NAME}=' in item and 'HttpOnly' not in item for item in set_cookie_headers)


@pytest.mark.asyncio
async def test_refresh_rotation_rejects_a_token_preloaded_before_a_competing_rotation(auth_db, monkeypatch):
    raw_refresh = 'preloaded-refresh-token'
    refresh_record = PortalRefreshToken(
        user_id=1,
        token_hash=auth_sessions.hash_token(raw_refresh),
        expires_at=utcnow() + timedelta(days=7),
        last_used_at=utcnow(),
        created_at=utcnow(),
    )
    auth_db.add(refresh_record)
    await auth_db.commit()

    async def load_preloaded_refresh(_db, _token_hash, _now):
        return refresh_record, False

    monkeypatch.setattr(auth_sessions, '_load_rotatable_refresh', load_preloaded_refresh)
    request = Request({
        'type': 'http',
        'headers': [],
        'client': ('127.0.0.1', 12345),
        'scheme': 'https',
        'server': ('test', 443),
    })
    _, rotated = await auth_sessions.rotate_session(
        auth_db,
        raw_refresh,
        request,
        access_token_fn=lambda _user, _session_id: 'access-token',
    )
    await auth_db.commit()

    with pytest.raises(HTTPException) as exc_info:
        await auth_sessions.rotate_session(
            auth_db,
            raw_refresh,
            request,
            access_token_fn=lambda _user, _session_id: 'access-token',
        )

    assert exc_info.value.status_code == 401
    stored_hash = await auth_db.scalar(
        select(PortalRefreshToken.token_hash).where(PortalRefreshToken.id == refresh_record.id)
    )
    assert stored_hash == auth_sessions.hash_token(rotated.refresh_token)


@pytest.mark.asyncio
async def test_sessions_list_removes_inactive_and_oldest_excess_sessions(auth_db, monkeypatch, client):
    monkeypatch.setattr(auth_sessions, 'AUTH_MAX_ACTIVE_SESSIONS', 3)
    now = utcnow()
    auth_db.add_all([
        PortalRefreshToken(
            id=100 + offset,
            user_id=1,
            token_hash=f'active-{offset}',
            expires_at=now + timedelta(days=10),
            last_used_at=now - timedelta(hours=offset),
            created_at=now - timedelta(days=offset),
        )
        for offset in range(5)
    ])
    auth_db.add_all([
        PortalRefreshToken(
            id=200,
            user_id=1,
            token_hash='expired',
            expires_at=now - timedelta(seconds=1),
            last_used_at=now - timedelta(days=40),
            created_at=now - timedelta(days=40),
        ),
    ])
    await auth_db.commit()

    bearer = create_access_token(1, 'owner', 0, 100)
    response = await client.get('/auth/sessions', headers={'Authorization': f'Bearer {bearer}'})
    removed_session = await client.get(
        '/auth/me',
        headers={'Authorization': f'Bearer {create_access_token(1, "owner", 0, 104)}'},
    )
    kept_session = await client.get(
        '/auth/me',
        headers={'Authorization': f'Bearer {create_access_token(1, "owner", 0, 100)}'},
    )

    assert response.status_code == 200
    assert [item['id'] for item in response.json()['data']] == [100, 101, 102]
    remaining_ids = list((await auth_db.scalars(
        select(PortalRefreshToken.id)
        .where(PortalRefreshToken.user_id == 1)
        .order_by(PortalRefreshToken.id)
    )).all())
    assert remaining_ids == [100, 101, 102]
    assert removed_session.status_code == 401
    assert kept_session.status_code == 200


@pytest.mark.asyncio
async def test_logout_needs_csrf_and_then_ends_the_session_everywhere(auth_db, monkeypatch, client):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)

    login = await client.post('/auth/login', json={'email': 'admin@example.com', 'password': 'Admin12345!'})
    assert login.status_code == 200

    missing_csrf = await client.post('/auth/logout')
    bearer_without_csrf = await client.post(
        '/auth/logout',
        headers={'Authorization': 'Bearer not-a-valid-session-choice'},
    )
    assert client.cookies.get(ACCESS_COOKIE_NAME)
    assert client.cookies.get(REFRESH_COOKIE_NAME, path='/auth')
    assert await _session_count(auth_db) == 1

    csrf = client.cookies.get(AUTH_CSRF_COOKIE_NAME)
    logout = await client.post('/auth/logout', headers={'X-CSRF-Token': csrf})

    assert missing_csrf.status_code == 403
    assert bearer_without_csrf.status_code == 403
    assert logout.status_code == 200
    assert not client.cookies.get(ACCESS_COOKIE_NAME)
    assert not client.cookies.get(REFRESH_COOKIE_NAME, path='/auth')
    assert not client.cookies.get(REFRESH_COOKIE_NAME, path='/api/auth')
    assert not client.cookies.get(AUTH_CSRF_COOKIE_NAME)
    cleared = _refresh_set_cookies(logout)
    assert set(cleared) == {'/auth', '/api/auth'}
    assert all(any(a.startswith('max-age=0') for a in attrs) for _, attrs in cleared.values())
    assert await _session_count(auth_db) == 0


@pytest.mark.asyncio
async def test_logout_with_the_token_another_tab_just_rotated_still_ends_the_session(auth_db, monkeypatch, client):
    """Tab B presses «Выйти» while tab A's refresh is out: the rotation's answer must not bring back a live session."""
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    login = await client.post('/auth/login', json={'email': 'admin@example.com', 'password': 'Admin12345!'})
    assert login.status_code == 200
    before_rotation = client.cookies.get(REFRESH_COOKIE_NAME, path='/auth')
    rotated = await client.post('/auth/refresh', headers={'X-CSRF-Token': client.cookies.get(AUTH_CSRF_COOKIE_NAME)})
    assert rotated.status_code == 200
    csrf = client.cookies.get(AUTH_CSRF_COOKIE_NAME)

    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as stale_tab:
        logout = await stale_tab.post(
            '/auth/logout',
            headers={
                'Cookie': f'{REFRESH_COOKIE_NAME}={before_rotation}; {AUTH_CSRF_COOKIE_NAME}={csrf}',
                'X-CSRF-Token': csrf,
            },
        )
    me_with_rotated_cookies = await client.get('/auth/me')

    assert logout.status_code == 200
    assert await _session_count(auth_db) == 0
    assert me_with_rotated_cookies.status_code == 401


def _refresh_set_cookies(response):
    """Parsed Set-Cookie headers of the refresh cookie: {path: (value, attribute set without the path)}."""
    parsed = {}
    for header in response.headers.get_list('set-cookie'):
        name, _, rest = header.partition(';')
        if not name.startswith(f'{REFRESH_COOKIE_NAME}='):
            continue
        attributes = {part.strip().lower() for part in rest.split(';')}
        path = next(part[len('path='):] for part in attributes if part.startswith('path='))
        attributes = {part for part in attributes if not part.startswith('path=')}
        parsed[path] = (name.split('=', 1)[1], attributes)
    return parsed


@pytest.mark.asyncio
async def test_login_sets_the_refresh_cookie_on_the_direct_and_proxied_auth_paths(auth_db, client):
    login = await client.post('/auth/login', json={'email': 'admin@example.com', 'password': 'Admin12345!'})

    cookies = _refresh_set_cookies(login)
    assert set(cookies) == {'/auth', '/api/auth'}
    # One token, one set of attributes: a path-specific difference would be a security hole on one of the two.
    assert cookies['/auth'] == cookies['/api/auth']
    assert 'httponly' in cookies['/auth'][1]


@pytest.mark.asyncio
async def test_refresh_works_for_a_client_that_only_holds_the_proxied_cookie(auth_db):
    """Behind /api the browser sends the /api/auth cookie and never the /auth one."""
    override_db = session_override(auth_db)

    app.dependency_overrides[api.get_async_db] = override_db
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url='http://test') as client:
        login = await client.post('/auth/login', json={'email': 'admin@example.com', 'password': 'Admin12345!'})
        proxied_token = _refresh_set_cookies(login)['/api/auth'][0]
        csrf = client.cookies.get(AUTH_CSRF_COOKIE_NAME)
    async with AsyncClient(transport=transport, base_url='http://test') as proxied_client:
        refresh = await proxied_client.post(
            '/auth/refresh',
            headers={
                'Cookie': f'{REFRESH_COOKIE_NAME}={proxied_token}; {AUTH_CSRF_COOKIE_NAME}={csrf}',
                'X-CSRF-Token': csrf,
            },
        )

    assert refresh.status_code == 200
    rotated = _refresh_set_cookies(refresh)
    assert set(rotated) == {'/auth', '/api/auth'}
    assert rotated['/auth'] == rotated['/api/auth']
    assert rotated['/auth'][0] != proxied_token


async def _session_count(db):
    return await db.scalar(select(func.count()).select_from(PortalRefreshToken))


@pytest.mark.asyncio
async def test_logout_all_ends_every_session_and_invalidates_issued_access_tokens(auth_db, monkeypatch, client):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    for _ in range(2):
        login = await client.post('/auth/login', json={'email': 'admin@example.com', 'password': 'Admin12345!'})
        assert login.status_code == 200
    assert await _session_count(auth_db) == 2
    version_before = await auth_db.scalar(select(PortalUser.token_version).where(PortalUser.id == 1)) or 0

    csrf = client.cookies.get(AUTH_CSRF_COOKIE_NAME)
    logout_all = await client.post('/auth/logout-all', headers={'X-CSRF-Token': csrf})

    assert logout_all.status_code == 200
    assert await _session_count(auth_db) == 0
    assert await auth_db.scalar(select(PortalUser.token_version).where(PortalUser.id == 1)) > version_before


@pytest.mark.asyncio
async def test_a_replayed_refresh_token_ends_the_session_even_though_the_request_fails(auth_db, monkeypatch, client):
    """The route answers 401, which rolls back the request's session: the deletion has to be committed before it."""
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    login = await client.post('/auth/login', json={'email': 'admin@example.com', 'password': 'Admin12345!'})
    assert login.status_code == 200
    stolen = client.cookies.get(REFRESH_COOKIE_NAME, path='/auth')
    rotated = await client.post('/auth/refresh', headers={'X-CSRF-Token': client.cookies.get(AUTH_CSRF_COOKIE_NAME)})
    assert rotated.status_code == 200
    row = await _session_row(auth_db)
    row.rotated_at = utcnow() - auth_sessions.REFRESH_ROTATION_GRACE - timedelta(seconds=1)
    await auth_db.commit()
    csrf = client.cookies.get(AUTH_CSRF_COOKIE_NAME)

    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as thief:
        replay = await thief.post(
            '/auth/refresh',
            headers={'Cookie': f'{REFRESH_COOKIE_NAME}={stolen}; {AUTH_CSRF_COOKIE_NAME}={csrf}', 'X-CSRF-Token': csrf},
        )

    assert replay.status_code == 401
    assert await _session_count(auth_db) == 0


@pytest.mark.asyncio
async def test_cookie_mutation_requires_csrf_but_bearer_does_not(auth_db, monkeypatch):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)

    override_db = session_override(auth_db)

    app.dependency_overrides[api.get_async_db] = override_db
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url='http://test') as cookie_client:
        login = await cookie_client.post(
            '/auth/login',
            json={'email': 'admin@example.com', 'password': 'Admin12345!'},
        )
        assert login.status_code == 200
        missing_csrf = await cookie_client.post(
            '/auth/change-password',
            json={'current_password': 'Admin12345!', 'new_password': 'Changed12345!'},
        )
        cookie_bearer = await issue_access_token(auth_db, 1, 'owner')
        bearer_with_cookies_without_csrf = await cookie_client.post(
            '/auth/change-password',
            headers={'Authorization': f'Bearer {cookie_bearer}'},
            json={'current_password': 'Admin12345!', 'new_password': 'CookieBearer12345!'},
        )
        csrf = cookie_client.cookies.get(AUTH_CSRF_COOKIE_NAME)
        with_csrf = await cookie_client.post(
            '/auth/change-password',
            headers={'X-CSRF-Token': csrf},
            json={'current_password': 'Admin12345!', 'new_password': 'Changed12345!'},
        )

    # Fresh database fixture is not available inside the same test, so restore
    # the original password before verifying Bearer behavior.
    admin = (await auth_db.execute(select(PortalUser).where(PortalUser.id == 1))).scalar_one()
    admin.password_hash = hash_password('Admin12345!')
    admin.token_version = 0
    await auth_db.commit()

    token = await issue_access_token(auth_db, 1, 'owner')
    async with AsyncClient(transport=transport, base_url='http://test') as bearer_client:
        bearer = await bearer_client.post(
            '/auth/change-password',
            headers={'Authorization': f'Bearer {token}'},
            json={'current_password': 'Admin12345!', 'new_password': 'Bearer12345!'},
        )

    assert missing_csrf.status_code == 403
    assert bearer_with_cookies_without_csrf.status_code == 403
    assert with_csrf.status_code == 200
    assert bearer.status_code == 200


@pytest.mark.asyncio
async def test_me_reports_the_manual_fact_scope(auth_db, monkeypatch, client):
    """The portal draws the reviews / additional-OPZ tabs from this field alone."""
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    for user_id, position in ((9101, 'Администратор'), (9102, 'Барбер')):
        auth_db.add(
            PortalUser(
                id=user_id,
                portal_account_id=1,
                email=f'staff{user_id}@example.com',
                password_hash=hash_password('Staff12345!'),
                full_name=f'Staff {user_id}',
                role='barber',
                is_active=True,
                email_verified_at=utcnow(),
                created_at=utcnow(),
            )
        )
        auth_db.add(
            Staff(
                id=user_id,
                name=f'Staff {user_id}',
                position=position,
                company_id=1,
                fired=0,
                portal_user_id=user_id,
            )
        )
    auth_db.add(PortalUserBranch(user_id=9101, company_id=1))
    auth_db.add(PortalUserBranch(user_id=9102, company_id=1))
    await auth_db.commit()

    payloads = {}
    for user_id, role in (
        (1, 'owner'),
        (2, 'manager'),
        (3, 'branch_admin'),
        (9101, 'admin'),
        (9102, 'barber'),
    ):
        response = await client.get(
            '/auth/me',
            headers={'Authorization': f'Bearer {await issue_access_token(auth_db, user_id, role)}'},
        )
        assert response.status_code == 200
        payloads[user_id] = response.json()['data']

    # Every branch-level role answers the same way, without touching the staff tables.
    assert [payloads[user_id]['manual_fact_scope'] for user_id in (1, 2, 3)] == ['branch'] * 3
    assert [payloads[user_id]['staff_id'] for user_id in (1, 2, 3)] == [None] * 3
    assert payloads[9101]['manual_fact_scope'] == 'self'
    assert payloads[9101]['staff_id'] == 9101
    # A barber has nothing to enter: both manual metrics are administrator ones.
    assert payloads[9102]['manual_fact_scope'] == 'none'


@pytest.mark.asyncio
async def test_me_ignores_a_staff_row_outside_the_assigned_branches(auth_db, monkeypatch, client):
    """The tabs and the endpoints must answer the same question.

    A provisioned employee keeps the CRM staff row of a branch they were moved away from
    (portal_staff_sync keeps it alive on purpose). That row is out of their branch scope, so
    it may not open a tab the editors would then refuse to fill.
    """
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    auth_db.add(
        PortalUser(
            id=9103,
            portal_account_id=1,
            email='moved@example.com',
            password_hash=hash_password('Staff12345!'),
            full_name='Moved administrator',
            role='barber',
            is_active=True,
            email_verified_at=utcnow(),
            created_at=utcnow(),
        )
    )
    # The CRM row of the branch they left: still an administrator, still not fired.
    auth_db.add(
        Staff(id=9103, name='Moved', position='Администратор', company_id=1, fired=0, portal_user_id=9103)
    )
    # The row the portal created in the branch they were moved to.
    auth_db.add(
        Staff(id=9203, name='Moved', position='barber', company_id=2, fired=0, portal_user_id=9103,
              source_type='portal')
    )
    auth_db.add(PortalUserBranch(user_id=9103, company_id=2))
    await auth_db.commit()

    headers = {'Authorization': f'Bearer {await issue_access_token(auth_db, 9103, "barber")}'}
    me = await client.get('/auth/me', headers=headers)
    editor = await client.get('/dashboard/plan/reviews_fact', params={'day': '2025-01-15'}, headers=headers)
    summary = await get_summary(
        client,
        params={'start_date': '2025-01-01', 'end_date': '2025-01-31'},
        headers=headers,
    )

    assert me.status_code == 200
    assert me.json()['data']['manual_fact_scope'] == 'none'
    # The self-scope clamp must land on the row inside the assigned branch, not on the
    # stale one the CRM keeps alive — otherwise the whole dashboard answers 'unknown staff_id'.
    assert me.json()['data']['staff_id'] == 9203
    assert summary.status_code == 200
    # Whatever /auth/me promises, the editor must agree: no rows out of branch scope.
    assert editor.status_code == 200
    assert editor.json()['data']['rows'] == []


@pytest.mark.asyncio
async def test_delete_session_is_scoped_to_the_owning_user(auth_db, monkeypatch, client):
    """DELETE /sessions/{id} must not let one user revoke another user's session."""
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    now = utcnow()
    victim_session = PortalRefreshToken(
        id=501,
        user_id=1,
        token_hash='victim-session-hash',
        expires_at=now + timedelta(days=10),
        last_used_at=now,
        created_at=now,
    )
    auth_db.add(victim_session)
    await auth_db.commit()

    attacker_token = await issue_access_token(auth_db, 2, 'manager')  # a different user
    owner_token = await issue_access_token(auth_db, 1, 'owner')  # the session's actual owner
    attack = await client.delete('/auth/sessions/501', headers={'Authorization': f'Bearer {attacker_token}'})
    still_present = await auth_db.scalar(
        select(func.count()).select_from(PortalRefreshToken).where(PortalRefreshToken.id == 501)
    )
    own_delete = await client.delete('/auth/sessions/501', headers={'Authorization': f'Bearer {owner_token}'})

    assert attack.status_code == 404
    assert still_present == 1
    assert own_delete.status_code == 200
    removed = await auth_db.scalar(
        select(func.count()).select_from(PortalRefreshToken).where(PortalRefreshToken.id == 501)
    )
    assert removed == 0


# ---------- AUTH-9: comparisons that cannot raise ----------

def test_secure_equals_accepts_non_ascii_and_missing_input():
    from sync_security import secure_equals, validate_sync_token

    assert secure_equals('secret', 'secret') is True
    assert secure_equals('secrét', 'secret') is False
    assert secure_equals(None, 'secret') is False
    assert secure_equals('секрет', 'секрет') is True
    with pytest.raises(HTTPException) as exc_info:
        validate_sync_token('é', 'configured')
    assert exc_info.value.status_code == 401


@pytest.mark.parametrize('cookie_token', ['é', 'another-token'])
def test_csrf_check_answers_403_for_a_header_that_differs_from_the_cookie(cookie_token):
    # Non-ASCII must not crash the comparison into a 500. Headers is case-insensitive, as the real request is.
    class _Req:
        method = 'POST'
        cookies = {ACCESS_COOKIE_NAME: 'x', AUTH_CSRF_COOKIE_NAME: cookie_token}
        headers = Headers({AUTH_CSRF_HEADER_NAME: 'abc'})

    with pytest.raises(HTTPException) as exc_info:
        auth_sessions.enforce_csrf(_Req())
    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == 'CSRF token missing or invalid'

    _Req.cookies = {ACCESS_COOKIE_NAME: 'x', AUTH_CSRF_COOKIE_NAME: 'abc'}
    auth_sessions.enforce_csrf(_Req())


async def _issue(auth_db, user_id: int = 1):
    user = await auth_db.get(PortalUser, user_id)
    issued = await auth_sessions.issue_session(auth_db, user, _request(), access_token_fn=lambda *_: 'a')
    await auth_db.commit()
    return issued.refresh_token


async def _rotate(auth_db, raw: str):
    _, issued = await auth_sessions.rotate_session(
        auth_db, raw, _request(), access_token_fn=lambda *_: 'a'
    )
    await auth_db.commit()
    return issued.refresh_token


async def _session_row(auth_db):
    await auth_db.rollback()
    return (await auth_db.scalars(select(PortalRefreshToken))).one()


@pytest.mark.asyncio
async def test_refresh_accepts_the_previous_token_once_more_within_the_grace_window(auth_db):
    first = await _issue(auth_db)
    second = await _rotate(auth_db, first)
    # The response carrying `second` was lost: the client retries with `first`.
    third = await _rotate(auth_db, first)

    assert third not in (first, second)
    # The lost-response token is gone, the one the client holds works.
    with pytest.raises(HTTPException):
        await _rotate(auth_db, second)
    assert await _rotate(auth_db, third)


@pytest.mark.asyncio
async def test_refresh_replay_after_the_grace_window_revokes_the_session(auth_db, caplog):
    first = await _issue(auth_db)
    second = await _rotate(auth_db, first)
    row = await _session_row(auth_db)
    row.rotated_at = utcnow() - auth_sessions.REFRESH_ROTATION_GRACE - timedelta(seconds=1)
    await auth_db.commit()

    # The `yclients` logger does not propagate to root (see api.py), so attach the capture handler directly.
    auth_logger = logging.getLogger('yclients.auth')
    auth_logger.addHandler(caplog.handler)
    try:
        with caplog.at_level(logging.WARNING, logger='yclients.auth'):
            with pytest.raises(HTTPException) as exc_info:
                await _rotate(auth_db, first)
    finally:
        auth_logger.removeHandler(caplog.handler)

    assert exc_info.value.status_code == 401
    assert (await auth_db.scalar(select(func.count()).select_from(PortalRefreshToken))) == 0
    assert [record for record in caplog.records if record.name == 'yclients.auth']
    assert first not in caplog.text and second not in caplog.text
    # The thief's rotated token died with the session.
    with pytest.raises(HTTPException):
        await _rotate(auth_db, second)


@pytest.mark.asyncio
async def test_refresh_rotation_stops_at_the_absolute_session_age(auth_db, monkeypatch):
    monkeypatch.setattr(auth_sessions, 'AUTH_SESSION_MAX_AGE_DAYS', 90)
    now = utcnow()
    auth_db.add_all([
        PortalRefreshToken(
            id=701, user_id=1, token_hash=auth_sessions.hash_token('too-old'),
            expires_at=now + timedelta(days=10), last_used_at=now, created_at=now - timedelta(days=91),
        ),
        PortalRefreshToken(
            id=702, user_id=1, token_hash=auth_sessions.hash_token('nearly-old'),
            expires_at=now + timedelta(days=10), last_used_at=now, created_at=now - timedelta(days=80),
        ),
    ])
    await auth_db.commit()

    with pytest.raises(HTTPException) as exc_info:
        await _rotate(auth_db, 'too-old')
    assert exc_info.value.status_code == 401
    assert await auth_db.get(PortalRefreshToken, 701) is None

    await _rotate(auth_db, 'nearly-old')
    row = await auth_db.get(PortalRefreshToken, 702)
    await auth_db.refresh(row)
    # Sliding expiry would be 30 days out; the cap is 10 days out.
    assert abs((row.expires_at - (row.created_at + timedelta(days=90))).total_seconds()) < 1


@pytest.mark.asyncio
async def test_issue_session_never_expires_past_the_absolute_cap(auth_db, monkeypatch):
    monkeypatch.setattr(auth_sessions, 'AUTH_SESSION_MAX_AGE_DAYS', 7)
    await _issue(auth_db)
    row = await _session_row(auth_db)
    assert abs((row.expires_at - (row.created_at + timedelta(days=7))).total_seconds()) < 1


@pytest.mark.asyncio
async def test_refresh_route_retries_with_the_previous_cookie_within_grace(auth_db, client):
    assert (
        await client.post('/auth/login', json={'email': 'admin@example.com', 'password': 'Admin12345!'})
    ).status_code == 200
    first_refresh = client.cookies.get(REFRESH_COOKIE_NAME, path='/auth')
    csrf = client.cookies.get(AUTH_CSRF_COOKIE_NAME)
    assert (await client.post('/auth/refresh', headers={'X-CSRF-Token': csrf})).status_code == 200
    client.cookies.set(REFRESH_COOKIE_NAME, first_refresh, path='/auth')
    csrf = client.cookies.get(AUTH_CSRF_COOKIE_NAME)
    retry = await client.post('/auth/refresh', headers={'X-CSRF-Token': csrf})
    assert retry.status_code == 200


# The contract: every other route answers 401 to a caller without credentials. A new public route
# has to be added here on purpose; a route left open by accident fails the walk below.

PUBLIC_PATHS = {
    '/health',
    '/health/ready',
    '/openapi.json',
    '/docs',
    '/docs/oauth2-redirect',  # static page FastAPI registers beside /docs; no docs outside development
    '/redoc',
    '/auth/register',
    '/auth/login',
    '/auth/demo-login',
    '/auth/refresh',
    '/auth/logout',
    '/auth/verify-email',
    '/auth/forgot-password',
    '/auth/reset-password',
    '/auth/connect-request',
    '/dashboard/auth/register',
    '/dashboard/auth/login',
    '/dashboard/auth/demo-login',
    '/dashboard/auth/refresh',
    '/dashboard/auth/logout',
    '/dashboard/auth/verify-email',
    '/dashboard/auth/forgot-password',
    '/dashboard/auth/reset-password',
    '/dashboard/auth/connect-request',
}


@pytest.mark.asyncio
async def test_every_route_but_the_public_ones_demands_credentials(auth_db, monkeypatch, client):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    monkeypatch.setattr('auth_deps.API_KEY', '')

    protected = []
    answers = {}
    for route in app.routes:
        path = getattr(route, 'path', None)
        if path is None:
            continue
        url = re.sub(r'\{[^}]+\}', '1', path)
        for method in sorted(set(route.methods) - {'HEAD', 'OPTIONS'}):
            if path in PUBLIC_PATHS:
                continue
            response = await client.request(method, url)
            protected.append((method, path))
            answers[(method, path)] = response.status_code
    # The public pair that does not need a body: still open, with no credentials at all.
    health = await client.get('/health')
    logout = await client.post('/auth/logout')

    assert len(protected) > 40
    assert {key: code for key, code in answers.items() if code != 401} == {}
    assert health.status_code == 200
    # A client with an expired session can still clear its cookies.
    assert logout.status_code == 200
    # Every public path is a real route: a stale entry would hide the contract drifting.
    assert PUBLIC_PATHS <= {getattr(route, 'path', None) for route in app.routes}
    # The gate itself opens nothing beyond the contract: a handler with its own auth would still answer 401
    # for a path wrongly added to OPEN_PATHS, so the walk above could not notice it.
    from open_paths import OPEN_PATHS

    assert OPEN_PATHS <= PUBLIC_PATHS
