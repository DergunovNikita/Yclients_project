"""YClients credential administration: create, list, update, delete, and test.

Mounted into the admin router (`auth_admin_routes.py`) via `router.include_router(...)`,
so every URL stays under both `/auth/...` and `/dashboard/auth/...` (see api.py) unchanged.
"""

from __future__ import annotations

import asyncio
from typing import NoReturn

from fastapi import APIRouter, Body, Depends, Header, HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api_types import MAX_BODY_ITEMS, Int32Id
from auth_deps import forbid_demo, require_roles
from auth_hierarchy import CREDENTIAL_ADMIN_ROLES, PLATFORM_ADMIN_ROLE
from auth_scope import (
    PORTAL_ACCOUNT_HEADER_REQUIRED_DETAIL,
    TENANT_ACCOUNT_REQUIRED_DETAIL,
    require_known_portal_account,
)
from auth_service import load_portal_account_branch_ids
from data_sources import (
    APP_NOT_CONNECTED_DETAIL,
    DATA_SOURCE_FAILED_DETAIL,
    SOURCE_YCLIENTS,
    SourceSecrets,
    authenticated_adapter_from_payload,
    normalize_source_type,
)
from database import get_async_db
from models import Company, PortalUser, YClientsCredential, YClientsCredentialCompany
from portal_audit import log_portal_audit
from yclients_credentials import (
    CREDENTIAL_STORAGE_FAILED_DETAIL,
    CredentialsConfigError,
    active_branch_holders,
    decrypted_credential,
    has_login_secrets,
    list_credential_payloads,
    mark_credential_failure_async,
    mark_credential_success_async,
    new_credential,
    set_credential_companies,
    update_credential_secrets,
)

router = APIRouter()
CREDENTIAL_PAYLOAD_INVALID_DETAIL = 'Invalid credential request'
CREDENTIAL_TEST_FAILED_DETAIL = DATA_SOURCE_FAILED_DETAIL
CREDENTIAL_DECRYPT_FAILED_DETAIL = 'Stored credentials could not be decrypted'
CREDENTIAL_SOURCE_UNSUPPORTED_DETAIL = 'Unsupported credential source type'
CREDENTIAL_WITHOUT_SECRETS_DETAIL = 'The credential would be left without an application token or a login'
# Followed by the quoted titles of the credentials that hold the branches.
BRANCHES_HELD_DETAIL = 'Branches already belong to an active credential, update it or switch it off first:'
# Followed by the YClients ids of the branches: the owner connects the application to them in YClients.
APP_NOT_CONNECTED_TO_DETAIL = 'The application is not connected to branches:'


class YClientsCredentialCreateRequest(SourceSecrets):
    source_type: str = Field(default=SOURCE_YCLIENTS, min_length=1, max_length=32)
    title: str = Field(min_length=1, max_length=255)
    portal_account_id: Int32Id | None = None
    is_active: bool = True
    company_ids: list[Int32Id] = Field(default_factory=list, max_length=MAX_BODY_ITEMS)


class YClientsCredentialTestRequest(SourceSecrets):
    """Body of the unsaved-credentials check; a bad body is answered with a generic 400, not a 422."""

    model_config = ConfigDict(extra='forbid')

    source_type: str | None = Field(default=None, min_length=1, max_length=32)


class YClientsCredentialUpdateRequest(BaseModel):
    source_type: str | None = Field(default=None, min_length=1, max_length=32)
    title: str | None = Field(default=None, min_length=1, max_length=255)
    portal_account_id: Int32Id | None = None
    partner_token: str | None = Field(default=None, min_length=1, max_length=4096)
    login: str | None = Field(default=None, min_length=1, max_length=255)
    password: str | None = Field(default=None, min_length=1, max_length=255)
    # An empty string removes the stored token: the credential goes back to its login (the way back before YClients
    # switches the old scheme off).
    app_token: str | None = Field(default=None, max_length=4096)
    is_active: bool | None = None
    company_ids: list[Int32Id] | None = Field(default=None, max_length=MAX_BODY_ITEMS)

    @field_validator('app_token')
    @classmethod
    def _only_an_empty_string_removes(cls, value: str | None) -> str | None:
        if value and not value.strip():
            raise ValueError('app_token is blank')
        return value


