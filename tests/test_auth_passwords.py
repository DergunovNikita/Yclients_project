"""Registration, passwords and e-mail tokens."""

import asyncio
import threading
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select, update

from clock import utcnow
import auth_routes
from auth_sessions import REFRESH_COOKIE_NAME, replace_password
from auth_service import TOKEN_PURPOSE_RESET, create_email_token, hash_password
from conftest import issue_access_token
from config import AUTH_CSRF_COOKIE_NAME
from models import PortalEmailToken, PortalRefreshToken, PortalUser
from auth_helpers import _Api, _bearer


@pytest.mark.asyncio
async def test_register_requires_email_verification_before_login(auth_db, client, monkeypatch):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    monkeypatch.setattr('auth_routes.AUTH_PUBLIC_REGISTRATION_ENABLED', True)
    monkeypatch.setattr('auth_routes.AUTH_EMAIL_VERIFY_REQUIRED', True)
    sent = []

    def _capture_email(to_email, subject, body):
        sent.append((to_email, subject, body))

    monkeypatch.setattr('auth_service.send_auth_email', _capture_email)

    created = await client.post(
        '/auth/register',
        json={'email': 'newuser@example.com', 'password': 'NewUser123!', 'full_name': 'New'},
    )
    assert created.status_code == 200
    assert created.json()['message_key'] == 'register.verifySuccess'
    login = await client.post('/auth/login', json={'email': 'newuser@example.com', 'password': 'NewUser123!'})
    assert login.status_code == 403
    assert login.json()['detail'] == 'Email verification required'

    assert len(sent) == 1
    raw_token = sent[0][2].split('token=', 1)[1].split()[0]
    verified = await client.post('/auth/verify-email', json={'token': raw_token})
    assert verified.status_code == 200
    login_after_verify = await client.post(
        '/auth/login',
        json={'email': 'newuser@example.com', 'password': 'NewUser123!'},
    )
    assert login_after_verify.status_code == 200

    created_user = (
        await auth_db.execute(select(PortalUser).where(PortalUser.email == 'newuser@example.com'))
    ).scalar_one()
    assert created_user.role == 'owner'
    await auth_db.refresh(created_user)
    assert created_user.email_verified_at is not None
    assert created_user.portal_account_id is None


@pytest.mark.asyncio
async def test_register_email_failure_rolls_back_unverified_account(auth_db, monkeypatch, client):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    monkeypatch.setattr('auth_routes.AUTH_PUBLIC_REGISTRATION_ENABLED', True)
    monkeypatch.setattr('auth_routes.AUTH_EMAIL_VERIFY_REQUIRED', True)

    def _fail_email(*_args, **_kwargs):
        raise RuntimeError('smtp unavailable')

    monkeypatch.setattr('auth_service.send_auth_email', _fail_email)

    failed = await client.post(
        '/auth/register',
        json={'email': 'mailfail@example.com', 'password': 'MailFail123!', 'full_name': 'Mail Fail'},
    )
    retry = await client.post(
        '/auth/register',
        json={'email': 'mailfail@example.com', 'password': 'MailFail123!', 'full_name': 'Mail Fail'},
    )

    assert failed.status_code == 503
    assert failed.json()['detail'] == 'Email delivery failed'
    assert retry.status_code == 503
    assert await auth_db.scalar(
        select(func.count()).select_from(PortalUser).where(PortalUser.email == 'mailfail@example.com')
    ) == 0
    assert await auth_db.scalar(select(func.count()).select_from(PortalEmailToken)) == 0


@pytest.mark.asyncio
async def test_register_is_blocked_when_public_registration_disabled(auth_db, monkeypatch, client):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    monkeypatch.setattr('auth_routes.AUTH_PUBLIC_REGISTRATION_ENABLED', False)
    before_count = await auth_db.scalar(select(func.count()).select_from(PortalUser))

    new_email = await client.post(
        '/auth/register',
        json={'email': 'blocked@example.com', 'password': 'Blocked123!', 'full_name': 'Blocked'},
    )
    duplicate_email = await client.post(
        '/auth/register',
        json={'email': 'admin@example.com', 'password': 'Blocked123!', 'full_name': 'Blocked'},
    )
    dashboard_prefix = await client.post(
        '/dashboard/auth/register',
        json={'email': 'blocked2@example.com', 'password': 'Blocked123!', 'full_name': 'Blocked'},
    )

    after_count = await auth_db.scalar(select(func.count()).select_from(PortalUser))

    assert new_email.status_code == 403
    assert duplicate_email.status_code == 403
    assert dashboard_prefix.status_code == 403
    assert new_email.json()['detail'] == 'Public registration is disabled'
    assert duplicate_email.json()['detail'] == 'Public registration is disabled'
    assert after_count == before_count


