"""KPI groups of services: which active group a visit line belongs to and which groups the request's branches use.

A service belongs to a group per branch (`KpiGroupService`, keyed by the visit's branch and the line's service), and a
group is active / counts as extra per stretch of its life (`KpiGroupPeriod`). Both are versioned: a visit line is read
against the stretch valid on the visit's own date, so editing a group or regrouping a service changes the current
month onward and never a closed one. A group archived in a month is absent from that month only; the membership of an
archived group is kept so that restoring it restores its numbers.

The fact link never compares the visit's date with a column of another table. The membership stretch in force on a
visit is picked by SEGMENT: the dates at which any stretch starts or ends (`group_timeline`) cut time into segments, a
stretch covers a whole segment or none of it, so the stretch of a visit is decided by one constant point of the visit's
segment and the visit's date is compared with constants only. The group's flag and archive state come from the group's
period the stretch lies in, which the stretch POINTS at (`KpiGroupService.group_period_from`) and which is joined by
equality; this holds because a stretch never straddles a boundary of its group's stretches, and `kpi_group_admin` keeps
it so. The catalogs and the plan side, which are not joined to visit lines, read `KpiGroupPeriod` by date.
"""

from dataclasses import dataclass, replace
from datetime import date
from typing import Iterable

from sqlalchemy import and_, join, or_, select, union
from sqlalchemy.ext.asyncio import AsyncSession

from dashboard_filters import factual_branch_date
from plan_config import MetricCatalog
from models import (
    KPI_HISTORY_START,
    KPI_OPEN_END,
    Appointment,
    Company,
    FinancialTransaction,
    KpiGroup,
    KpiGroupPeriod,
    KpiGroupService,
    Transaction,
)

CATALOG_CACHE_KEY = 'kpi_group_catalog'
TIMELINE_CACHE_KEY = 'kpi_group_timeline'

# Answers the SPA recognises by text (`web/src/kpiGroups.js`: `kpiGroupErrorKey`, `kpiGroupsStateStale`,
# `planSettingsGroupGone`). Changing one means changing the page; `tests/test_kpi_error_contract.py` keeps them in step.
# The conflict is the exception: the page reads any 409 by its status, so its text is not compared.
KPI_GROUPS_CONFLICT_DETAIL = 'KPI groups were changed by someone else; reload and try again'
KPI_GROUP_TITLE_TAKEN_DETAIL = 'an active group with this title already exists'
KPI_GROUP_UNAVAILABLE_DETAIL = 'unknown or inactive KPI group for this branch'
KPI_GROUP_NOT_FOUND_DETAIL = 'KPI group not found'
PLAN_KPI_GROUP_GONE_DETAIL = 'unknown KPI group {group_id} for company {company_id}'

# Outer-join this (LEFT JOIN (membership JOIN group JOIN period) ON pair-and-date), or join it to keep grouped lines
# only. The date condition lives in `transaction_group_on(timeline)` / `financial_group_on(timeline)`: it names the
# visit's date, which the right side of an outer join cannot see. PostgreSQL keeps no statistics for inequality joins,
# so a comparison of the visit's date with a column of another table is a lottery, and three shapes were measured to
# hurt: (a) a SECOND inequality of the visit date against the group's stretch (membership x period) drove the join into
# a range scan of `appointments`, 1.1 s -> 118 s on one report path; (b) the group's flags stored on the big membership
# table made the planner see it as selective and start nested loops from it, 79 ms -> 470 ms (year) and 80 ms -> 4.4 s
# (a month of paid top services); (c) even ONE pair `membership.valid_from <= appointments.date < membership.valid_to`
# is estimated at a ninth of the rows, so the planner expects 15 rows instead of 2883 and nests a loop over a 240k-row
# subquery, 0.3 s -> 24 s for the extra services of one branch. So the visit's date is compared with constants only (the
# segments of `_in_force_on`), and the group's period is joined by EQUALITY on the pointer `group_period_from` only. No
# subqueries, CASE or COALESCE around the date or the pointer: each helped one path and broke another. Tenant match
# (group of the branch's tenant) is kept on the write side, not here: a per-row subquery cost 25-50% on heavy reports.
# Writes enforce it, and `reassign_branch_from_admin_only_tenant` clears a moved branch's rows.
ACTIVE_GROUP_LINK = join(
    join(KpiGroupService, KpiGroup, KpiGroup.id == KpiGroupService.group_id),
    KpiGroupPeriod,
    and_(
        KpiGroupPeriod.group_id == KpiGroupService.group_id,
        KpiGroupPeriod.valid_from == KpiGroupService.group_period_from,
    ),
)
# True on lines whose group counted as an extra service on the visit's date; NULL (so not true) when the line has no
# active group. Valid only together with the date condition of the `*_group_on(timeline)` clause that joined the link.
IS_EXTRA_GROUP = KpiGroupPeriod.counts_as_extra.is_(True)
# The stretch in force now, for the screens that edit groups and services (reports never use these).
CURRENT_MEMBERSHIP = KpiGroupService.valid_to == KPI_OPEN_END
CURRENT_PERIOD = KpiGroupPeriod.valid_to == KPI_OPEN_END