async def _load_credential(
    db: AsyncSession,
    credential_id: int,
    actor: PortalUser,
    active_portal_account_id: int | None,
) -> YClientsCredential:
    credential = (
        await db.execute(select(YClientsCredential).where(YClientsCredential.id == credential_id))
    ).scalar_one_or_none()
    if credential is None:
        raise HTTPException(status_code=404, detail='YClients credentials not found')
    if actor.role == PLATFORM_ADMIN_ROLE:
        if active_portal_account_id is None:
            raise HTTPException(status_code=400, detail=PORTAL_ACCOUNT_HEADER_REQUIRED_DETAIL)
        if credential.portal_account_id != active_portal_account_id:
            raise HTTPException(status_code=404, detail='YClients credentials not found')
    elif credential.portal_account_id != actor.portal_account_id:
        raise HTTPException(status_code=404, detail='YClients credentials not found')
    return credential


def _credential_account_id(actor: PortalUser, requested: int | None = None) -> int:
    if actor.role == PLATFORM_ADMIN_ROLE:
        if requested is None:
            raise HTTPException(status_code=400, detail='portal_account_id is required')
        return requested
    if actor.portal_account_id is None:
        raise HTTPException(status_code=403, detail=TENANT_ACCOUNT_REQUIRED_DETAIL)
    if requested is not None and requested != actor.portal_account_id:
        raise HTTPException(status_code=403, detail='Cannot manage credentials for another tenant')
    return actor.portal_account_id


async def _validated_credential_account_id(
    db: AsyncSession,
    actor: PortalUser,
    requested: int | None = None,
) -> int:
    portal_account_id = _credential_account_id(actor, requested)
    if actor.role == PLATFORM_ADMIN_ROLE:
        await require_known_portal_account(
            db, portal_account_id, status_code=404, detail='Portal account not found'
        )
    return portal_account_id


async def _record_credential_failure(
    db: AsyncSession,
    *,
    actor: PortalUser,
    action: str,
    portal_account_id: int | None,
    target_id: int | None = None,
    error_type: str | None = None,
    reason: str | None = None,
    source_type: str | None = None,
    requested_portal_account_id: int | None = None,
) -> None:
    """Audit a failed credential action and commit it, so the row survives the error that follows.

    Whatever the failed action had flushed (branches materialized before the credential could be stored) is
    rolled back first: only the audit row is committed.
    """
    actor_id = actor.id
    await db.rollback()
    metadata: dict = {'success': False}
    if source_type is not None:
        metadata['source_type'] = source_type
    if error_type is not None:
        metadata['error_type'] = error_type
    if reason is not None:
        metadata['reason'] = reason
    if requested_portal_account_id is not None:
        metadata['requested_portal_account_id'] = requested_portal_account_id
    await log_portal_audit(
        db,
        actor_user_id=actor_id,
        portal_account_id=portal_account_id,
        action=action,
        target_type='yclients_credential',
        target_id=target_id,
        metadata=metadata,
    )
    await db.commit()


async def _raise_credential_failure(
    db: AsyncSession,
    actor: PortalUser,
    action: str,
    exc: Exception,
    *,
    detail: str = CREDENTIAL_TEST_FAILED_DETAIL,
    **audit_fields,
) -> NoReturn:
    """Audit the failure and answer with a sanitized detail: the exception text can carry secrets or internals."""
    await _record_credential_failure(
        db, actor=actor, action=action, error_type=exc.__class__.__name__, **audit_fields
    )
    status_code = exc.status_code if isinstance(exc, HTTPException) else 500
    raise HTTPException(status_code=status_code, detail=detail) from exc


