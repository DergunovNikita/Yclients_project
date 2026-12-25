"""The branches a request may see and the one order every list of them uses.

A lower layer of the dashboard: it reads `models` and `dashboard_filters` and nothing from `dashboard_service`, which
imports it. The owner's order (`portal_branches.sort_order`) is read and written here; `branch_order_by` is the
ORDER BY every branch, staff and catalog list shares.
"""

from __future__ import annotations

from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from dashboard_filters import StaffSelection, branches_not_yet_left, factual_branch_date
from models import Company, PortalBranch, Staff


def branch_order_by() -> tuple:
    """ORDER BY keys of the one branch order every list uses.

    The owner's `portal_branches.sort_order` comes first (branches without a choice go last), then the
    opening date and id, which is also the whole order for a tenant that never set one. A correlated
    subquery instead of a join: `Company` is already in the FROM of every caller, and `company_id` is
    unique in `portal_branches`, so it yields at most one value.
    """
    chosen = (
        select(PortalBranch.sort_order)
        .where(PortalBranch.company_id == Company.id)
        .correlate_except(PortalBranch)
        .scalar_subquery()
    )
    return chosen.asc().nulls_last(), Company.reporting_start_date.asc().nulls_last(), Company.id.asc()


async def branch_company_ids(db: AsyncSession) -> Optional[list[int]]:
    """If portal_branches has rows, return allowed company ids; else None (all companies).

    A failing lookup must propagate: two of this function's callers are POST paths that treat `None` as
    "no restriction" and skip their own allow-check entirely, so swallowing an error would silently turn a
    write-path authorization check off.
    """
    rows = await db.execute(select(PortalBranch.company_id).order_by(PortalBranch.id.asc()))
    company_ids = [row[0] for row in rows.all()]
    return company_ids or None


async def resolve_allowed_company_ids(
    db: AsyncSession,
    allowed_company_ids: Optional[list[int]],
    force_allowed: bool,
) -> Optional[list[int]]:
    """Branches a caller may touch: `None` is unrestricted, and write paths skip their allow-check on it.

    `force_allowed` (a portal principal) makes the given list final, even when empty. Without it an explicit list
    stands, and no list falls back to the tenant-wide `portal_branches`.
    """
    if force_allowed:
        return allowed_company_ids or []
    if allowed_company_ids is not None:
        return allowed_company_ids
    return await branch_company_ids(db)


async def appointment_company_ids(
    db: AsyncSession,
    company_id: Optional[int],
    staff_id: Optional[StaffSelection],
    allowed_company_ids: Optional[list[int]] = None,
) -> list[int]:
    allowed_set = set(allowed_company_ids or []) if allowed_company_ids is not None else None
    if isinstance(staff_id, frozenset):
        # A group reaches the branches its members work in (an empty group, none), narrowed like a single
        # company / allowed scope.
        group_companies = {
            int(item)
            for item in (
                await db.execute(select(Staff.company_id).where(Staff.id.in_(sorted(staff_id))).distinct())
            ).scalars().all()
            if item is not None
        } if staff_id else set()
        if company_id is not None:
            group_companies &= {int(company_id)}
        if allowed_set is not None:
            group_companies &= {int(item) for item in allowed_set}
        return sorted(group_companies)
    if staff_id is not None:
        staff_company_id = await db.scalar(
            select(Staff.company_id).where(Staff.id == staff_id).limit(1)
        )
        if allowed_set is not None and staff_company_id not in allowed_set:
            return []
        return [int(staff_company_id)] if staff_company_id is not None else []
    if company_id is not None:
        if allowed_set is not None and company_id not in allowed_set:
            return []
        return [int(company_id)]

    if allowed_company_ids is not None:
        return [int(item) for item in allowed_company_ids]

    allowed = await branch_company_ids(db)
    if allowed is not None:
        return [int(item) for item in allowed]
    rows = (await db.execute(select(Company.id).order_by(Company.id.asc()))).scalars().all()
    return [int(item) for item in rows]


async def fetch_tenant_branch_order(db: AsyncSession, portal_account_id: int) -> list[dict[str, Any]]:
    """The tenant's branches in the effective order, with whether the owner fixed that order.

    A branch that left the tenant is not listed: there is nothing to order, and its `portal_branches` row stays.
    """
    rows = (
        await db.execute(
            select(Company.id, Company.title, PortalBranch.sort_order)
            .select_from(PortalBranch)
            .join(Company, Company.id == PortalBranch.company_id)
            .where(PortalBranch.portal_account_id == portal_account_id)
            .order_by(*branch_order_by())
        )
    ).all()
    branches = [{'id': row.id, 'title': row.title, 'sort_order': row.sort_order} for row in rows]
    return await branches_not_yet_left(db, branches, factual_branch_date())


async def save_branch_order(db: AsyncSession, portal_account_id: int, company_ids: list[int]) -> list[int]:
    """Store the owner's branch order; an empty list drops it and restores the default order.

    Raises:
        ValueError: the list is not exactly the branches the tenant has not left, each once. A partial list
            would leave the rest on the default order and interleave unpredictably with the chosen ones.
            Branches that left get no position and sort last.
    """
    # FOR UPDATE: two owners saving at once queue up instead of interleaving into a mixed order. By id, so
    # both lock the rows in the same sequence and cannot wait for each other crosswise.
    branches = (
        await db.execute(
            select(PortalBranch)
            .where(PortalBranch.portal_account_id == portal_account_id)
            .order_by(PortalBranch.id)
            .with_for_update()
        )
    ).scalars().all()
    current = await branches_not_yet_left(
        db, [{'id': branch.company_id} for branch in branches], factual_branch_date()
    )
    if company_ids and sorted(company_ids) != sorted(int(branch['id']) for branch in current):
        raise ValueError('company_ids must list each branch the tenant has not left exactly once')
    position = {company_id: index for index, company_id in enumerate(company_ids)}
    for branch in branches:
        branch.sort_order = position.get(branch.company_id)
    return list(company_ids)


async def fetch_branches(
    db: AsyncSession,
    allowed_company_ids: Optional[list[int]] = None,
    force_allowed: bool = False,
) -> list[dict[str, Any]]:
    allowed = await resolve_allowed_company_ids(db, allowed_company_ids, force_allowed)
    stmt = select(Company).order_by(*branch_order_by())
    if allowed is not None:
        stmt = stmt.where(Company.id.in_(allowed))
    rows = (await db.execute(stmt)).scalars().all()
    # Both dates are read-only here, but without them a trimmed branch looks identical to
    # an untrimmed one and the cutoff is only visible in the database.
    return [
        {
            'id': c.id,
            'title': c.title,
            'group_id': c.group_id,
            'reporting_start_date': (
                c.reporting_start_date.isoformat() if c.reporting_start_date else None
            ),
            'reporting_end_date': (
                c.reporting_end_date.isoformat() if c.reporting_end_date else None
            ),
        }
        for c in rows
    ]