@pytest.mark.asyncio
async def test_change_password_updates_hash_and_invalidates_old_password(auth_db, monkeypatch, client):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    token = await issue_access_token(auth_db, 2, 'manager')

    user = (await auth_db.execute(select(PortalUser).where(PortalUser.id == 2))).scalar_one()
    changed = await client.post(
        '/auth/change-password',
        headers={'Authorization': f'Bearer {token}'},
        json={'current_password': 'Manager12345!', 'new_password': 'NewManager123!'},
    )
    assert changed.status_code == 200

    await auth_db.refresh(user)
    assert user.password_changed_at is not None

    login_old = await client.post(
        '/auth/login',
        json={'email': 'manager@example.com', 'password': 'Manager12345!'},
    )
    assert login_old.status_code == 401

    login_new = await client.post(
        '/auth/login',
        json={'email': 'manager@example.com', 'password': 'NewManager123!'},
    )
    assert login_new.status_code == 200


@pytest.mark.asyncio
async def test_a_second_forgot_password_request_inside_the_smtp_round_trip_sends_no_second_mail(
    auth_db, client, monkeypatch
):
    """The cooldown stamp lands only after the SMTP round trip, so a request inside it must not send more mail."""
    sent = []
    in_smtp = threading.Event()
    release = threading.Event()

    def blocked_smtp(to_email, subject, body):
        in_smtp.set()
        release.wait(5)
        sent.append(to_email)

    monkeypatch.setattr('auth_service.send_auth_email', blocked_smtp)

    first = asyncio.create_task(client.post('/auth/forgot-password', json={'email': 'admin@example.com'}))
    for _ in range(500):
        if in_smtp.is_set():
            break
        await asyncio.sleep(0.01)
    assert in_smtp.is_set()
    second = await client.post('/auth/forgot-password', json={'email': 'admin@example.com'})
    release.set()
    first_response = await first

    assert (first_response.status_code, second.status_code) == (200, 200)
    assert sent == ['admin@example.com']


# ---------- password length: bcrypt only reads 72 bytes ----------

LONG_PASSWORD = 'Пароль' * 7  # 42 characters, 84 bytes: inside max_length, over the bcrypt limit


def test_verify_password_never_raises_on_long_input_or_a_broken_hash():
    from auth_service import verify_password

    stored = hash_password('Admin12345!')
    assert verify_password('Admin12345!', stored) is True
    assert verify_password('a' * 100, stored) is False
    assert verify_password(LONG_PASSWORD, stored) is False
    assert verify_password('Admin12345!', 'not-a-bcrypt-hash') is False


@pytest.mark.asyncio
async def test_login_with_over_long_password_is_401_for_known_and_unknown_email(auth_db, monkeypatch):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    async with _Api(auth_db) as client:
        known = await client.post('/auth/login', json={'email': 'admin@example.com', 'password': LONG_PASSWORD})
        unknown = await client.post('/auth/login', json={'email': 'nobody@example.com', 'password': LONG_PASSWORD})
        huge = await client.post('/auth/login', json={'email': 'admin@example.com', 'password': 'x' * 129})

    assert known.status_code == unknown.status_code == 401
    assert known.json() == unknown.json()
    assert huge.status_code == 422


@pytest.mark.asyncio
async def test_login_checks_a_dummy_hash_when_the_email_is_unknown(auth_db, monkeypatch):
    from auth_service import DUMMY_PASSWORD_HASH

    seen = []

    def record(password, password_hash):
        seen.append(password_hash)
        return False

    monkeypatch.setattr(auth_routes, 'verify_password', record)
    async with _Api(auth_db) as client:
        await client.post('/auth/login', json={'email': 'nobody@example.com', 'password': 'Whatever123!'})
        await client.post('/auth/login', json={'email': 'admin@example.com', 'password': 'Whatever123!'})

    assert seen[0] == DUMMY_PASSWORD_HASH
    assert seen[1] != DUMMY_PASSWORD_HASH


