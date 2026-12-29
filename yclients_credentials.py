"""Encrypted YClients credentials storage and lookup helpers."""

from __future__ import annotations

import base64
import hashlib
import logging
import os
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from typing import Iterable
from zoneinfo import ZoneInfo

import jwt
from cryptography.fernet import Fernet
from sqlalchemy import delete, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from clock import utcnow
from config import (
    DEFAULT_BRANCH_TIMEZONE,
    IS_PRODUCTION,
    PORTAL_CREDENTIALS_ENCRYPTION_KEY,
    PORTAL_CREDENTIALS_ENCRYPTION_KEY_OLD,
)
from models import Company, YClientsCredential, YClientsCredentialCompany

logger = logging.getLogger('yclients.credentials')
# A YClients JWT lives a year at most and is replaced by hand in the developer cabinet: a month of notice.
APP_TOKEN_EXPIRY_WARNING = timedelta(days=30)


class CredentialsConfigError(RuntimeError):
    """Raised when credentials encryption is not configured."""


# Sanitized message for any router surfacing CredentialsConfigError to a client — the raw
# exception text names the missing env var, which is an operational detail no caller (a
# self-registering owner included) should see.
CREDENTIAL_STORAGE_FAILED_DETAIL = 'Credential storage is not configured'


@dataclass(frozen=True)
class YClientsCredentialValue:
    id: int | None
    title: str
    # The secrets stay out of repr(): a value that ends up in a log line or a traceback must not carry them.
    partner_token: str = field(repr=False)
    login: str = field(repr=False)
    password: str = field(repr=False)
    company_ids: tuple[int, ...] = ()
    portal_account_id: int | None = None
    # Set on a credential of the JWT scheme: it is then the only secret, the three above are empty and unused.
    app_token: str | None = field(default=None, repr=False)


def app_token_expiry(token: str) -> datetime | None:
    """When a YClients JWT stops working (naive UTC), read from its `exp` claim with the signature unchecked.

    The signature is YClients' to check; the date only feeds the «token is about to expire» warning.
    """
    try:
        # Unverified on purpose (the scanner's finding is accepted): there is no key to check YClients' signature
        # with, and nothing is granted by this claim — it only dates a reminder. The marker works only as the
        # line right above the call.
        # nosemgrep: python.jwt.security.unverified-jwt-decode.unverified-jwt-decode
        claims = jwt.decode(token, options={'verify_signature': False})
    except jwt.PyJWTError:
        return None
    expires = claims.get('exp')
    if isinstance(expires, bool) or not isinstance(expires, int | float):
        return None
    try:
        return datetime.fromtimestamp(expires, UTC).replace(tzinfo=None)
    except (OverflowError, OSError, ValueError):
        return None


def _expires_soon(expires_at: datetime | None) -> bool:
    return expires_at is not None and expires_at - utcnow() <= APP_TOKEN_EXPIRY_WARNING


def app_token_expires_soon(credential: YClientsCredential) -> bool:
    """Whether the stored token is within the warning window of its expiry (or already past it)."""
    return bool(credential.app_token_encrypted) and _expires_soon(credential.app_token_expires_at)


def app_token_expiry_notice(credential: YClientsCredentialValue) -> str | None:
    """Line for the sync log and its notification while the token is in the warning window; None otherwise.

    The sync is the only thing that runs every hour: without this line the owner would learn about an expired
    token from the first failed run.
    """
    expires_at = app_token_expiry(credential.app_token) if credential.app_token else None
    if not _expires_soon(expires_at):
        return None
    # The same calendar day the portal shows next to the credential (web/src/timestamps.js, BRANCH_TIME_ZONE).
    shown = expires_at.replace(tzinfo=UTC).astimezone(ZoneInfo(DEFAULT_BRANCH_TIMEZONE))
    return (
        f'Токен приложения YClients «{credential.title}» действует до {shown:%d.%m.%Y} — '
        'выпустите новый в кабинете разработчика и сохраните его в портале'
    )


def has_login_secrets(credential: YClientsCredential) -> bool:
    """Whether the credential can still work the old way: partner token, login and password are all stored."""
    return bool(
        credential.partner_token_encrypted and credential.login_encrypted and credential.password_encrypted
    )


@lru_cache(maxsize=4)
def _fernet_from_key(raw_key: str) -> Fernet:
    if not raw_key:
        raise CredentialsConfigError('PORTAL_CREDENTIALS_ENCRYPTION_KEY is not configured')
    try:
        return Fernet(raw_key.encode('utf-8'))
    except Exception:
        derived = base64.urlsafe_b64encode(hashlib.sha256(raw_key.encode('utf-8')).digest())
        return Fernet(derived)