def _own_detail(exc: Exception) -> str | None:
    """The detail of a refusal that names its own cause; None when it must be masked as a failed check.

    A 409 says which locations another tenant already holds, and an application that is not connected to a branch
    is not a wrong token: answered as an authentication failure, either would send the caller to fix the wrong thing.
    """
    if not isinstance(exc, HTTPException):
        return None
    detail = str(exc.detail)
    if exc.status_code == 409 or detail == APP_NOT_CONNECTED_DETAIL or detail.startswith(APP_NOT_CONNECTED_TO_DETAIL):
        return detail
    return None


def _not_connected_reason(exc: Exception) -> str | None:
    """The audit reason of a refusal about the application's connection: without it the row reads like a bad token."""
    detail = str(exc.detail) if isinstance(exc, HTTPException) else ''
    if detail == APP_NOT_CONNECTED_DETAIL or detail.startswith(APP_NOT_CONNECTED_TO_DETAIL):
        return 'application_not_connected'
    return None


async def _credential_company_ids(db: AsyncSession, credential_id: int) -> list[int]:
    rows = await db.execute(
        select(YClientsCredentialCompany.company_id).where(YClientsCredentialCompany.credential_id == credential_id)
    )
    return list(rows.scalars())


async def _require_token_sees_branches(
    db: AsyncSession,
    actor: PortalUser,
    adapter,
    company_ids: list[int],
    **failure,
) -> None:
    """Refuse (400, audited) a token whose application is not connected to every branch the credential syncs.

    YClients accepts such a token, and each run would then fail on those branches with 403 while the credential
    looks healthy; the answer names the branches, so the owner knows where to press «Подключить». The answer also
    tells whether a branch exists, so the caller checks first that the branches are the tenant's own
    (`_validate_credential_companies`).
    """
    if not company_ids:
        return
    try:
        external_ids = (
            await db.execute(
                select(Company.external_id).where(Company.id.in_(company_ids), Company.external_id.is_not(None))
            )
        ).scalars().all()
        if not external_ids:
            return
        visible = {item.company_id for item in await asyncio.to_thread(adapter.list_branches)}
        hidden = sorted(set(external_ids) - visible)
        if hidden:
            raise HTTPException(status_code=400, detail=f'{APP_NOT_CONNECTED_TO_DETAIL} {hidden}')
    except Exception as exc:
        await _raise_credential_failure(
            db,
            actor,
            exc=exc,
            detail=_own_detail(exc) or CREDENTIAL_TEST_FAILED_DETAIL,
            reason=_not_connected_reason(exc),
            **failure,
        )


async def _require_branches_readable_by_token(
    db: AsyncSession,
    actor: PortalUser,
    credential: YClientsCredential,
    body: YClientsCredentialUpdateRequest,
) -> None:
    """Before an update is written: the token the credential will sync by reads the branches it will hold.

    A new token replaces the login from the next run on (the stored login is not tried), so YClients is asked about
    it and about every branch before anything is saved. A credential that keeps its token is asked only about the
    branches being added: an edit that adds none — a rename, switching it off, taking a branch away — must pass
    while YClients is down or the token has expired.
    """
    new_app_token = (body.app_token or '').strip()
    current = await _credential_company_ids(db, credential.id)
    if new_app_token:
        to_check = current if body.company_ids is None else list(body.company_ids)
    elif body.app_token is None and credential.app_token_encrypted and body.company_ids is not None:
        to_check = sorted(set(body.company_ids) - set(current))
        if not to_check:
            return
    else:
        return
    failure = {
        'action': 'yclients_credentials.update_failed',
        'portal_account_id': credential.portal_account_id,
        'target_id': credential.id,
    }
    app_token = new_app_token
    if not app_token:
        try:
            app_token = decrypted_credential(credential).app_token
        except Exception as exc:
            await _raise_credential_failure(db, actor, exc=exc, detail=CREDENTIAL_DECRYPT_FAILED_DETAIL, **failure)
    try:
        adapter = await asyncio.to_thread(_authenticated_adapter, body.source_type, {'app_token': app_token})
    except Exception as exc:
        await _raise_credential_failure(db, actor, exc=exc, **failure)
    await _require_token_sees_branches(db, actor, adapter, to_check, **failure)


