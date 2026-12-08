"""Onboarding wizard for freshly-registered owners.

Two logical steps:
  1. add YClients credentials (POST /onboarding/credentials -> returns company preview)
  2. pick branches            (POST /onboarding/branches -> marks onboarding_completed_at)
"""

from __future__ import annotations

import asyncio
from clock import utcnow

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api_types import Int32Id
from auth_deps import forbid_demo, get_current_user
from auth_hierarchy import TENANT_OWNER_ROLE
from database import get_async_db
from data_sources import (
    SOURCE_YCLIENTS,
    adapter_from_credential,
    authenticated_adapter_from_payload,
    companies_claimed_elsewhere,
    normalize_source_type,
)
from models import PortalAccount, PortalBranch, PortalUser, YClientsCredential, YClientsCredentialCompany
from portal_audit import log_portal_audit
from yclients_credentials import (
    CREDENTIAL_STORAGE_FAILED_DETAIL,
    CredentialsConfigError,
    mark_credential_failure_async,
    mark_credential_success_async,
    new_credential,
)
from sync_jobs import SyncJobService

router = APIRouter()


class OnboardingCredentialsRequest(BaseModel):
    source_type: str = Field(default=SOURCE_YCLIENTS, min_length=1, max_length=32)
    partner_token: str = Field(min_length=1, max_length=4096)
    login: str = Field(min_length=1, max_length=255)
    password: str = Field(min_length=1, max_length=255)
    title: str = Field(default='YClients integration', min_length=1, max_length=255)


class OnboardingBranchesRequest(BaseModel):
    source_type: str = Field(default=SOURCE_YCLIENTS, min_length=1, max_length=32)
    credential_id: Int32Id
    company_ids: list[Int32Id] = Field(min_length=1, max_length=200)


def _require_owner(user: PortalUser) -> None:
    if user.role != TENANT_OWNER_ROLE:
        raise HTTPException(status_code=403, detail='Onboarding is only available to owner accounts')


def _require_onboarding_open(user: PortalUser) -> None:
    """A finished onboarding is not repeatable: branches and credentials are managed in settings and the admin."""
    if user.onboarding_completed_at is not None:
        raise HTTPException(status_code=409, detail='Onboarding is already completed')


async def _ensure_owner_account(db: AsyncSession, user: PortalUser) -> int:
    if user.portal_account_id is not None:
        return int(user.portal_account_id)
    account = PortalAccount(
        label=(user.full_name or user.email).strip() or user.email,
        created_at=utcnow(),
    )
    db.add(account)
    await db.flush()
    user.portal_account_id = account.id
    await db.flush()
    return int(account.id)


async def _account_credentials(db: AsyncSession, portal_account_id: int) -> list[YClientsCredential]:
    rows = await db.execute(
        select(YClientsCredential)
        .where(YClientsCredential.portal_account_id == portal_account_id)
        .order_by(YClientsCredential.id.asc())
    )
    return list(rows.scalars().all())


async def _account_branches(db: AsyncSession, portal_account_id: int) -> list[int]:
    rows = await db.execute(
        select(PortalBranch.company_id).where(PortalBranch.portal_account_id == portal_account_id)
    )
    return sorted(int(row[0]) for row in rows.all())


def _step_from_state(user: PortalUser, has_credentials: bool, has_branches: bool) -> str:
    # Demo users skip the funnel: the demo tenant is preprovisioned with branches
    # but no YClients credentials, so the credential/branch checks below don't apply.
    if user.is_demo:
        return 'done'
    if not has_credentials:
        return 'pending_credentials'
    if not has_branches:
        return 'pending_branches'
    return 'done'


