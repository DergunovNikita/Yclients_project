"""Data source adapter boundary for tenant onboarding and sync."""

from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Callable

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models import Company, Group, PortalBranch, YClientsCredential
from portal_tenant_ownership import (
    can_reassign_branch_from_tenant,
    drop_branch_group_rows,
    reassign_branch_from_admin_only_tenant,
)
from yclients_api import YClientsAPI
from yclients_credentials import decrypt_secret

SOURCE_YCLIENTS = 'yclients'
SUPPORTED_SOURCE_TYPES = (SOURCE_YCLIENTS,)
DATA_SOURCE_FAILED_DETAIL = 'Data source authentication failed'


async def companies_claimed_elsewhere(
    db: AsyncSession,
    source_type: str,
    external_ids: list[int],
    portal_account_id: int | None,
) -> list[int]:
    """External ids whose location already belongs to another tenant that cannot be taken over.

    The unique index on `companies` is per tenant, so nothing in the schema stops a second tenant
    with valid credentials from getting its own copy of a claimed location (double ingestion,
    two tenants reporting the same branch). Every path that links locations asks this first.
    A tenant with no business users (platform admins only) is not a claim.
    """
    ids = list(dict.fromkeys(external_ids))
    if not ids:
        return []
    company_ids_by_external: dict[int, list[int]] = {}
    rows = await db.execute(
        select(Company.id, Company.external_id).where(
            Company.source_type == source_type, Company.external_id.in_(ids)
        )
    )
    for company_id, external_id in rows.all():
        company_ids_by_external.setdefault(external_id, []).append(company_id)
    unmatched = [item for item in ids if item not in company_ids_by_external]
    if unmatched:
        # Rows from before external ids existed carry the YClients id as their own id.
        legacy = await db.execute(
            select(Company.id).where(Company.id.in_(unmatched), Company.external_id.is_(None))
        )
        for company_id in legacy.scalars():
            company_ids_by_external[company_id] = [company_id]

    all_company_ids = [cid for group in company_ids_by_external.values() for cid in group]
    if not all_company_ids:
        return []
    tenant_by_company = dict(
        (
            await db.execute(
                select(PortalBranch.company_id, PortalBranch.portal_account_id).where(
                    PortalBranch.company_id.in_(all_company_ids)
                )
            )
        ).all()
    )
    takeover_allowed: dict[int, bool] = {}
    claimed: list[int] = []
    for external_id in ids:
        for company_id in company_ids_by_external.get(external_id, []):
            owner = tenant_by_company.get(company_id)
            if owner is None or owner == portal_account_id:
                continue
            if owner not in takeover_allowed:
                takeover_allowed[owner] = await can_reassign_branch_from_tenant(db, owner, portal_account_id or -1)
            if not takeover_allowed[owner]:
                claimed.append(external_id)
                break
    return claimed


@dataclass(frozen=True)
class DataSourceBranch:
    group_id: int
    group_title: str
    company_id: int
    title: str

    def as_payload(self) -> dict:
        return {
            'group_id': self.group_id,
            'group_title': self.group_title,
            'company_id': self.company_id,
            'title': self.title,
        }


class DataSourceAdapter(ABC):
    source_type: str

    @abstractmethod
    def authenticate(self) -> bool:
        raise NotImplementedError

    @abstractmethod
    def list_branches(self) -> list[DataSourceBranch]:
        raise NotImplementedError

    @abstractmethod
    async def materialize_branches(
        self,
        db: AsyncSession,
        portal_account_id: int,
        company_ids: list[int],
        available: list[DataSourceBranch] | None = None,
    ) -> list[int]:
        raise NotImplementedError

    @abstractmethod
    def build_sync_client(self):
        raise NotImplementedError


