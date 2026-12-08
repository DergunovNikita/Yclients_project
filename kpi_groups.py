"""KPI groups of services: which active group a visit line belongs to and which groups the request's branches use.

A service belongs to a group per branch (`KpiGroupService`, keyed by the visit's branch and the line's
service id). Only active groups count, in every period; the membership of an archived group is
kept so that restoring it restores its numbers.
"""

from dataclasses import dataclass
from typing import Iterable

from sqlalchemy import and_, join, select
from sqlalchemy.ext.asyncio import AsyncSession

from plan_config import MetricCatalog
from models import Appointment, Company, FinancialTransaction, KpiGroup, KpiGroupService, Transaction

CATALOG_CACHE_KEY = 'kpi_group_catalog'

# Answers the SPA recognises by text (`web/src/kpiGroups.js`: `kpiGroupErrorKey`, `kpiGroupsStateStale`,
# `planSettingsGroupGone`). Changing one means changing the page; `tests/test_kpi_error_contract.py` keeps them in step.
# The conflict is the exception: the page reads any 409 by its status, so its text is not compared.
KPI_GROUPS_CONFLICT_DETAIL = 'KPI groups were changed by someone else; reload and try again'
KPI_GROUP_TITLE_TAKEN_DETAIL = 'an active group with this title already exists'
KPI_GROUP_UNAVAILABLE_DETAIL = 'unknown or inactive KPI group for this branch'
KPI_GROUP_NOT_FOUND_DETAIL = 'KPI group not found'
PLAN_KPI_GROUP_GONE_DETAIL = 'unknown KPI group {group_id} for company {company_id}'

# Outer-join this (LEFT JOIN (membership JOIN active group) ON pair), or join it to keep grouped lines only.
# Tenant match (group of the branch's tenant) is kept on the write side, not here: a per-row subquery cost 25-50% on
# heavy reports. Writes enforce it, and `reassign_branch_from_admin_only_tenant` clears a moved branch's rows.
ACTIVE_GROUP_LINK = join(
    KpiGroupService,
    KpiGroup,
    and_(KpiGroup.id == KpiGroupService.group_id, KpiGroup.is_active.is_(True)),
)
# True on lines whose group counts as an extra service; NULL (so not true) when the line has no active group.
IS_EXTRA_GROUP = KpiGroup.counts_as_extra.is_(True)


@dataclass(frozen=True)
class GroupInfo:
    code: str
    title: str
    counts_as_extra: bool


def transaction_group_on():
    """ON clause linking a visit line to its membership row, by the visit's branch and the line's service."""
    return and_(
        KpiGroupService.service_id == Transaction.service_id,
        KpiGroupService.company_id == Appointment.company_id,
    )


def financial_group_on():
    """The same pair for a payment, whose service is `sold_item_id`."""
    return and_(
        KpiGroupService.service_id == FinancialTransaction.sold_item_id,
        KpiGroupService.company_id == Appointment.company_id,
    )


async def active_groups(db: AsyncSession, company_ids: Iterable[int]) -> list[GroupInfo]:
    """Active groups of the tenants owning `company_ids`, by `sort_order` then id.

    Cached per request session. A scope spanning tenants (API key only) merges groups by code; the title comes from
    the smaller tenant id.
    """
    key = frozenset(int(company_id) for company_id in company_ids)
    cache = db.info.setdefault(CATALOG_CACHE_KEY, {})
    if key not in cache:
        rows = (
            await db.execute(
                select(KpiGroup.code, KpiGroup.title, KpiGroup.counts_as_extra)
                .where(
                    KpiGroup.is_active.is_(True),
                    KpiGroup.portal_account_id.in_(
                        select(Company.portal_account_id).where(Company.id.in_(key)).scalar_subquery()
                    ),
                )
                .order_by(KpiGroup.sort_order, KpiGroup.id)
            )
            if key
            else []
        )
        by_code: dict[str, GroupInfo] = {}
        for code, title, counts_as_extra in rows:
            by_code.setdefault(code, GroupInfo(code, title, bool(counts_as_extra)))
        cache[key] = list(by_code.values())
    return cache[key]


async def metric_catalog(db: AsyncSession, company_ids: Iterable[int]) -> MetricCatalog:
    """The request's plan/fact metric catalog: static metrics plus the active groups of `company_ids`' tenants."""
    groups = await active_groups(db, company_ids)
    return MetricCatalog([(group.code, group.title, group.counts_as_extra) for group in groups])


@dataclass(frozen=True)
class TenantGroup:
    id: int
    code: str
    title: str
    counts_as_extra: bool
    is_active: bool
    portal_account_id: int


async def tenant_groups(db: AsyncSession, company_ids: Iterable[int]) -> list[TenantGroup]:
    """Every group (archived too) of the tenants owning `company_ids`, by `sort_order` then id."""
    key = {int(company_id) for company_id in company_ids}
    if not key:
        return []
    rows = await db.execute(
        select(
            KpiGroup.id,
            KpiGroup.code,
            KpiGroup.title,
            KpiGroup.counts_as_extra,
            KpiGroup.is_active,
            KpiGroup.portal_account_id,
        )
        .where(
            KpiGroup.portal_account_id.in_(
                select(Company.portal_account_id).where(Company.id.in_(key)).scalar_subquery()
            )
        )
        .order_by(KpiGroup.sort_order, KpiGroup.id)
    )
    return [TenantGroup(*row) for row in rows]


def clear_group_cache(db: AsyncSession) -> None:
    """Forget the cached catalogs: a write to groups or membership in this session changes them."""
    db.info.pop(CATALOG_CACHE_KEY, None)