def definition_month() -> date:
    """First day of the current branch-time month: the day an edit of a group or a service takes effect from."""
    return factual_branch_date().replace(day=1)


def _in_force_on(timeline: tuple[date, ...]):
    """The membership stretch in force on the visit's date, its group's period being active.

    One term per segment of `timeline`: the visit's date lies in the segment (constants only) and the stretch covers the
    segment's point. The first segment has no lower bound, the last none above; with an empty timeline there is a single
    segment and the visit's date does not appear at all.
    """
    points = (KPI_HISTORY_START, *timeline)
    segments = []
    for index, point in enumerate(points):
        bounds = []
        if index > 0:
            bounds.append(Appointment.date >= point)
        if index + 1 < len(points):
            bounds.append(Appointment.date < points[index + 1])
        segments.append(and_(*bounds, KpiGroupService.valid_from <= point, point < KpiGroupService.valid_to))
    return and_(or_(*segments), KpiGroupPeriod.is_active.is_(True))


async def group_timeline(db: AsyncSession) -> tuple[date, ...]:
    """Ascending dates at which any membership stretch of any tenant starts or ends, without the two sentinels.

    Cached per request session and dropped by `clear_group_cache`. A write that adds a stretch goes through
    `kpi_group_admin`, which clears the cache; deleting a branch's rows (`reassign_branch_from_admin_only_tenant`) can
    only leave a boundary too many, which cuts a segment in two and changes nothing.
    """
    if TIMELINE_CACHE_KEY not in db.info:
        starts = select(KpiGroupService.valid_from).where(KpiGroupService.valid_from > KPI_HISTORY_START)
        ends = select(KpiGroupService.valid_to).where(KpiGroupService.valid_to < KPI_OPEN_END)
        db.info[TIMELINE_CACHE_KEY] = tuple(sorted(row[0] for row in await db.execute(union(starts, ends))))
    return db.info[TIMELINE_CACHE_KEY]


@dataclass(frozen=True)
class GroupInfo:
    code: str
    title: str
    counts_as_extra: bool


def transaction_group_on(timeline: tuple[date, ...]):
    """ON clause linking a visit line to the membership in force on the visit's date, by branch and service.

    `timeline` is `await group_timeline(db)`; it has no default on purpose, so a caller that forgets it fails instead of
    reading no history.
    """
    return and_(
        KpiGroupService.service_id == Transaction.service_id,
        KpiGroupService.company_id == Appointment.company_id,
        _in_force_on(timeline),
    )


def financial_group_on(timeline: tuple[date, ...]):
    """The same pair and date for a payment, whose service is `sold_item_id` (the date is its visit's)."""
    return and_(
        KpiGroupService.service_id == FinancialTransaction.sold_item_id,
        KpiGroupService.company_id == Appointment.company_id,
        _in_force_on(timeline),
    )