@pytest.mark.asyncio
async def test_a_password_change_that_lands_during_the_password_check_ends_that_login_too(auth_db, monkeypatch):
    """The check of the old password takes a quarter of a second; a change committed meanwhile leaves it no session."""

    async def check_while_the_password_changes(check, *args):
        await auth_db.execute(
            update(PortalUser)
            .where(PortalUser.id == 1)
            .values(password_hash=hash_password('Changed12345!'), token_version=PortalUser.token_version + 1)
            .execution_options(synchronize_session=False)
        )
        return check(*args)

    monkeypatch.setattr(auth_routes, 'asyncio', SimpleNamespace(to_thread=check_while_the_password_changes))
    async with _Api(auth_db) as client:
        login = await client.post('/auth/login', json={'email': 'admin@example.com', 'password': 'Admin12345!'})

    assert login.status_code == 401
    assert await auth_db.scalar(select(func.count()).select_from(PortalRefreshToken)) == 0


@pytest.mark.asyncio
async def test_every_password_entry_point_rejects_over_long_passwords_with_422(auth_db, monkeypatch):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    monkeypatch.setattr(auth_routes, 'AUTH_PUBLIC_REGISTRATION_ENABLED', True)
    reset_token = await create_email_token(auth_db, 1, TOKEN_PURPOSE_RESET)
    async with _Api(auth_db) as client:
        register = await client.post(
            '/auth/register', json={'email': 'long@example.com', 'password': LONG_PASSWORD}
        )
        reset = await client.post('/auth/reset-password', json={'token': reset_token, 'password': LONG_PASSWORD})
        change = await client.post(
            '/auth/change-password',
            headers=await _bearer(auth_db, 1, 'owner'),
            json={'current_password': 'Admin12345!', 'new_password': LONG_PASSWORD},
        )
        create = await client.post(
            '/auth/admin/users',
            headers=await _bearer(auth_db, 1, 'owner'),
            json={'email': 'created@example.com', 'password': LONG_PASSWORD, 'role': 'manager', 'company_ids': [1]},
        )
        # The longest ASCII password bcrypt can take in full is still accepted.
        ok = await client.post(
            '/auth/admin/users',
            headers=await _bearer(auth_db, 1, 'owner'),
            json={'email': 'fits@example.com', 'password': 'a' * 72, 'role': 'manager', 'company_ids': [1]},
        )

    for response in (register, reset, change, create):
        assert response.status_code == 422
        assert 'bytes' in response.text
    assert ok.status_code == 200
    # The rejected reset did not spend the token.
    assert await auth_db.scalar(
        select(PortalEmailToken.used_at).where(PortalEmailToken.user_id == 1)
    ) is None


# ---------- AUTH-5: e-mail tokens are single-use and only the newest one lives ----------

@pytest.mark.asyncio
async def test_email_token_is_single_use(auth_db):
    from auth_service import consume_email_token

    raw = await create_email_token(auth_db, 1, TOKEN_PURPOSE_RESET)
    first = await consume_email_token(auth_db, raw, TOKEN_PURPOSE_RESET)
    second = await consume_email_token(auth_db, raw, TOKEN_PURPOSE_RESET)

    assert first is not None and first.id == 1
    assert second is None


@pytest.mark.asyncio
async def test_a_failure_after_spending_the_token_does_not_burn_it(auth_db):
    from auth_service import consume_email_token

    raw = await create_email_token(auth_db, 1, TOKEN_PURPOSE_RESET)
    assert await consume_email_token(auth_db, raw, TOKEN_PURPOSE_RESET) is not None
    await auth_db.rollback()  # what closing the request session does when the follow-up write fails

    assert await consume_email_token(auth_db, raw, TOKEN_PURPOSE_RESET) is not None