def _credential_failure_audit_tenant_id(actor: PortalUser) -> int | None:
    if actor.role == PLATFORM_ADMIN_ROLE:
        return None
    return actor.portal_account_id


async def _validate_credential_companies(
    db: AsyncSession,
    portal_account_id: int,
    company_ids: list[int],
) -> None:
    if not company_ids:
        return
    existing = set(await load_portal_account_branch_ids(db, portal_account_id))
    missing = sorted(set(company_ids) - existing)
    if missing:
        raise HTTPException(status_code=403, detail=f'Companies outside tenant: {missing}')


async def _branches_free_for_a_new_credential(
    db: AsyncSession,
    actor: PortalUser,
    portal_account_id: int,
    company_ids: list[int],
    *,
    named: bool,
) -> list[int]:
    """The branches a new credential may be given: those no active credential of the tenant holds.

    A new credential never takes a branch from a working one: that one would stay active with no branches, and what
    it stores (the login that is the way back from a token) would no longer be tied to anything. Secrets are
    replaced by updating the credential, or, where there is no edit («Sources»), by switching the old one off first:
    its branches then go to the new one and it can be switched back on if the new secrets are refused. Branches the
    caller named are refused as a whole; of the branches read from YClients the free ones are kept, so a branch
    opened later can be added, and the refusal means there is none. The refusal is a 409, audited like the other
    refused creations. Moving a branch between two existing credentials stays a `PATCH` that names it.
    """
    held = await active_branch_holders(db, portal_account_id, company_ids)
    free = [company_id for company_id in company_ids if company_id not in held]
    if held and (named or not free):
        titles = ', '.join(f'"{title}"' for title in sorted(set(held.values())))
        await _record_credential_failure(
            db,
            actor=actor,
            action='yclients_credentials.create_failed',
            portal_account_id=portal_account_id,
            reason='branches_held',
        )
        raise HTTPException(status_code=409, detail=f'{BRANCHES_HELD_DETAIL} {titles}')
    return free


def _authenticated_adapter(source_type: str | None, secrets: dict):
    """Blocking YClients check of the secrets (`SourceSecrets.secrets()`); call through `asyncio.to_thread`."""
    return authenticated_adapter_from_payload(source_type, **secrets)


def _valid_credentials_answer(adapter) -> dict:
    return {
        'success': True,
        'source_type': adapter.source_type,
        'message': 'Data source credentials are valid',
    }


def _test_source_credentials(source_type: str | None, secrets: dict) -> dict:
    return _valid_credentials_answer(_authenticated_adapter(source_type, secrets))


async def _sync_credential_companies_from_yclients(
    db: AsyncSession,
    portal_account_id: int,
    adapter,
) -> list[int]:
    branches = await asyncio.to_thread(adapter.list_branches)
    company_ids = sorted(item.company_id for item in branches)
    materialized_company_ids = await adapter.materialize_branches(db, portal_account_id, company_ids, branches)
    return sorted(set(materialized_company_ids))


@router.get('/admin/yclients-credentials')
async def admin_list_yclients_credentials(
    x_portal_account_id: Int32Id | None = Header(default=None),
    actor: PortalUser = Depends(require_roles(*CREDENTIAL_ADMIN_ROLES)),
    db: AsyncSession = Depends(get_async_db),
):
    try:
        portal_account_id = await _validated_credential_account_id(db, actor, x_portal_account_id)
    except HTTPException:
        # Only the refused tenant selection is audited: a successful read of masked payloads
        # would write and commit a row on every page view.
        await _record_credential_failure(
            db,
            actor=actor,
            action='yclients_credentials.listed',
            portal_account_id=_credential_failure_audit_tenant_id(actor),
            requested_portal_account_id=x_portal_account_id,
            error_type='tenant_selection_failed',
        )
        raise
    return {'success': True, 'data': await list_credential_payloads(db, portal_account_id)}