def _looks_generated(raw_key: str) -> bool:
    """A 256-bit hex string (`openssl rand -hex 32`) is already full-entropy; the fallback hash is harmless there."""
    return len(raw_key) >= 64 and all(char in '0123456789abcdefABCDEF' for char in raw_key)


def warn_if_passphrase_keys() -> None:
    """Log (never the key itself) when a production key is not a Fernet key and falls back to a bare SHA-256.

    An unsalted hash of a low-entropy passphrase can be brute-forced offline from a database dump;
    a generated Fernet key cannot. Only a warning: changing the key means re-encrypting every stored secret.
    """
    if not IS_PRODUCTION:
        return
    for name, raw_key in (
        ('PORTAL_CREDENTIALS_ENCRYPTION_KEY', PORTAL_CREDENTIALS_ENCRYPTION_KEY),
        ('PORTAL_CREDENTIALS_ENCRYPTION_KEY_OLD', PORTAL_CREDENTIALS_ENCRYPTION_KEY_OLD),
    ):
        if not raw_key or _looks_generated(raw_key):
            continue
        try:
            Fernet(raw_key.encode('utf-8'))
        except Exception:
            logger.warning(
                '%s is not a urlsafe-base64 32-byte Fernet key; the SHA-256 passphrase fallback is in use. '
                'Generate one with Fernet.generate_key() and re-encrypt the stored credentials.',
                name,
            )


warn_if_passphrase_keys()


def _fernet() -> Fernet:
    return _fernet_from_key(
        os.getenv('PORTAL_CREDENTIALS_ENCRYPTION_KEY', PORTAL_CREDENTIALS_ENCRYPTION_KEY).strip()
    )


def _old_fernet() -> Fernet | None:
    raw_key = os.getenv('PORTAL_CREDENTIALS_ENCRYPTION_KEY_OLD', PORTAL_CREDENTIALS_ENCRYPTION_KEY_OLD).strip()
    if not raw_key:
        return None
    return _fernet_from_key(raw_key)


def encrypt_secret(value: str) -> str:
    return _fernet().encrypt(value.encode('utf-8')).decode('ascii')


def _encrypted_or_none(value: str) -> str | None:
    return encrypt_secret(value) if value else None


def _decrypt_secret_with_source(value: str) -> tuple[str, bool]:
    encrypted = value.encode('ascii')
    try:
        return _fernet().decrypt(encrypted).decode('utf-8'), False
    except Exception:
        old = _old_fernet()
        if old is None:
            raise
        return old.decrypt(encrypted).decode('utf-8'), True


def decrypt_secret(value: str) -> str:
    decrypted, _needs_reencrypt = _decrypt_secret_with_source(value)
    return decrypted


def credential_payload(
    credential: YClientsCredential,
    company_ids: Iterable[int],
) -> dict:
    return {
        'id': credential.id,
        'source_type': 'yclients',
        'portal_account_id': credential.portal_account_id,
        'title': credential.title,
        'is_active': bool(credential.is_active),
        'company_ids': sorted(int(item) for item in company_ids),
        'has_partner_token': bool(credential.partner_token_encrypted),
        'has_login': bool(credential.login_encrypted),
        'has_password': bool(credential.password_encrypted),
        'has_app_token': bool(credential.app_token_encrypted),
        'app_token_expires_at': (
            credential.app_token_expires_at.isoformat() if credential.app_token_expires_at else None
        ),
        'app_token_expires_soon': app_token_expires_soon(credential),
        'last_used_at': credential.last_used_at.isoformat() if credential.last_used_at else None,
        'last_error_at': credential.last_error_at.isoformat() if credential.last_error_at else None,
        'last_error': credential.last_error,
        'needs_reauth': bool(credential.needs_reauth),
        'created_at': credential.created_at.isoformat() if credential.created_at else None,
        'updated_at': credential.updated_at.isoformat() if credential.updated_at else None,
    }


