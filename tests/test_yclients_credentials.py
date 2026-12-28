from datetime import UTC, datetime

import jwt
import pytest
from cryptography.fernet import InvalidToken

from helpers import sqlite_session_with_system
from models import PortalAccount, YClientsCredential, YClientsCredentialCompany
from yclients_credentials import (
    YClientsCredentialValue,
    app_token_expiry_notice,
    credential_payload,
    decrypt_secret,
    decrypted_credential,
    encrypt_secret,
    load_active_credentials_sync,
    load_credentials_for_companies_async,
    load_credentials_for_companies_sync,
    mark_credential_failure_async,
    mark_credential_failure_sync,
    mark_credential_success_async,
    mark_credential_success_sync,
    new_credential,
    update_credential_secrets,
)


def _sync_credential_session():
    return sqlite_session_with_system([
        PortalAccount.__table__,
        YClientsCredential.__table__,
        YClientsCredentialCompany.__table__,
    ])


def _credential(**overrides) -> YClientsCredential:
    now = datetime(2026, 1, 1, 10, 0, 0)
    values = {
        'portal_account_id': 1,
        'title': 'Credential',
        'partner_token_encrypted': 'partner',
        'login_encrypted': 'login',
        'password_encrypted': 'password',
        'is_active': True,
        'needs_reauth': False,
        'created_at': now,
        'updated_at': now,
    }
    values.update(overrides)
    return YClientsCredential(**values)


@pytest.mark.parametrize('loader_name', ['active', 'companies'])
def test_sync_credential_loaders_persist_sanitized_decrypt_failures(monkeypatch, loader_name):
    monkeypatch.setenv('PORTAL_CREDENTIALS_ENCRYPTION_KEY', 'test-encryption-key')
    monkeypatch.setenv('PORTAL_CREDENTIALS_ENCRYPTION_KEY_OLD', '')
    seeded_at = datetime(2026, 1, 1, 10, 0, 0)
    with _sync_credential_session() as session:
        session.add(PortalAccount(id=1, label='Tenant', created_at=seeded_at))
        session.add(_credential(id=1, created_at=seeded_at, updated_at=seeded_at))
        session.add(YClientsCredentialCompany(credential_id=1, company_id=1))
        session.commit()

        result = (
            load_active_credentials_sync(session)
            if loader_name == 'active'
            else load_credentials_for_companies_sync(session, [1])
        )

        assert result == ([] if loader_name == 'active' else {})
        session.rollback()
        session.expire_all()
        saved = session.get(YClientsCredential, 1)
        assert saved.needs_reauth is True
        assert saved.last_error == 'Decrypt failed: InvalidToken'
        assert saved.last_error_at > seeded_at
        assert saved.updated_at >= saved.last_error_at


@pytest.mark.asyncio
async def test_async_credential_loader_persists_decrypt_failure(async_session, monkeypatch):
    """The async loader must commit its own bookkeeping, like its sync sibling does: its caller
    (get_async_db()) only closes the session, so an uncommitted needs_reauth flag or rotated-key
    re-encryption would otherwise be silently discarded on every request.
    """
    monkeypatch.setenv('PORTAL_CREDENTIALS_ENCRYPTION_KEY', 'test-encryption-key')
    monkeypatch.setenv('PORTAL_CREDENTIALS_ENCRYPTION_KEY_OLD', '')
    seeded_at = datetime(2026, 1, 1, 10, 0, 0)
    credential = _credential(id=1, created_at=seeded_at, updated_at=seeded_at)
    async_session.add(PortalAccount(id=1, label='Tenant', created_at=seeded_at))
    async_session.add(credential)
    async_session.add(YClientsCredentialCompany(credential_id=1, company_id=1))
    await async_session.commit()

    result = await load_credentials_for_companies_async(async_session, [1])

    assert result == {}
    assert credential.needs_reauth is True
    assert credential.last_error == 'Decrypt failed: InvalidToken'
    assert credential.last_error_at > seeded_at
    assert credential.updated_at >= credential.last_error_at

    # Durable, not merely staged in memory: a defensive rollback plus a fresh read from the
    # DB must still show the failure bookkeeping.
    await async_session.rollback()
    await async_session.refresh(credential)
    assert credential.needs_reauth is True
    assert credential.last_error == 'Decrypt failed: InvalidToken'
    assert credential.last_error_at > seeded_at
    assert credential.updated_at >= credential.last_error_at