@router.post('/admin/yclients-credentials', dependencies=[Depends(forbid_demo)])
async def admin_create_yclients_credentials(
    body: YClientsCredentialCreateRequest,
    x_portal_account_id: Int32Id | None = Header(default=None),
    actor: PortalUser = Depends(require_roles(*CREDENTIAL_ADMIN_ROLES)),
    db: AsyncSession = Depends(get_async_db),
):
    source_type = normalize_source_type(body.source_type)
    if actor.role == PLATFORM_ADMIN_ROLE and body.portal_account_id is not None and x_portal_account_id is not None:
        if body.portal_account_id != x_portal_account_id:
            raise HTTPException(status_code=400, detail='portal_account_id does not match X-Portal-Account-Id')
    portal_account_id = await _validated_credential_account_id(db, actor, x_portal_account_id or body.portal_account_id)
    company_ids = list(body.company_ids)
    await _validate_credential_companies(db, portal_account_id, company_ids)
    # Named branches are answered before YClients is asked: a refusal already known sends the secrets nowhere.
    await _branches_free_for_a_new_credential(db, actor, portal_account_id, company_ids, named=True)
    try:
        adapter = await asyncio.to_thread(_authenticated_adapter, source_type, body.secrets())
    except Exception as exc:
        await _raise_credential_failure(
            db, actor, 'yclients_credentials.create_failed', exc, portal_account_id=portal_account_id
        )
    if not company_ids:
        try:
            company_ids = await _sync_credential_companies_from_yclients(db, portal_account_id, adapter)
        except Exception as exc:
            await _raise_credential_failure(
                db,
                actor,
                'yclients_credentials.create_failed',
                exc,
                detail=_own_detail(exc) or CREDENTIAL_TEST_FAILED_DETAIL,
                reason=_not_connected_reason(exc),
                portal_account_id=portal_account_id,
            )
    elif adapter.app_token:
        await _require_token_sees_branches(
            db, actor, adapter, company_ids,
            action='yclients_credentials.create_failed', portal_account_id=portal_account_id,
        )
    # Again after the YClients calls, which take seconds: the links are written from what is the tenant's own now.
    await _validate_credential_companies(db, portal_account_id, company_ids)
    company_ids = await _branches_free_for_a_new_credential(
        db, actor, portal_account_id, company_ids, named=bool(body.company_ids)
    )
    try:
        secrets = body.secrets()
        credential = new_credential(
            portal_account_id,
            body.title,
            secrets['partner_token'],
            secrets['login'],
            secrets['password'],
            body.is_active,
            app_token=secrets['app_token'],
        )
    except CredentialsConfigError as exc:
        await _raise_credential_failure(
            db,
            actor,
            'yclients_credentials.create_failed',
            exc,
            detail=CREDENTIAL_STORAGE_FAILED_DETAIL,
            portal_account_id=portal_account_id,
        )

    db.add(credential)
    await db.flush()
    await mark_credential_success_async(db, credential.id)
    try:
        await set_credential_companies(db, credential.id, company_ids)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await log_portal_audit(
        db,
        actor_user_id=actor.id,
        portal_account_id=portal_account_id,
        action='yclients_credentials.created',
        target_type='yclients_credential',
        target_id=credential.id,
        metadata={'source_type': source_type, 'company_ids': company_ids, 'is_active': credential.is_active},
    )
    await db.commit()
    payloads = await list_credential_payloads(db, portal_account_id)
    created_payload = next((item for item in payloads if item['id'] == credential.id), None)
    return {'success': True, 'data': created_payload}