def decrypted_credential(
    credential: YClientsCredential,
    company_ids: Iterable[int] = (),
) -> YClientsCredentialValue:
    if credential.app_token_encrypted:
        # The JWT works alone, so the old three are not read: a key they can no longer be decrypted with (a rotated
        # one, a copy of the base without the production key) does not stop a credential that has moved on.
        app_token, app_old = _decrypt_secret_with_source(credential.app_token_encrypted)
        if app_old:
            credential.app_token_encrypted = encrypt_secret(app_token)
            credential.updated_at = utcnow()
            _reencrypt_login_secrets(credential)
        return YClientsCredentialValue(
            id=credential.id,
            title=credential.title,
            partner_token='',
            login='',
            password='',
            company_ids=tuple(sorted(int(item) for item in company_ids)),
            portal_account_id=credential.portal_account_id,
            app_token=app_token,
        )
    partner_token, partner_old = _decrypt_secret_with_source(credential.partner_token_encrypted)
    login, login_old = _decrypt_secret_with_source(credential.login_encrypted)
    password, password_old = _decrypt_secret_with_source(credential.password_encrypted)
    if partner_old or login_old or password_old:
        credential.partner_token_encrypted = encrypt_secret(partner_token)
        credential.login_encrypted = encrypt_secret(login)
        credential.password_encrypted = encrypt_secret(password)
        credential.updated_at = utcnow()
    return YClientsCredentialValue(
        id=credential.id,
        title=credential.title,
        partner_token=partner_token,
        login=login,
        password=password,
        company_ids=tuple(sorted(int(item) for item in company_ids)),
        portal_account_id=credential.portal_account_id,
    )


def _reencrypt_login_secrets(credential: YClientsCredential) -> None:
    """Move the unused login of a token credential to the current key, as far as it can still be read.

    They are the way back to the old scheme: left under the old key, they would be lost when that key is retired.
    A secret that cannot be decrypted stays as it is — the token works without it.
    """
    for column in ('partner_token_encrypted', 'login_encrypted', 'password_encrypted'):
        stored = getattr(credential, column)
        if not stored:
            continue
        try:
            value, under_old_key = _decrypt_secret_with_source(stored)
        except Exception:
            continue
        if under_old_key:
            setattr(credential, column, encrypt_secret(value))


def _record_decrypt_failure(credential: YClientsCredential, exc: Exception) -> None:
    credential.needs_reauth = True
    credential.last_error_at = utcnow()
    credential.last_error = f'Decrypt failed: {exc.__class__.__name__}'
    credential.updated_at = utcnow()


def load_active_credentials_sync(
    db: Session,
    portal_account_id: int | None = None,
) -> list[YClientsCredentialValue]:
    """Return decrypted active credentials with their assigned company ids."""
    stmt = select(YClientsCredential).where(YClientsCredential.is_active.is_(True))
    if portal_account_id is not None:
        stmt = stmt.where(YClientsCredential.portal_account_id == portal_account_id)
    credentials = db.execute(stmt.order_by(YClientsCredential.id.asc())).scalars().all()
    if not credentials:
        return []

    credential_ids = [credential.id for credential in credentials]
    rows = db.execute(
        select(
            YClientsCredentialCompany.credential_id,
            YClientsCredentialCompany.company_id,
        ).where(YClientsCredentialCompany.credential_id.in_(credential_ids))
    ).all()
    companies_by_credential: dict[int, list[int]] = {}
    for credential_id, company_id in rows:
        companies_by_credential.setdefault(int(credential_id), []).append(int(company_id))
    values: list[YClientsCredentialValue] = []
    for credential in credentials:
        try:
            values.append(decrypted_credential(credential, companies_by_credential.get(int(credential.id), [])))
        except Exception as exc:
            _record_decrypt_failure(credential, exc)
    db.commit()
    return values


def _active_assignments_stmt(company_ids: list[int]):
    return (
        select(
            YClientsCredentialCompany.company_id,
            YClientsCredentialCompany.credential_id,
            YClientsCredential,
        )
        .join(YClientsCredential, YClientsCredential.id == YClientsCredentialCompany.credential_id)
        .where(
            YClientsCredentialCompany.company_id.in_(company_ids),
            YClientsCredential.is_active.is_(True),
        )
    )