@pytest.mark.asyncio
async def test_email_token_purpose_expiry_and_inactive_user_are_refused(auth_db):
    from auth_service import consume_email_token

    raw = await create_email_token(auth_db, 1, TOKEN_PURPOSE_RESET)
    assert await consume_email_token(auth_db, raw, 'verify') is None

    await auth_db.execute(
        PortalEmailToken.__table__.update().where(PortalEmailToken.user_id == 1).values(expires_at=utcnow())
    )
    await auth_db.commit()
    assert await consume_email_token(auth_db, raw, TOKEN_PURPOSE_RESET) is None

    fresh = await create_email_token(auth_db, 2, TOKEN_PURPOSE_RESET)
    manager = await auth_db.get(PortalUser, 2)
    manager.is_active = False
    await auth_db.commit()
    assert await consume_email_token(auth_db, fresh, TOKEN_PURPOSE_RESET) is None
    # A refused consume leaves the token untouched.
    assert await auth_db.scalar(select(PortalEmailToken.used_at).where(PortalEmailToken.user_id == 2)) is None


@pytest.mark.asyncio
async def test_issuing_a_new_token_invalidates_older_ones_of_the_same_purpose(auth_db):
    from auth_service import consume_email_token

    old_reset = await create_email_token(auth_db, 1, TOKEN_PURPOSE_RESET)
    verify = await create_email_token(auth_db, 1, 'verify')
    other_user = await create_email_token(auth_db, 2, TOKEN_PURPOSE_RESET)
    new_reset = await create_email_token(auth_db, 1, TOKEN_PURPOSE_RESET)

    assert await consume_email_token(auth_db, old_reset, TOKEN_PURPOSE_RESET) is None
    assert await consume_email_token(auth_db, new_reset, TOKEN_PURPOSE_RESET) is not None
    assert await consume_email_token(auth_db, verify, 'verify') is not None
    assert await consume_email_token(auth_db, other_user, TOKEN_PURPOSE_RESET) is not None


@pytest.mark.asyncio
async def test_successful_reset_invalidates_the_other_reset_tokens(auth_db, monkeypatch):
    from auth_service import hash_token

    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    raw = await create_email_token(auth_db, 1, TOKEN_PURPOSE_RESET)
    # A second live token can only come from another path than create_email_token.
    auth_db.add(
        PortalEmailToken(
            user_id=1,
            token_hash=hash_token('stray-reset-token-1234'),
            purpose=TOKEN_PURPOSE_RESET,
            expires_at=utcnow() + timedelta(hours=1),
            created_at=utcnow(),
        )
    )
    await auth_db.commit()
    async with _Api(auth_db) as client:
        reset = await client.post('/auth/reset-password', json={'token': raw, 'password': 'Changed12345!'})
        replay = await client.post('/auth/reset-password', json={'token': raw, 'password': 'Another12345!'})
        stray = await client.post(
            '/auth/reset-password', json={'token': 'stray-reset-token-1234', 'password': 'Another12345!'}
        )

    assert reset.status_code == 200
    assert replay.status_code == 400
    assert stray.status_code == 400


@pytest.mark.asyncio
async def test_change_password_invalidates_outstanding_reset_tokens(auth_db, monkeypatch):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    raw = await create_email_token(auth_db, 1, TOKEN_PURPOSE_RESET)
    async with _Api(auth_db) as client:
        changed = await client.post(
            '/auth/change-password',
            headers=await _bearer(auth_db, 1, 'owner'),
            json={'current_password': 'Admin12345!', 'new_password': 'Changed12345!'},
        )
        reset = await client.post('/auth/reset-password', json={'token': raw, 'password': 'Another12345!'})

    assert changed.status_code == 200
    assert reset.status_code == 400


# ---------- AUTH-4: SMTP leaves the event loop ----------

@pytest.mark.asyncio
async def test_email_is_sent_off_the_event_loop_thread(auth_db, monkeypatch):
    import threading

    import auth_service

    sent_from = []
    monkeypatch.setattr(auth_service, 'send_auth_email', lambda *args: sent_from.append(threading.get_ident()))
    user = await auth_db.get(PortalUser, 1)
    await auth_service.send_password_reset_email(auth_db, user)
    await auth_service.send_account_invite_email(auth_db, user)

    assert len(sent_from) == 2
    assert threading.get_ident() not in sent_from