def test_mark_credential_success_sync_clears_error_state():
    stale_error_at = datetime(2026, 1, 2, 10, 0, 0)
    with _sync_credential_session() as session:
        session.add(PortalAccount(id=1, label='Tenant', created_at=datetime(2026, 1, 1, 0, 0, 0)))
        session.add(_credential(id=1, needs_reauth=True, last_error='Auth failed', last_error_at=stale_error_at))
        session.commit()

        mark_credential_success_sync(session, 1)

        saved = session.get(YClientsCredential, 1)
        assert saved.needs_reauth is False
        assert saved.last_error is None
        assert saved.last_error_at is None
        assert saved.last_used_at is not None
        assert saved.updated_at is not None


def test_mark_credential_failure_sync_truncates_error_and_keeps_last_used_at():
    last_used_at = datetime(2026, 1, 2, 10, 0, 0)
    with _sync_credential_session() as session:
        session.add(PortalAccount(id=1, label='Tenant', created_at=datetime(2026, 1, 1, 0, 0, 0)))
        session.add(_credential(id=1, last_used_at=last_used_at))
        session.commit()

        mark_credential_failure_sync(session, 1, 'x' * 1205)

        saved = session.get(YClientsCredential, 1)
        assert saved.needs_reauth is True
        assert saved.last_error == 'x' * 1000
        assert saved.last_error_at is not None
        assert saved.last_used_at == last_used_at
        assert saved.updated_at is not None


@pytest.mark.asyncio
async def test_mark_credential_success_async_clears_error_state(async_session):
    stale_error_at = datetime(2026, 1, 2, 10, 0, 0)
    async_session.add(PortalAccount(id=1, label='Tenant', created_at=datetime(2026, 1, 1, 0, 0, 0)))
    async_session.add(_credential(id=1, needs_reauth=True, last_error='Auth failed', last_error_at=stale_error_at))
    await async_session.commit()

    await mark_credential_success_async(async_session, 1)

    saved = await async_session.get(YClientsCredential, 1)
    assert saved.needs_reauth is False
    assert saved.last_error is None
    assert saved.last_error_at is None
    assert saved.last_used_at is not None
    assert saved.updated_at is not None


@pytest.mark.asyncio
async def test_mark_credential_failure_async_truncates_error_and_keeps_last_used_at(async_session):
    last_used_at = datetime(2026, 1, 2, 10, 0, 0)
    async_session.add(PortalAccount(id=1, label='Tenant', created_at=datetime(2026, 1, 1, 0, 0, 0)))
    async_session.add(_credential(id=1, last_used_at=last_used_at))
    await async_session.commit()

    await mark_credential_failure_async(async_session, 1, 'x' * 1205)

    saved = await async_session.get(YClientsCredential, 1)
    assert saved.needs_reauth is True
    assert saved.last_error == 'x' * 1000
    assert saved.last_error_at is not None
    assert saved.last_used_at == last_used_at
    assert saved.updated_at is not None


def test_a_rotated_key_decrypts_through_the_old_key_and_the_stored_value_is_reencrypted(monkeypatch):
    monkeypatch.setenv('PORTAL_CREDENTIALS_ENCRYPTION_KEY', 'first-key')
    monkeypatch.setenv('PORTAL_CREDENTIALS_ENCRYPTION_KEY_OLD', '')
    credential = _credential(
        partner_token_encrypted=encrypt_secret('partner-1'),
        login_encrypted=encrypt_secret('login-1'),
        password_encrypted=encrypt_secret('password-1'),
    )
    old_token = credential.login_encrypted

    monkeypatch.setenv('PORTAL_CREDENTIALS_ENCRYPTION_KEY', 'second-key')
    with pytest.raises(InvalidToken):
        decrypt_secret(old_token)

    monkeypatch.setenv('PORTAL_CREDENTIALS_ENCRYPTION_KEY_OLD', 'first-key')
    value = decrypted_credential(credential)
    assert (value.partner_token, value.login, value.password) == ('partner-1', 'login-1', 'password-1')

    # Re-encrypted under the new key: it no longer needs the old one.
    monkeypatch.setenv('PORTAL_CREDENTIALS_ENCRYPTION_KEY_OLD', '')
    assert decrypt_secret(credential.login_encrypted) == 'login-1'


