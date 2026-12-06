"""Owner-facing management of KPI groups and of which group each branch service belongs to.

The fact side (which group a visit line counts in) lives in `kpi_groups`; this module only writes groups and
membership and lists them for the settings screens. Every write audits before `commit` and drops the request's
cached group catalog, so a read in the same session sees the change.
"""

from datetime import datetime
from typing import Any, Optional
from uuid import uuid4

from sqlalchemy import String, and_, cast, func, or_, select, tuple_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from api_types import INT32_MAX, INT32_MIN
from clock import utcnow
from dashboard_service import (
    _iso_datetime,
    _service_display_category,
    branch_order_by,
    branch_window_overlap_clause,
    factual_branch_date,
    factual_now,
    fetch_reporting_windows,
)
from kpi_groups import clear_group_cache
from models import Company, KpiGroup, KpiGroupService, ServiceCatalog
from portal_audit import log_portal_audit

TITLE_MAX_LENGTH = 60
KPI_GROUPS_CONFLICT_DETAIL = 'KPI groups were changed by someone else; reload and try again'
GROUP_FIELDS = ('title', 'counts_as_extra', 'is_active', 'sort_order')
# First key of the two-int advisory lock form, next to `PLAN_SETTINGS_LOCK_NAMESPACE` (7301); the second is the tenant.
KPI_GROUPS_LOCK_NAMESPACE = 7302


class KpiGroupsConflict(Exception):
    """A concurrent write took the same unique key (a first membership row, a group code) this one was inserting."""


class KpiGroupNotFound(Exception):
    """A group id that is not one of the tenant's groups."""


def _group_dict(group: KpiGroup, service_count: int) -> dict[str, Any]:
    return {
        'id': int(group.id),
        'code': group.code,
        'title': group.title,
        'counts_as_extra': bool(group.counts_as_extra),
        'is_active': bool(group.is_active),
        'sort_order': int(group.sort_order),
        'service_count': service_count,
    }