@pytest.mark.asyncio
async def test_invite_link_outlives_a_reset_link(auth_db, monkeypatch):
    """An invite is read whenever the person gets to their mail; two hours would expire it overnight."""
    import auth_service

    monkeypatch.setattr(auth_service, 'send_auth_email', lambda to, subject, body: None)
    user = await auth_db.get(PortalUser, 1)

    async def live_token_hours() -> float:
        token = (
            await auth_db.execute(
                select(PortalEmailToken)
                .where(PortalEmailToken.user_id == 1, PortalEmailToken.used_at.is_(None))
                .order_by(PortalEmailToken.id.desc())
            )
        ).scalars().first()
        return (token.expires_at - token.created_at).total_seconds() / 3600

    await auth_service.send_password_reset_email(auth_db, user)
    reset_hours = await live_token_hours()
    await auth_service.send_account_invite_email(auth_db, user)
    invite_hours = await live_token_hours()

    assert reset_hours < invite_hours


@pytest.mark.asyncio
async def test_replace_password_makes_old_refresh_token_unusable(auth_db, monkeypatch):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    async with _Api(auth_db) as client:
        login = await client.post('/auth/login', json={'email': 'admin@example.com', 'password': 'Admin12345!'})
        assert login.status_code == 200
        assert client.cookies.get(REFRESH_COOKIE_NAME, path='/auth')

        user = (await auth_db.execute(select(PortalUser).where(PortalUser.id == 1))).scalar_one()
        version_before = user.token_version or 0
        await replace_password(auth_db, user, hash_password('Replaced12345!'))
        await auth_db.commit()

        refreshed = await client.post(
            '/auth/refresh', headers={'X-CSRF-Token': client.cookies.get(AUTH_CSRF_COOKIE_NAME)}
        )

    await auth_db.refresh(user)
    assert user.token_version > version_before
    assert user.password_changed_at is not None
    assert refreshed.status_code == 401


# ---------- AUTH-19: the password CLI signs the user out everywhere ----------

def test_set_portal_password_script_revokes_sessions(monkeypatch):
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    import set_portal_password

    # One shared connection, so the attached `system` schema survives between sessions.
    engine = create_engine('sqlite:///:memory:', poolclass=StaticPool, connect_args={'check_same_thread': False})
    with engine.begin() as conn:
        conn.execute(text("ATTACH DATABASE ':memory:' AS system"))
        PortalUser.__table__.create(conn)
        PortalRefreshToken.__table__.create(conn)
        PortalEmailToken.__table__.create(conn)
    factory = sessionmaker(engine, expire_on_commit=False)
    with factory() as session:
        session.add(
            PortalUser(
                id=1,
                portal_account_id=None,
                email='cli@example.com',
                password_hash=hash_password('OldPassword123!'),
                role='platform_admin',
                is_active=True,
                token_version=4,
                created_at=utcnow(),
            )
        )
        session.add(
            PortalRefreshToken(
                user_id=1,
                token_hash='h' * 64,
                expires_at=utcnow() + timedelta(days=1),
                created_at=utcnow(),
            )
        )
        session.add(
            PortalEmailToken(
                user_id=1,
                token_hash='r' * 64,
                purpose='reset',
                expires_at=utcnow() + timedelta(hours=2),
                created_at=utcnow(),
            )
        )
        session.commit()

    class _Database:
        def test_connection(self):
            return True

        def get_db(self):
            return factory()

    monkeypatch.setattr(set_portal_password, 'init_database', lambda *args: _Database())
    monkeypatch.setattr(
        'sys.argv', ['set_portal_password', '--email', 'CLI@example.com', '--password', 'NewPassword123!']
    )
    assert set_portal_password.main() == 0

    with factory() as session:
        user = session.get(PortalUser, 1)
        assert user.token_version == 5
        assert user.password_changed_at is not None
        assert session.scalar(select(func.count()).select_from(PortalRefreshToken)) == 0
        assert session.scalar(select(PortalEmailToken).where(PortalEmailToken.used_at.is_(None))) is None
    from auth_service import verify_password

    assert verify_password('NewPassword123!', user.password_hash)

    monkeypatch.setattr('sys.argv', ['set_portal_password', '--email', 'cli@example.com', '--password', LONG_PASSWORD])
    assert set_portal_password.main() == 2