def _jwt(expires_at: datetime) -> str:
    """A token that expires at the given naive-UTC moment, as the portal stores it."""
    return jwt.encode({'exp': int(expires_at.replace(tzinfo=UTC).timestamp())}, 'k' * 32, algorithm='HS256')


def test_a_credential_with_an_application_token_is_read_without_its_login_secrets(monkeypatch):
    """The JWT works alone, so secrets the current key cannot open must not stop the credential.

    Catches the loader decrypting the old three anyway: after a key change (or on a copy of the base made with
    another key) every tenant that has already moved to the token would be skipped as «decrypt failed».
    """
    monkeypatch.setenv('PORTAL_CREDENTIALS_ENCRYPTION_KEY', 'first-key')
    monkeypatch.setenv('PORTAL_CREDENTIALS_ENCRYPTION_KEY_OLD', '')
    credential = _credential(
        partner_token_encrypted='sealed-with-another-key',
        login_encrypted='sealed-with-another-key',
        password_encrypted='sealed-with-another-key',
        app_token_encrypted=encrypt_secret('app-jwt'),
    )

    value = decrypted_credential(credential, [3, 1])

    assert value.app_token == 'app-jwt'
    assert (value.partner_token, value.login, value.password) == ('', '', '')
    assert value.company_ids == (1, 3)


def test_removing_the_application_token_returns_the_credential_to_its_login(monkeypatch):
    """The way back before YClients switches the old tokens off: an empty token, and the login is used again."""
    monkeypatch.setenv('PORTAL_CREDENTIALS_ENCRYPTION_KEY', 'first-key')
    expires_at = datetime(2027, 12, 27, 21, 0, 0)
    credential = new_credential(1, 'Main', 'partner-1', 'login-1', 'password-1', app_token=_jwt(expires_at))
    assert decrypted_credential(credential).app_token is not None
    credential.needs_reauth = True

    update_credential_secrets(credential, app_token='')

    value = decrypted_credential(credential)
    assert value.app_token is None
    assert (value.partner_token, value.login, value.password) == ('partner-1', 'login-1', 'password-1')
    assert credential.app_token_expires_at is None
    assert credential.needs_reauth is False


def test_a_token_only_credential_stores_no_login_secrets_and_knows_when_the_token_expires(monkeypatch):
    monkeypatch.setenv('PORTAL_CREDENTIALS_ENCRYPTION_KEY', 'first-key')
    expires_at = datetime(2027, 12, 27, 21, 0, 0)

    credential = new_credential(1, 'Main', '', '', '', app_token=_jwt(expires_at))

    payload = credential_payload(credential, [])
    assert (credential.partner_token_encrypted, credential.login_encrypted, credential.password_encrypted) == (
        None, None, None,
    )
    assert payload['has_app_token'] is True
    assert payload['has_login'] is False
    assert payload['app_token_expires_at'] == expires_at.isoformat()
    # A value that is not a JWT is still stored (YClients decides whether it works); it just has no known expiry.
    assert new_credential(1, 'Main', '', '', '', app_token='opaque').app_token_expires_at is None


def test_a_token_is_flagged_once_it_is_a_month_from_expiry_and_stays_flagged_after_it(monkeypatch):
    """The warning must come while there is still time to issue a new token, and must not vanish when it is too late."""
    monkeypatch.setenv('PORTAL_CREDENTIALS_ENCRYPTION_KEY', 'first-key')
    credential = new_credential(1, 'Main', '', '', '', app_token=_jwt(datetime(2027, 12, 27, 21, 0, 0)))

    def flagged_on(now: datetime) -> bool:
        monkeypatch.setattr('yclients_credentials.utcnow', lambda: now)
        return credential_payload(credential, [])['app_token_expires_soon']

    assert flagged_on(datetime(2027, 11, 20, 12, 0, 0)) is False
    assert flagged_on(datetime(2027, 12, 1, 12, 0, 0)) is True
    assert flagged_on(datetime(2028, 1, 5, 12, 0, 0)) is True
    # A credential that still logs in has no token to expire.
    assert credential_payload(new_credential(1, 'Old', 'p', 'l', 'pw'), [])['app_token_expires_soon'] is False