class YClientsDataSourceAdapter(DataSourceAdapter):
    source_type = SOURCE_YCLIENTS

    def __init__(
        self,
        partner_token: str,
        login: str,
        password: str,
        *,
        api_factory: Callable[..., YClientsAPI] | None = None,
        **api_kwargs,
    ):
        self.partner_token = partner_token
        self.login = login
        self.password = password
        self._api_factory = api_factory or YClientsAPI
        self._api_kwargs = api_kwargs
        self._api = None

    @classmethod
    def from_credential(cls, credential: YClientsCredential, **api_kwargs) -> 'YClientsDataSourceAdapter':
        return cls(
            decrypt_secret(credential.partner_token_encrypted),
            decrypt_secret(credential.login_encrypted),
            decrypt_secret(credential.password_encrypted),
            **api_kwargs,
        )

    def build_sync_client(self):
        if self._api is None:
            self._api = self._api_factory(
                self.partner_token,
                self.login,
                self.password,
                **self._api_kwargs,
            )
        return self._api

    def authenticate(self) -> bool:
        return bool(self.build_sync_client().authenticate())

    def list_branches(self) -> list[DataSourceBranch]:
        groups = self.build_sync_client().get_groups()
        if groups is None:
            # A failed request is not an empty network: callers would save a credential with no branches.
            raise HTTPException(status_code=400, detail=DATA_SOURCE_FAILED_DETAIL)
        items: list[DataSourceBranch] = []
        for group_data in groups:
            group_id = group_data.get('id')
            if group_id is None:
                continue
            for company_data in group_data.get('companies') or []:
                company_id = company_data.get('id')
                if company_id is None:
                    continue
                items.append(
                    DataSourceBranch(
                        group_id=int(group_id),
                        group_title=group_data.get('title', ''),
                        company_id=int(company_id),
                        title=company_data.get('title', ''),
                    )
                )
        return items

    async def materialize_branches(
        self,
        db: AsyncSession,
        portal_account_id: int,
        company_ids: list[int],
        available: list[DataSourceBranch] | None = None,
    ) -> list[int]:
        """Link the picked companies to the tenant.

        `available` is the already fetched branch list; without it the listing is requested here,
        off the event loop (the DB session is never touched from that thread).
        """
        if available is None:
            available = await asyncio.to_thread(self.list_branches)
        available = {item.company_id: item for item in available}
        unknown = [cid for cid in company_ids if cid not in available]
        if unknown:
            raise HTTPException(status_code=400, detail=f'Companies not available for credential: {unknown}')
        claimed = await companies_claimed_elsewhere(db, self.source_type, company_ids, portal_account_id)
        if claimed:
            raise HTTPException(
                status_code=409, detail=f'Companies already linked to another tenant: {sorted(claimed)}'
            )

        materialized_company_ids: list[int] = []
        for cid in company_ids:
            meta = available[cid]
            group = (
                await db.execute(
                    select(Group).where(
                        Group.portal_account_id == portal_account_id,
                        Group.external_id == meta.group_id,
                    )
                )
            ).scalar_one_or_none()
            if group is None:
                legacy_group = await db.get(Group, meta.group_id)
                if legacy_group is not None and legacy_group.external_id is None and (
                    legacy_group.portal_account_id is None or legacy_group.portal_account_id == portal_account_id
                ):
                    group = legacy_group
                    group.portal_account_id = portal_account_id
                    group.external_id = meta.group_id
                    group.title = meta.group_title or group.title
                else:
                    group = Group(
                        portal_account_id=portal_account_id,
                        external_id=meta.group_id,
                        title=meta.group_title,
                    )
                    db.add(group)
                    await db.flush()
            else:
                group.title = meta.group_title or group.title

            company = (
                await db.execute(
                    select(Company).where(
                        Company.portal_account_id == portal_account_id,
                        Company.source_type == self.source_type,
                        Company.external_id == cid,
                    )
                )
            ).scalar_one_or_none()
            if company is None:
                # Held by a tenant without business users (the same rule as `companies_claimed_elsewhere`): the row
                # moves with its history, a second copy would read the same YClients branch twice. A live tenant's
                # row (its sync creates one for every company of the network, chosen or not) stays where it is.
                others = (
                    await db.execute(
                        select(Company)
                        .where(Company.source_type == self.source_type, Company.external_id == cid)
                        .order_by(Company.id)
                    )
                ).scalars().all()
                for other in others:
                    if other.portal_account_id is None or await can_reassign_branch_from_tenant(
                        db, other.portal_account_id, portal_account_id
                    ):
                        company = other
                        if company.portal_account_id != portal_account_id:
                            await drop_branch_group_rows(db, company.id)
                        company.portal_account_id = portal_account_id
                        break
            if company is None:
                legacy_company = await db.get(Company, cid)
                if legacy_company is not None and legacy_company.external_id is None and (
                    legacy_company.portal_account_id is None or legacy_company.portal_account_id == portal_account_id
                ):
                    company = legacy_company
                    company.portal_account_id = portal_account_id
                    company.external_id = cid
                    company.source_type = self.source_type
                    company.title = meta.title or company.title
                    company.group_id = group.id
                else:
                    company = Company(
                        portal_account_id=portal_account_id,
                        external_id=cid,
                        source_type=self.source_type,
                        title=meta.title,
                        group_id=group.id,
                    )
                    db.add(company)
                    await db.flush()
            else:
                company.title = meta.title or company.title
                company.group_id = group.id

            existing_branch = (
                await db.execute(select(PortalBranch).where(PortalBranch.company_id == company.id))
            ).scalar_one_or_none()
            if existing_branch is None:
                db.add(PortalBranch(portal_account_id=portal_account_id, company_id=company.id))
            elif not await reassign_branch_from_admin_only_tenant(db, existing_branch, portal_account_id):
                raise HTTPException(status_code=409, detail=f'Company {cid} already linked to another tenant')
            materialized_company_ids.append(int(company.id))

        await db.flush()
        return materialized_company_ids


def normalize_source_type(source_type: str | None) -> str:
    normalized = (source_type or SOURCE_YCLIENTS).strip().lower()
    if normalized not in SUPPORTED_SOURCE_TYPES:
        raise HTTPException(
            status_code=400,
            detail=f'Unsupported source_type. Allowed: {", ".join(SUPPORTED_SOURCE_TYPES)}',
        )
    return normalized


def adapter_from_payload(
    source_type: str | None,
    *,
    partner_token: str,
    login: str,
    password: str,
    **api_kwargs,
) -> DataSourceAdapter:
    normalize_source_type(source_type)  # the only supported type is YClients; anything else is a 400
    return YClientsDataSourceAdapter(partner_token, login, password, **api_kwargs)


def authenticated_adapter_from_payload(
    source_type: str | None,
    *,
    partner_token: str,
    login: str,
    password: str,
    **api_kwargs,
) -> DataSourceAdapter:
    """Build an adapter for the given credentials and reject them if they do not authenticate."""
    adapter = adapter_from_payload(
        source_type,
        partner_token=partner_token,
        login=login,
        password=password,
        **api_kwargs,
    )
    if not adapter.authenticate():
        raise HTTPException(status_code=400, detail=DATA_SOURCE_FAILED_DETAIL)
    return adapter


def adapter_from_credential(
    source_type: str | None,
    credential: YClientsCredential,
    **api_kwargs,
) -> DataSourceAdapter:
    normalize_source_type(source_type)
    return YClientsDataSourceAdapter.from_credential(credential, **api_kwargs)