async def load_credentials_for_companies_async(
    db: AsyncSession,
    company_ids: Iterable[int],
) -> dict[int, YClientsCredentialValue]:
    normalized_company_ids = [int(item) for item in dict.fromkeys(company_ids)]
    if not normalized_company_ids:
        return {}

    assignments = (await db.execute(_active_assignments_stmt(normalized_company_ids))).all()

    result: dict[int, YClientsCredentialValue] = {}
    for company_id, _credential_id, credential in assignments:
        try:
            result[int(company_id)] = decrypted_credential(credential, [int(company_id)])
        except Exception as exc:
            _record_decrypt_failure(credential, exc)
    # decrypted_credential()/_record_decrypt_failure() stage in-place bookkeeping (rotated-key
    # re-encryption, needs_reauth) that is otherwise silently discarded:
    # this is a request-scoped AsyncSession (get_async_db() only closes it, never commits), and
    # its one caller chain (yclients_analytics.fetch_record_stats <- dashboard_service's
    # appointments-breakdown/summary read path) never writes anything else on it, so committing
    # here cannot flush unrelated pending state. Mirrors load_credentials_for_companies_sync below.
    #
    # Best-effort: this commit is the only write in this read path's call chain (see above), so
    # a failure here has nothing else to take down with it. Catching it keeps a DB hiccup from
    # turning fetch_record_stats's designed graceful degradation (falls back to local counts /
    # "unavailable") into an unhandled 500 — losing the bookkeeping once is strictly no worse
    # than the pre-fix behaviour, which never persisted it at all.
    #
    # A guard on db.new/db.dirty/db.deleted was tried here and does NOT work: this function
    # runs its own select() first, whose autoflush moves any caller's pending object out of
    # db.new before the check could see it, so the guard passes and commits the very thing it
    # was meant to block (a test caught this). Detecting already-flushed foreign work needs a
    # separate session for the bookkeeping, which is the real fix if a mutating caller ever
    # appears. Until then the caller chain is pinned by
    # tests/test_yclients_credentials.py::test_only_the_read_path_loads_credentials_async,
    # so adding a caller is a conscious act rather than a silent one. Note what that pins and
    # what it does not: it fixes the callers of this function and of fetch_record_stats, which
    # stops a new entry point appearing unnoticed, but the property that actually makes the
    # commit safe is that the whole REQUEST is write-free, and that is decided by the endpoint.
    # A mutating endpoint that also renders a summary would still flush its partial work here.
    try:
        await db.commit()
    except SQLAlchemyError as exc:
        logger.warning('Credential bookkeeping commit failed: %s', exc.__class__.__name__)
        try:
            await db.rollback()
        except SQLAlchemyError as rollback_exc:
            # Guarded for the same reason sync_worker guards its retention rollback: the
            # likeliest cause of the failed commit is a dead connection, which is also when
            # rollback() raises. Unguarded it would escape this handler and turn
            # fetch_record_stats's designed graceful degradation into a 500 -- exactly what
            # catching the commit was for.
            logger.warning(
                'Credential bookkeeping rollback failed: %s', rollback_exc.__class__.__name__
            )
    return result


def load_credentials_for_companies_sync(
    db: Session,
    company_ids: Iterable[int],
) -> dict[int, YClientsCredentialValue]:
    normalized_company_ids = [int(item) for item in dict.fromkeys(company_ids)]
    if not normalized_company_ids:
        return {}

    assignments = db.execute(_active_assignments_stmt(normalized_company_ids)).all()

    result: dict[int, YClientsCredentialValue] = {}
    for company_id, _credential_id, credential in assignments:
        try:
            result[int(company_id)] = decrypted_credential(credential, [int(company_id)])
        except Exception as exc:
            _record_decrypt_failure(credential, exc)
    db.commit()
    return result


async def active_branch_holders(db: AsyncSession, portal_account_id: int, company_ids: list[int]) -> dict[int, str]:
    """Title of the tenant's active credential that holds each of the branches; other branches are left out."""
    if not company_ids:
        return {}
    rows = await db.execute(
        select(YClientsCredentialCompany.company_id, YClientsCredential.title)
        .join(YClientsCredential, YClientsCredential.id == YClientsCredentialCompany.credential_id)
        .where(
            YClientsCredential.portal_account_id == portal_account_id,
            YClientsCredential.is_active.is_(True),
            YClientsCredentialCompany.company_id.in_(company_ids),
        )
    )
    return {company_id: title for company_id, title in rows.all()}


async def set_credential_companies(
    db: AsyncSession,
    credential_id: int,
    company_ids: list[int],
) -> None:
    if company_ids:
        existing = (await db.execute(select(Company.id).where(Company.id.in_(company_ids)))).scalars().all()
        missing = set(company_ids) - set(existing)
        if missing:
            raise ValueError(f'Unknown company ids: {sorted(missing)}')

    await db.execute(
        delete(YClientsCredentialCompany).where(
            YClientsCredentialCompany.credential_id == credential_id
        )
    )
    if company_ids:
        await db.execute(
            delete(YClientsCredentialCompany).where(
                YClientsCredentialCompany.company_id.in_(company_ids)
            )
        )
    for company_id in sorted(set(company_ids)):
        db.add(YClientsCredentialCompany(credential_id=credential_id, company_id=int(company_id)))