def _clean_title(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError('title must be a string')
    # Any run of whitespace (NBSP from pasted text, a newline) becomes one space: "Воск  " and "Воск" are one title.
    title = ' '.join(value.split())
    if not 1 <= len(title) <= TITLE_MAX_LENGTH or not title.isprintable():
        raise ValueError(f'title must be 1 to {TITLE_MAX_LENGTH} printable characters')
    return title


def _clean_sort_order(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not INT32_MIN <= value <= INT32_MAX:
        raise ValueError('sort_order must be a 32-bit integer')
    return value


def _clean_flag(name: str, value: Any) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f'{name} must be a boolean')
    return value


async def _lock_tenants(db: AsyncSession, portal_account_ids: set[int]) -> None:
    """Queue concurrent group writes of a tenant, taken before anything is read.

    A row lock cannot do it: a tenant without groups has nothing to lock, and two first creates would both pass the
    duplicate-title check. Locks are taken in id order so a batch over several tenants cannot deadlock a rival.
    """
    if db.get_bind().dialect.name != 'postgresql':
        return
    for tenant_id in sorted(portal_account_ids):
        await db.execute(select(func.pg_advisory_xact_lock(KPI_GROUPS_LOCK_NAMESPACE, tenant_id)))


async def _tenant_groups(db: AsyncSession, portal_account_id: int) -> list[KpiGroup]:
    return list(
        (
            await db.execute(
                select(KpiGroup).where(KpiGroup.portal_account_id == portal_account_id).order_by(KpiGroup.id)
            )
        ).scalars()
    )


def _assert_title_free(title: str, others: list[KpiGroup]) -> None:
    needle = title.lower()
    if any(group.is_active and group.title.lower() == needle for group in others):
        raise ValueError('an active group with this title already exists')


async def list_groups(db: AsyncSession, portal_account_id: int) -> list[dict[str, Any]]:
    """The tenant's groups, archived ones included, by `sort_order` then id."""
    service_count = (
        select(func.count())
        .select_from(KpiGroupService)
        .where(KpiGroupService.group_id == KpiGroup.id)
        .correlate(KpiGroup)
        .scalar_subquery()
    )
    rows = await db.execute(
        select(KpiGroup, service_count)
        .where(KpiGroup.portal_account_id == portal_account_id)
        .order_by(KpiGroup.sort_order, KpiGroup.id)
    )
    return [_group_dict(group, int(count)) for group, count in rows.all()]


async def create_group(
    db: AsyncSession,
    *,
    portal_account_id: int,
    actor_user_id: Optional[int],
    title: Any,
    counts_as_extra: bool = True,
) -> dict[str, Any]:
    title = _clean_title(title)
    counts_as_extra = _clean_flag('counts_as_extra', counts_as_extra)
    try:
        await _lock_tenants(db, {portal_account_id})
        existing = await _tenant_groups(db, portal_account_id)
        _assert_title_free(title, existing)
        now = utcnow()
        group = KpiGroup(
            portal_account_id=portal_account_id,
            # The code is `kpi_<id>`, known only after the insert; a throwaway keeps the unique key free until then.
            code=f'kpi_pending_{uuid4().hex}',
            title=title,
            counts_as_extra=counts_as_extra,
            is_active=True,
            sort_order=min(max((group.sort_order for group in existing), default=0) + 1, INT32_MAX),
            created_at=now,
            updated_at=now,
        )
        db.add(group)
        await db.flush()
        group.code = f'kpi_{group.id}'
        created = _group_dict(group, 0)
        await log_portal_audit(
            db,
            actor_user_id=actor_user_id,
            portal_account_id=portal_account_id,
            action='kpi_group.created',
            target_type='kpi_group',
            target_id=str(created['id']),
            metadata={key: created[key] for key in ('code', 'title', 'counts_as_extra', 'sort_order')},
        )
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise KpiGroupsConflict(KPI_GROUPS_CONFLICT_DETAIL) from None
    except Exception:
        await db.rollback()
        raise
    finally:
        clear_group_cache(db)
    return created


async def update_groups(
    db: AsyncSession,
    *,
    portal_account_id: int,
    actor_user_id: Optional[int],
    changes: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Apply a batch of partial group edits in one transaction, one audit event per changed group."""
    ids = [int(change['id']) for change in changes]
    if len(ids) != len(set(ids)):
        raise ValueError('duplicate group id')
    if not changes:
        return await list_groups(db, portal_account_id)
    try:
        await _lock_tenants(db, {portal_account_id})
        groups = {int(group.id): group for group in await _tenant_groups(db, portal_account_id)}
        if not set(ids) <= set(groups):
            raise KpiGroupNotFound('unknown KPI group')

        cleaners = {
            'title': _clean_title,
            'sort_order': _clean_sort_order,
            'counts_as_extra': lambda value: _clean_flag('counts_as_extra', value),
            'is_active': lambda value: _clean_flag('is_active', value),
        }
        edits: dict[int, dict[str, Any]] = {}
        for change in changes:
            group = groups[int(change['id'])]
            cleaned = {field: cleaner(change[field]) for field, cleaner in cleaners.items() if field in change}
            edits[group.id] = {field: value for field, value in cleaned.items() if value != getattr(group, field)}

        final_active = {
            group_id: edits.get(group_id, {}).get('is_active', group.is_active) for group_id, group in groups.items()
        }
        final_title = {
            group_id: edits.get(group_id, {}).get('title', group.title) for group_id, group in groups.items()
        }
        for group_id, edit in edits.items():
            if not final_active[group_id] or not ({'title', 'is_active'} & edit.keys()):
                continue
            needle = final_title[group_id].lower()
            if any(
                other_id != group_id and final_active[other_id] and final_title[other_id].lower() == needle
                for other_id in groups
            ):
                raise ValueError('an active group with this title already exists')

        now = utcnow()
        for group_id, edit in edits.items():
            if not edit:
                continue
            group = groups[group_id]
            old = {field: getattr(group, field) for field in edit}
            for field, value in edit.items():
                setattr(group, field, value)
            group.updated_at = now
            await log_portal_audit(
                db,
                actor_user_id=actor_user_id,
                portal_account_id=portal_account_id,
                action='kpi_group.updated',
                target_type='kpi_group',
                target_id=str(group_id),
                metadata={'changes': {field: {'old': old[field], 'new': edit[field]} for field in edit}},
            )
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise KpiGroupsConflict(KPI_GROUPS_CONFLICT_DETAIL) from None
    except Exception:
        await db.rollback()
        raise
    finally:
        clear_group_cache(db)
    return await list_groups(db, portal_account_id)


def _group_filter_clause(kpi_group: str):
    """Clause on the outer-joined membership (`KpiGroupService`) and its group (`KpiGroup`) rows."""
    if kpi_group == 'unreviewed':
        return KpiGroupService.service_id.is_(None)
    if kpi_group == 'none':
        return and_(KpiGroupService.service_id.is_not(None), KpiGroupService.group_id.is_(None))
    if kpi_group == 'extra':
        return and_(KpiGroup.is_active.is_(True), KpiGroup.counts_as_extra.is_(True))
    if kpi_group.isdecimal() and int(kpi_group) <= INT32_MAX:
        return KpiGroupService.group_id == int(kpi_group)
    raise ValueError('kpi_group must be empty, unreviewed, none, extra or a group id')


def _today_branches_clause():
    # The catalogue is a setting, not a report, so there is no period to cut against: the question is whether the
    # branch is the tenant's today. A branch that has left keeps its history in the reports, but its services stop
    # being ours to edit.
    today = factual_branch_date()
    return branch_window_overlap_clause(ServiceCatalog.company_id, today, today)


async def fetch_dashboard_services(
    db: AsyncSession,
    *,
    company_id: int | None = None,
    q: str | None = None,
    category: str | None = None,
    kpi_group: str | None = None,
    allowed_company_ids: list[int] | None = None,
) -> dict[str, Any]:
    """Active catalog services of the branches the tenant still owns, with their group, and the groups to pick from.

    `unreviewed_count` ignores every filter but the caller's branch access: it is the size of the backlog.
    """
    kpi_group = (kpi_group or '').strip()
    group_clause = _group_filter_clause(kpi_group) if kpi_group else None
    scope = [ServiceCatalog.is_active.is_(True), _today_branches_clause()]
    if allowed_company_ids is not None:
        scope.append(ServiceCatalog.company_id.in_(allowed_company_ids))
    listed = list(scope)
    if company_id is not None:
        listed.append(ServiceCatalog.company_id == company_id)
    if q:
        # `%` and `_` typed into the search box are text, not wildcards.
        listed.append(
            or_(
                func.lower(ServiceCatalog.title).contains(q.strip().lower(), autoescape=True),
                cast(ServiceCatalog.service_id, String).contains(q.strip(), autoescape=True),
            )
        )
    if group_clause is not None:
        listed.append(group_clause)

    # company_id/service_id (the table's own primary key) as the final tiebreaker: two services can otherwise share a
    # company+category+title and swap places whenever the query plan changes.
    rows = (
        await db.execute(
            select(
                ServiceCatalog.company_id,
                Company.title.label('company_title'),
                Company.portal_account_id,
                ServiceCatalog.service_id,
                ServiceCatalog.title,
                ServiceCatalog.category_title,
                ServiceCatalog.updated_at,
                KpiGroupService.service_id.label('member_service_id'),
                KpiGroupService.group_id,
                KpiGroupService.updated_at.label('member_updated_at'),
            )
            .select_from(ServiceCatalog)
            .join(Company, Company.id == ServiceCatalog.company_id)
            .outerjoin(
                KpiGroupService,
                and_(
                    KpiGroupService.company_id == ServiceCatalog.company_id,
                    KpiGroupService.service_id == ServiceCatalog.service_id,
                ),
            )
            .outerjoin(KpiGroup, KpiGroup.id == KpiGroupService.group_id)
            .where(*listed)
            .order_by(
                *branch_order_by(),
                ServiceCatalog.category_title.asc(),
                ServiceCatalog.title.asc(),
                ServiceCatalog.company_id.asc(),
                ServiceCatalog.service_id.asc(),
            )
        )
    ).all()

    out_rows = []
    for row in rows:
        stamps = [stamp for stamp in (row.updated_at, row.member_updated_at) if stamp is not None]
        out_rows.append({
            'company_id': int(row.company_id),
            'company_title': row.company_title,
            'portal_account_id': int(row.portal_account_id) if row.portal_account_id is not None else None,
            'service_id': int(row.service_id),
            'title': row.title or '',
            'category_title': _service_display_category(row.category_title, row.title),
            'kpi_group_id': int(row.group_id) if row.group_id is not None else None,
            'reviewed': row.member_service_id is not None,
            'updated_at': _iso_datetime(max(stamps)) if stamps else None,
        })
    categories = sorted({row['category_title'] for row in out_rows if row['category_title']})
    if category:
        out_rows = [row for row in out_rows if row['category_title'] == category]

    branch_ids = select(ServiceCatalog.company_id).where(*scope).distinct()
    if company_id is not None:
        branch_ids = branch_ids.where(ServiceCatalog.company_id == company_id)
    tenant_ids = select(Company.portal_account_id).where(Company.id.in_(branch_ids)).scalar_subquery()
    groups = (
        await db.execute(
            select(KpiGroup)
            .where(KpiGroup.portal_account_id.in_(tenant_ids))
            .order_by(KpiGroup.sort_order, KpiGroup.id)
        )
    ).scalars()
    unreviewed_count = (
        await db.execute(
            select(func.count())
            .select_from(ServiceCatalog)
            .outerjoin(
                KpiGroupService,
                and_(
                    KpiGroupService.company_id == ServiceCatalog.company_id,
                    KpiGroupService.service_id == ServiceCatalog.service_id,
                ),
            )
            .where(*scope, KpiGroupService.service_id.is_(None))
        )
    ).scalar_one()
    return {
        'rows': out_rows,
        'categories': categories,
        'groups': [
            {
                'id': int(group.id),
                'portal_account_id': int(group.portal_account_id),
                'title': group.title,
                'counts_as_extra': bool(group.counts_as_extra),
                'is_active': bool(group.is_active),
                'sort_order': int(group.sort_order),
            }
            for group in groups
        ],
        'total': len(out_rows),
        'unreviewed_count': int(unreviewed_count),
    }


async def _editable_service_catalog(
    db: AsyncSession,
    company_id: int,
    service_id: int,
    *,
    allowed_company_ids: list[int] | None,
) -> ServiceCatalog:
    if allowed_company_ids is not None and company_id not in set(allowed_company_ids):
        raise ValueError('company is not allowed')
    # The listing hides a branch that has left the tenant; a stale tab must not regroup its services,
    # which would rewrite the extra-service figures of history the reports still show.
    window = (await fetch_reporting_windows(db, [company_id])).get(company_id)
    if window is not None and window.end is not None and window.end < factual_branch_date():
        raise ValueError('company is not allowed')
    catalog = await db.get(ServiceCatalog, {'company_id': company_id, 'service_id': service_id})
    if catalog is None:
        raise ValueError('unknown service for company')
    return catalog


async def save_service_management(
    db: AsyncSession,
    *,
    row_changes: list[dict[str, Any]],
    allowed_company_ids: list[int] | None,
    actor_user_id: Optional[int],
    portal_account_id: Optional[int],
) -> dict[str, list[dict[str, Any]]]:
    """Validate and persist a batch of service-to-group assignments in one transaction, with one audit event.

    `kpi_group_id: None` stores the service as reviewed without a group. A group must be active and belong to the
    tenant that owns the service's branch.
    """
    if not row_changes:
        return {'rows': []}

    try:
        keys = [(int(change['company_id']), int(change['service_id'])) for change in row_changes]
        for key in keys:
            await _editable_service_catalog(db, *key, allowed_company_ids=allowed_company_ids)

        company_ids = {key[0] for key in keys}

        async def read_tenants() -> dict[int, Optional[int]]:
            rows = await db.execute(select(Company.id, Company.portal_account_id).where(Company.id.in_(company_ids)))
            return dict(rows.all())

        # The tenant of a branch decides which lock to take, so it is read again under the lock: a branch moved to
        # another tenant in between must not be judged against the groups of the old one.
        locked: set[int] = set()
        while True:
            tenants = await read_tenants()
            wanted = {tenant for tenant in tenants.values() if tenant is not None}
            if wanted <= locked:
                break
            await _lock_tenants(db, wanted - locked)
            locked |= wanted
        group_ids = {int(change['kpi_group_id']) for change in row_changes if change['kpi_group_id'] is not None}
        groups = {
            int(group.id): group
            for group in (await db.execute(select(KpiGroup).where(KpiGroup.id.in_(group_ids)))).scalars()
        } if group_ids else {}
        for (company_id, _), change in zip(keys, row_changes):
            group_id = change['kpi_group_id']
            if group_id is None:
                continue
            group = groups.get(int(group_id))
            if group is None or not group.is_active or group.portal_account_id != tenants.get(company_id):
                raise ValueError('unknown or inactive KPI group for this branch')

        memberships = {
            (int(row.company_id), int(row.service_id)): row
            for row in (
                await db.execute(
                    select(KpiGroupService).where(
                        tuple_(KpiGroupService.company_id, KpiGroupService.service_id).in_(keys)
                    )
                )
            ).scalars()
        }
        now: datetime = factual_now()
        audit_rows = []
        stamps: dict[tuple[int, int], datetime] = {}
        for key, change in zip(keys, row_changes):
            new_group_id = int(change['kpi_group_id']) if change['kpi_group_id'] is not None else None
            row = memberships.get(key)
            if row is not None:
                old_group_id = int(row.group_id) if row.group_id is not None else None
                if old_group_id == new_group_id:
                    stamps[key] = row.updated_at
                    continue
            else:
                old_group_id = None
            audit_rows.append({
                'company_id': key[0],
                'service_id': key[1],
                'old_group_id': old_group_id,
                'new_group_id': new_group_id,
                'old_reviewed': row is not None,
            })
            stamps[key] = now
            if row is None:
                db.add(KpiGroupService(company_id=key[0], service_id=key[1], group_id=new_group_id, updated_at=now))
            else:
                row.group_id = new_group_id
                row.updated_at = now

        if audit_rows:
            await db.flush()
            await log_portal_audit(
                db,
                actor_user_id=actor_user_id,
                portal_account_id=portal_account_id,
                action='kpi_group_services.updated',
                target_type='kpi_group_services',
                metadata={'rows': audit_rows},
            )
        await db.commit()
    except IntegrityError:
        # A rival's first membership row can surface at any autoflush of the batch, not only the explicit flush.
        await db.rollback()
        raise KpiGroupsConflict(KPI_GROUPS_CONFLICT_DETAIL) from None
    except Exception:
        await db.rollback()
        raise
    finally:
        clear_group_cache(db)
    return {
        'rows': [
            {
                'company_id': key[0],
                'service_id': key[1],
                'kpi_group_id': int(change['kpi_group_id']) if change['kpi_group_id'] is not None else None,
                'reviewed': True,
                'mutation_updated_at': _iso_datetime(stamps[key]),
            }
            for key, change in zip(keys, row_changes)
        ],
    }