@router.patch('/admin/yclients-credentials/{credential_id}', dependencies=[Depends(forbid_demo)])
async def admin_update_yclients_credentials(
    credential_id: Int32Id,
    body: YClientsCredentialUpdateRequest,
    x_portal_account_id: Int32Id | None = Header(default=None),
    actor: PortalUser = Depends(require_roles(*CREDENTIAL_ADMIN_ROLES)),
    db: AsyncSession = Depends(get_async_db),
):
    if body.source_type is not None:
        normalize_source_type(body.source_type)
    credential = await _load_credential(db, credential_id, actor, x_portal_account_id)
    portal_account_id = credential.portal_account_id
    if body.portal_account_id is not None and body.portal_account_id != credential.portal_account_id:
        if actor.role != PLATFORM_ADMIN_ROLE:
            raise HTTPException(status_code=403, detail='Cannot move credentials between tenants')
        await _validated_credential_account_id(db, actor, body.portal_account_id)
        if body.company_ids is None:
            raise HTTPException(status_code=400, detail='company_ids is required when moving credentials')
        portal_account_id = body.portal_account_id
    if body.company_ids is not None:
        await _validate_credential_companies(db, portal_account_id, body.company_ids)
    await _require_branches_readable_by_token(db, actor, credential, body)
    credential.portal_account_id = portal_account_id
    try:
        secrets_changed = update_credential_secrets(
            credential,
            title=body.title,
            partner_token=body.partner_token,
            login=body.login,
            password=body.password,
            app_token=body.app_token,
            is_active=body.is_active,
        )
    except CredentialsConfigError as exc:
        await _raise_credential_failure(
            db,
            actor,
            'yclients_credentials.update_failed',
            exc,
            detail=CREDENTIAL_STORAGE_FAILED_DETAIL,
            portal_account_id=credential.portal_account_id,
            target_id=credential.id,
        )

    # Only a change of secrets can strand the credential; a rename of one that is already stranded must still pass.
    if secrets_changed and not credential.app_token_encrypted and not has_login_secrets(credential):
        raise HTTPException(status_code=400, detail=CREDENTIAL_WITHOUT_SECRETS_DETAIL)

    if body.company_ids is not None:
        # Again after the YClients calls, which take seconds: the links are written from what is the tenant's own now.
        await _validate_credential_companies(db, credential.portal_account_id, body.company_ids)
        try:
            await set_credential_companies(db, credential.id, body.company_ids)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    await log_portal_audit(
        db,
        actor_user_id=actor.id,
        portal_account_id=credential.portal_account_id,
        action='yclients_credentials.updated',
        target_type='yclients_credential',
        target_id=credential.id,
        metadata={
            'company_ids': body.company_ids,
            'is_active': credential.is_active,
            'secrets_rotated': secrets_changed,
        },
    )
    await db.commit()
    return {'success': True, 'data': await list_credential_payloads(db, credential.portal_account_id)}


@router.delete('/admin/yclients-credentials/{credential_id}', dependencies=[Depends(forbid_demo)])
async def admin_delete_yclients_credentials(
    credential_id: Int32Id,
    x_portal_account_id: Int32Id | None = Header(default=None),
    actor: PortalUser = Depends(require_roles(*CREDENTIAL_ADMIN_ROLES)),
    db: AsyncSession = Depends(get_async_db),
):
    credential = await _load_credential(db, credential_id, actor, x_portal_account_id)
    portal_account_id = credential.portal_account_id
    await log_portal_audit(
        db,
        actor_user_id=actor.id,
        portal_account_id=portal_account_id,
        action='yclients_credentials.deleted',
        target_type='yclients_credential',
        target_id=credential.id,
        metadata={'title': credential.title},
    )
    await db.delete(credential)
    await db.commit()
    return {'success': True, 'message': 'YClients credentials deleted'}