async def active_groups(db: AsyncSession, company_ids: Iterable[int], start: date, end: date) -> list[GroupInfo]:
    """Groups of the tenants owning `company_ids` that were active on some day of `start`..`end`, by `sort_order`
    then id; `counts_as_extra` is the flag of the group's latest stretch inside the range.

    Cached per request session. A scope spanning tenants (API key only) merges groups by code; the title comes from
    the first group in order.
    """
    key = (frozenset(int(company_id) for company_id in company_ids), start, end)
    cache = db.info.setdefault(CATALOG_CACHE_KEY, {})
    if key not in cache:
        company_key = key[0]
        rows = (
            await db.execute(
                select(KpiGroup.id, KpiGroup.code, KpiGroup.title, KpiGroupPeriod.counts_as_extra)
                .join(KpiGroupPeriod, KpiGroupPeriod.group_id == KpiGroup.id)
                .where(
                    KpiGroupPeriod.is_active.is_(True),
                    KpiGroupPeriod.valid_from <= end,
                    KpiGroupPeriod.valid_to > start,
                    KpiGroup.portal_account_id.in_(
                        select(Company.portal_account_id).where(Company.id.in_(company_key)).scalar_subquery()
                    ),
                )
                .order_by(KpiGroup.sort_order, KpiGroup.id, KpiGroupPeriod.valid_from)
            )
            if company_key
            else []
        )
        by_code: dict[str, GroupInfo] = {}
        owner: dict[str, int] = {}
        for group_id, code, title, counts_as_extra in rows:
            if code not in by_code:
                by_code[code] = GroupInfo(code, title, bool(counts_as_extra))
                owner[code] = group_id
            elif owner[code] == group_id:
                by_code[code] = replace(by_code[code], counts_as_extra=bool(counts_as_extra))
        cache[key] = list(by_code.values())
    return cache[key]


async def metric_catalog(db: AsyncSession, company_ids: Iterable[int], start: date, end: date) -> MetricCatalog:
    """The request's plan/fact metric catalog: static metrics plus the groups active on some day of `start`..`end`.

    A plan is always one month, so for it `extra_codes` are exactly the groups counting as extra in that month.
    """
    groups = await active_groups(db, company_ids, start, end)
    return MetricCatalog([(group.code, group.title, group.counts_as_extra) for group in groups])


@dataclass(frozen=True)
class TenantGroup:
    id: int
    code: str
    title: str
    counts_as_extra: bool
    is_active: bool
    portal_account_id: int


async def tenant_groups(db: AsyncSession, company_ids: Iterable[int], on: date | None = None) -> list[TenantGroup]:
    """Every group (archived too) of the tenants owning `company_ids`, by `sort_order` then id.

    With `on`, the state each group had on that day, and only groups that already existed then; without it, the state in
    force now.
    """
    key = {int(company_id) for company_id in company_ids}
    if not key:
        return []
    state = (
        and_(KpiGroupPeriod.valid_from <= on, on < KpiGroupPeriod.valid_to) if on is not None else CURRENT_PERIOD
    )
    rows = await db.execute(
        select(
            KpiGroup.id,
            KpiGroup.code,
            KpiGroup.title,
            KpiGroupPeriod.counts_as_extra,
            KpiGroupPeriod.is_active,
            KpiGroup.portal_account_id,
        )
        .join(KpiGroupPeriod, KpiGroupPeriod.group_id == KpiGroup.id)
        .where(
            state,
            KpiGroup.portal_account_id.in_(
                select(Company.portal_account_id).where(Company.id.in_(key)).scalar_subquery()
            ),
        )
        .order_by(KpiGroup.sort_order, KpiGroup.id)
    )
    return [TenantGroup(*row) for row in rows]


def clear_group_cache(db: AsyncSession) -> None:
    """Forget the cached catalogs and timeline: a write to groups or membership in this session changes them."""
    db.info.pop(CATALOG_CACHE_KEY, None)
    db.info.pop(TIMELINE_CACHE_KEY, None)