async def list_credential_payloads(
    db: AsyncSession,
    portal_account_id: int | None = None,
) -> list[dict]:
    stmt = select(YClientsCredential)
    if portal_account_id is not None:
        stmt = stmt.where(YClientsCredential.portal_account_id == portal_account_id)
    credentials = (await db.execute(stmt.order_by(YClientsCredential.id.asc()))).scalars().all()
    assignments = (
        await db.execute(
            select(
                YClientsCredentialCompany.credential_id,
                YClientsCredentialCompany.company_id,
            ).where(YClientsCredentialCompany.credential_id.in_([credential.id for credential in credentials]))
        )
    ).all()
    companies_by_credential: dict[int, list[int]] = {}
    for credential_id, company_id in assignments:
        companies_by_credential.setdefault(int(credential_id), []).append(int(company_id))
    return [
        credential_payload(credential, companies_by_credential.get(int(credential.id), []))
        for credential in credentials
    ]


def new_credential(
    portal_account_id: int,
    title: str,
    partner_token: str,
    login: str,
    password: str,
    is_active: bool = True,
    *,
    app_token: str | None = None,
) -> YClientsCredential:
    """A credential of either scheme: an application token alone, the old three secrets, or both (a way back)."""
    now = utcnow()
    app_token = (app_token or '').strip()
    return YClientsCredential(
        portal_account_id=portal_account_id,
        title=title.strip(),
        partner_token_encrypted=_encrypted_or_none(partner_token.strip()),
        login_encrypted=_encrypted_or_none(login.strip()),
        password_encrypted=_encrypted_or_none(password),
        app_token_encrypted=_encrypted_or_none(app_token),
        app_token_expires_at=app_token_expiry(app_token) if app_token else None,
        is_active=is_active,
        created_at=now,
        updated_at=now,
    )


def update_credential_secrets(
    credential: YClientsCredential,
    *,
    title: str | None = None,
    partner_token: str | None = None,
    login: str | None = None,
    password: str | None = None,
    app_token: str | None = None,
    is_active: bool | None = None,
) -> bool:
    """Change what is given; returns whether a stored secret changed.

    An empty `app_token` removes the stored one: the credential goes back to the login. The error state is cleared
    only by a change of the secrets the credential syncs by: removing a token that is not there, or a new login under
    a token that still fails, proves nothing about the next run.
    """
    login_changed = partner_token is not None or login is not None or password is not None
    token_changed = False
    if app_token is not None:
        app_token = app_token.strip()
        if app_token or credential.app_token_encrypted:
            credential.app_token_encrypted = _encrypted_or_none(app_token)
            credential.app_token_expires_at = app_token_expiry(app_token) if app_token else None
            token_changed = True
    if title is not None:
        credential.title = title.strip()
    if partner_token is not None:
        credential.partner_token_encrypted = encrypt_secret(partner_token.strip())
    if login is not None:
        credential.login_encrypted = encrypt_secret(login.strip())
    if password is not None:
        credential.password_encrypted = encrypt_secret(password)
    if is_active is not None:
        credential.is_active = bool(is_active)
    if token_changed or (login_changed and not credential.app_token_encrypted):
        credential.needs_reauth = False
        credential.last_error = None
        credential.last_error_at = None
    credential.updated_at = utcnow()
    return token_changed or login_changed


def _mark_credential_success(credential: YClientsCredential) -> None:
    now = utcnow()
    credential.last_used_at = now
    credential.needs_reauth = False
    credential.last_error = None
    credential.last_error_at = None
    credential.updated_at = now


def _mark_credential_failure(credential: YClientsCredential, error: str) -> None:
    now = utcnow()
    credential.needs_reauth = True
    credential.last_error_at = now
    credential.last_error = str(error)[:1000]
    credential.updated_at = now


def mark_credential_success_sync(db: Session, credential_id: int | None) -> None:
    if credential_id is None:
        return
    credential = db.get(YClientsCredential, credential_id)
    if credential is None:
        return
    _mark_credential_success(credential)
    db.commit()


def mark_credential_failure_sync(db: Session, credential_id: int | None, error: str) -> None:
    if credential_id is None:
        return
    credential = db.get(YClientsCredential, credential_id)
    if credential is None:
        return
    _mark_credential_failure(credential, error)
    db.commit()


async def mark_credential_success_async(db: AsyncSession, credential_id: int | None) -> None:
    if credential_id is None:
        return
    credential = await db.get(YClientsCredential, credential_id)
    if credential is None:
        return
    _mark_credential_success(credential)


async def mark_credential_failure_async(db: AsyncSession, credential_id: int | None, error: str) -> None:
    if credential_id is None:
        return
    credential = await db.get(YClientsCredential, credential_id)
    if credential is None:
        return
    _mark_credential_failure(credential, error)