@router.post('/admin/yclients-credentials/{credential_id}/test', dependencies=[Depends(forbid_demo)])
async def admin_test_saved_yclients_credentials(
    credential_id: Int32Id,
    x_portal_account_id: Int32Id | None = Header(default=None),
    actor: PortalUser = Depends(require_roles(*CREDENTIAL_ADMIN_ROLES)),
    db: AsyncSession = Depends(get_async_db),
):
    try:
        credential = await _load_credential(db, credential_id, actor, x_portal_account_id)
    except HTTPException:
        await _record_credential_failure(
            db,
            actor=actor,
            action='yclients_credentials.tested',
            portal_account_id=_credential_failure_audit_tenant_id(actor),
            requested_portal_account_id=x_portal_account_id,
            target_id=credential_id,
            error_type='credential_lookup_failed',
        )
        raise
    failure = {
        'action': 'yclients_credentials.tested',
        'portal_account_id': credential.portal_account_id,
        'target_id': credential.id,
        'source_type': SOURCE_YCLIENTS,
    }
    try:
        value = decrypted_credential(credential)
    except Exception as exc:
        await mark_credential_failure_async(db, credential.id, CREDENTIAL_DECRYPT_FAILED_DETAIL)
        await db.commit()  # the failure audit below rolls back whatever is pending
        await _raise_credential_failure(db, actor, exc=exc, detail=CREDENTIAL_DECRYPT_FAILED_DETAIL, **failure)
    try:
        secrets = {
            'partner_token': value.partner_token,
            'login': value.login,
            'password': value.password,
            'app_token': value.app_token,
        }
        adapter = await asyncio.to_thread(_authenticated_adapter, SOURCE_YCLIENTS, secrets)
    except Exception as exc:
        await mark_credential_failure_async(db, credential.id, CREDENTIAL_TEST_FAILED_DETAIL)
        await db.commit()  # the failure audit below rolls back whatever is pending
        await _raise_credential_failure(db, actor, exc=exc, **failure)
    if value.app_token:
        # The token itself is fine, so the credential is not marked as failing: the answer says what to connect.
        await _require_token_sees_branches(
            db, actor, adapter, await _credential_company_ids(db, credential.id), **failure
        )
    result = _valid_credentials_answer(adapter)
    await mark_credential_success_async(db, credential.id)
    await log_portal_audit(
        db,
        actor_user_id=actor.id,
        portal_account_id=credential.portal_account_id,
        action='yclients_credentials.tested',
        target_type='yclients_credential',
        target_id=credential.id,
        metadata={'source_type': SOURCE_YCLIENTS, 'success': True},
    )
    await db.commit()
    return result


@router.post('/admin/yclients-credentials/test', dependencies=[Depends(forbid_demo)])
async def admin_test_yclients_credentials_payload(
    body: dict = Body(default_factory=dict),
    x_portal_account_id: Int32Id | None = Header(default=None),
    actor: PortalUser = Depends(require_roles(*CREDENTIAL_ADMIN_ROLES)),
    db: AsyncSession = Depends(get_async_db),
):
    action = 'yclients_credentials.payload_tested'
    try:
        portal_account_id = await _validated_credential_account_id(db, actor, x_portal_account_id)
    except HTTPException:
        await _record_credential_failure(
            db,
            actor=actor,
            action=action,
            portal_account_id=_credential_failure_audit_tenant_id(actor),
            requested_portal_account_id=x_portal_account_id,
            error_type='tenant_selection_failed',
        )
        raise
    try:
        request = YClientsCredentialTestRequest.model_validate(body)
    except ValidationError as exc:
        source_type_rejected = any(error['loc'] == ('source_type',) for error in exc.errors())
        await _record_credential_failure(
            db,
            actor=actor,
            action=action,
            portal_account_id=portal_account_id,
            source_type='invalid' if source_type_rejected else SOURCE_YCLIENTS,
            reason='invalid_payload',
        )
        # The validation text would quote the submitted secrets back; the caller gets a fixed phrase.
        raise HTTPException(status_code=400, detail=CREDENTIAL_PAYLOAD_INVALID_DETAIL) from None
    try:
        source_type = normalize_source_type(request.source_type)
    except HTTPException as exc:
        await _record_credential_failure(
            db,
            actor=actor,
            action=action,
            portal_account_id=portal_account_id,
            source_type='invalid',
            error_type='unsupported_source_type',
        )
        raise HTTPException(status_code=exc.status_code, detail=CREDENTIAL_SOURCE_UNSUPPORTED_DETAIL) from exc
    try:
        result = await asyncio.to_thread(_test_source_credentials, source_type, request.secrets())
    except Exception as exc:
        await _raise_credential_failure(
            db, actor, action, exc, portal_account_id=portal_account_id, source_type=source_type
        )
    await log_portal_audit(
        db,
        actor_user_id=actor.id,
        portal_account_id=portal_account_id,
        action=action,
        target_type='yclients_credential',
        metadata={'source_type': source_type, 'success': True},
    )
    await db.commit()
    return result