def test_a_rotated_key_moves_the_token_and_the_unused_login_behind_it_to_the_new_key(monkeypatch):
    """The login is the way back to the old scheme: left under the old key, it is lost when that key is retired,
    and removing the token then leaves a credential nothing can open."""
    monkeypatch.setenv('PORTAL_CREDENTIALS_ENCRYPTION_KEY', 'first-key')
    monkeypatch.setenv('PORTAL_CREDENTIALS_ENCRYPTION_KEY_OLD', '')
    credential = new_credential(1, 'Main', 'partner-1', 'login-1', 'password-1', app_token='app-jwt')

    monkeypatch.setenv('PORTAL_CREDENTIALS_ENCRYPTION_KEY', 'second-key')
    monkeypatch.setenv('PORTAL_CREDENTIALS_ENCRYPTION_KEY_OLD', 'first-key')
    assert decrypted_credential(credential).app_token == 'app-jwt'

    monkeypatch.setenv('PORTAL_CREDENTIALS_ENCRYPTION_KEY_OLD', '')
    assert decrypted_credential(credential).app_token == 'app-jwt'
    update_credential_secrets(credential, app_token='')
    value = decrypted_credential(credential)
    assert (value.partner_token, value.login, value.password) == ('partner-1', 'login-1', 'password-1')


def test_removing_a_token_that_is_not_there_leaves_a_failing_credential_marked_as_failing(monkeypatch):
    """Nothing changed, so nothing was fixed: the «needs re-authentication» mark is the only sign the owner has."""
    monkeypatch.setenv('PORTAL_CREDENTIALS_ENCRYPTION_KEY', 'first-key')
    credential = new_credential(1, 'Main', 'partner-1', 'login-1', 'password-1')
    credential.needs_reauth = True
    credential.last_error = 'YClients authentication failed'

    assert update_credential_secrets(credential, app_token='') is False

    assert (credential.needs_reauth, credential.last_error) == (True, 'YClients authentication failed')


def test_a_new_login_under_a_failing_token_leaves_the_credential_marked_as_failing(monkeypatch):
    """The credential syncs by its token; the login is only the way back. Editing it fixes nothing about the next
    run, and a cleared mark would hide a token that still needs replacing."""
    monkeypatch.setenv('PORTAL_CREDENTIALS_ENCRYPTION_KEY', 'first-key')
    credential = new_credential(1, 'Main', 'partner-1', 'login-1', 'password-1', app_token='jwt-1')
    credential.needs_reauth = True

    assert update_credential_secrets(credential, password='password-2') is True
    assert credential.needs_reauth is True

    assert update_credential_secrets(credential, app_token='jwt-2') is True
    assert credential.needs_reauth is False


def test_a_credential_value_does_not_print_its_secrets():
    """The value travels through the sync; one careless `print(credential)` or a traceback with locals must not put
    a year-long token into a log file."""
    value = YClientsCredentialValue(
        id=1, title='Main', partner_token='partner-secret', login='login-secret', password='password-secret',
        app_token='jwt-secret',
    )

    assert 'secret' not in repr(value)


def test_the_sync_notice_names_the_same_day_the_portal_shows(monkeypatch):
    """A token that expires at 21:00 UTC ends on the next calendar day in branch time, which is the day the list of
    credentials prints; two different dates for one token would send the owner to check which is right."""
    monkeypatch.setattr('yclients_credentials.utcnow', lambda: datetime(2027, 12, 20))
    credential = YClientsCredentialValue(
        id=1, title='Main', partner_token='', login='', password='', app_token=_jwt(datetime(2027, 12, 27, 21, 0, 0)),
    )

    assert '28.12.2027' in app_token_expiry_notice(credential)