@router.get('/state')
async def onboarding_state(
    user: PortalUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    _require_owner(user)
    if user.portal_account_id is None:
        credentials = []
        branches = []
    else:
        credentials = await _account_credentials(db, user.portal_account_id)
        branches = await _account_branches(db, user.portal_account_id)
    has_credentials = bool(credentials)
    has_branches = bool(branches)
    step = _step_from_state(user, has_credentials, has_branches)
    if step == 'done' and user.onboarding_completed_at is None:
        user.onboarding_completed_at = utcnow()
        await db.commit()
    return {
        'success': True,
        'data': {
            'step': step,
            'email_verified': user.email_verified_at is not None,
            'has_credentials': has_credentials,
            'credentials': [
                {'id': item.id, 'source_type': SOURCE_YCLIENTS, 'title': item.title, 'is_active': bool(item.is_active)}
                for item in credentials
            ],
            'branches': branches,
            'completed_at': user.onboarding_completed_at.isoformat() if user.onboarding_completed_at else None,
        },
    }


@router.post('/credentials', dependencies=[Depends(forbid_demo)])
async def onboarding_credentials(
    body: OnboardingCredentialsRequest,
    user: PortalUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    _require_owner(user)
    _require_onboarding_open(user)

    # requests-based client with retries: keep the blocking HTTP off the event loop.
    adapter = await asyncio.to_thread(
        authenticated_adapter_from_payload,
        body.source_type,
        partner_token=body.partner_token,
        login=body.login,
        password=body.password,
    )
    source_type = adapter.source_type

    available = [item.as_payload() for item in await asyncio.to_thread(adapter.list_branches)]
    if not available:
        raise HTTPException(status_code=400, detail='Data source returned no companies for these credentials')

    conflicting = await companies_claimed_elsewhere(
        db, source_type, [item['company_id'] for item in available], user.portal_account_id
    )
    if conflicting:
        raise HTTPException(
            status_code=409,
            detail=f'Companies already linked to another tenant: {sorted(conflicting)}',
        )

    portal_account_id = await _ensure_owner_account(db, user)
    try:
        credential = new_credential(
            portal_account_id=portal_account_id,
            title=body.title,
            partner_token=body.partner_token,
            login=body.login,
            password=body.password,
        )
    except CredentialsConfigError as exc:
        raise HTTPException(status_code=500, detail=CREDENTIAL_STORAGE_FAILED_DETAIL) from exc

    db.add(credential)
    await db.flush()
    await mark_credential_success_async(db, credential.id)
    await log_portal_audit(
        db,
        actor_user_id=user.id,
        portal_account_id=portal_account_id,
        action='yclients_credentials.created',
        target_type='yclients_credential',
        target_id=credential.id,
        metadata={'source': 'onboarding'},
    )
    await db.commit()
    await db.refresh(credential)

    return {
        'success': True,
        'data': {
            'source_type': source_type,
            'credential_id': credential.id,
            'companies': available,
        },
    }


@router.post('/branches', dependencies=[Depends(forbid_demo)])
async def onboarding_branches(
    body: OnboardingBranchesRequest,
    user: PortalUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    _require_owner(user)
    # A double submit: the second request waits here for the first one's commit and then reads it as completed (409)
    # instead of racing it into the unique indexes of `companies` (500).
    await db.refresh(user, with_for_update=True)
    _require_onboarding_open(user)
    credential = (
        await db.execute(
            select(YClientsCredential).where(
                YClientsCredential.id == body.credential_id,
                YClientsCredential.portal_account_id == user.portal_account_id,
            )
        )
    ).scalar_one_or_none()
    if credential is None:
        raise HTTPException(status_code=404, detail='Credential not found for this tenant')

    source_type = normalize_source_type(body.source_type)
    company_ids = sorted({int(cid) for cid in body.company_ids})
    if not company_ids:
        raise HTTPException(status_code=400, detail='Pick at least one branch')

    adapter = adapter_from_credential(source_type, credential)
    if not await asyncio.to_thread(adapter.authenticate):
        await mark_credential_failure_async(db, credential.id, 'YClients re-authentication failed')
        await db.commit()
        raise HTTPException(status_code=400, detail='Data source re-authentication failed')
    await mark_credential_success_async(db, credential.id)

    materialized_company_ids = await adapter.materialize_branches(db, user.portal_account_id, company_ids)

    for cid in materialized_company_ids:
        link = (
            await db.execute(
                select(YClientsCredentialCompany).where(
                    YClientsCredentialCompany.company_id == cid
                )
            )
        ).scalar_one_or_none()
        if link is None:
            db.add(YClientsCredentialCompany(credential_id=credential.id, company_id=cid))
        else:
            link.credential_id = credential.id

    user.onboarding_completed_at = utcnow()
    await log_portal_audit(
        db,
        actor_user_id=user.id,
        portal_account_id=user.portal_account_id,
        action='onboarding.completed',
        target_type='portal_account',
        target_id=user.portal_account_id,
        metadata={
            'source_type': source_type,
            'credential_id': credential.id,
            'company_ids': materialized_company_ids,
            'external_company_ids': company_ids,
        },
    )
    sync_job = await SyncJobService().async_enqueue_job(
        db,
        'full',
        'onboarding',
        portal_account_id=user.portal_account_id,
        credential_id=credential.id,
        company_ids=materialized_company_ids,
    )
    await db.commit()
    return {
        'success': True,
        'data': {
            'source_type': source_type,
            'company_ids': materialized_company_ids,
            'sync_job_id': sync_job.id,
            'sync_status': sync_job.status,
            'completed_at': user.onboarding_completed_at.isoformat(),
        },
    }
