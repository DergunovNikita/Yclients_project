"""Aggregated metrics for the product dashboard (JSON for SPA / Chart.js)."""

from __future__ import annotations

import logging
import math
from collections import defaultdict
from collections.abc import Callable, Collection
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any, Optional
from zoneinfo import ZoneInfo

from sqlalchemy import Date as SQLDate
from sqlalchemy import (
    String,
    Time as SQLTime,
    and_,
    case,
    cast,
    exists,
    extract,
    func,
    not_,
    or_,
    select,
)
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

import yclients_analytics
from config import DEFAULT_BRANCH_TIMEZONE
from models import (
    AccountCatalog,
    Appointment,
    Company,
    FinancialTransaction,
    GoodTransaction,
    KpiGroup,
    KpiGroupPeriod,
    PlanBranchGroupSetting,
    PlanBranchSetting,
    PlanMetric,
    PlanStaffInput,
    PORTAL_MIRROR_POSITIONS,
    ServiceCatalog,
    Staff,
    StaffPositionMonth,
    StaffSchedule,
    SyncSourceState,
    Transaction,
    is_service_staff_name,
)
from plan_config import (
    ADMIN_METRIC_CODES,
    OPZ_QTY_CODE,
    REVIEWS_QTY_CODE,
    STAFF_CATEGORIES,
    STAFF_CATEGORY_LABELS,
    MetricCatalog,
    metric_scope_for_category,
    normalize_staff_category,
)
from plan_fact_payload import (
    client_fact_diagnostics,
    derive_metric_values,
    goods_kpi_execution_payload,
    is_visible_staff_row,
    metric_cells,
    plan_fact_metric_keys,
    plan_fact_period_keys,
    round_optional,
    selected_staff_plan_payload,
    staff_leaderboards_payload,
    sum_metric_components,
)
from kpi_groups import (
    ACTIVE_GROUP_LINK,
    IS_EXTRA_GROUP,
    GroupInfo,
    active_groups,
    metric_catalog,
    financial_group_on,
    group_timeline,
    transaction_group_on,
)
from sync_control import PERSONAL_ACCOUNT_SOURCE, STAFF_SCHEDULE_SOURCE
from dashboard_filters import (
    COMPLETED_ATTENDANCE,
    DateRange,
    StaffSelection,
    appointment_factual_at_condition,
    appt_revenue_filters,
    branch_local_moment,
    branch_timezone,
    branch_window_overlap_clause,
    branches_not_yet_left,
    business_appointment_condition,
    coerce_date,
    coerce_time,
    company_scope_clause,
    company_timezone_names,
    cosmetics_goods_clause,
    _direct_payment_filters,
    _direct_revenue_stmt,
    factual_branch_date,
    factual_now,
    fetch_reporting_windows,
    _financial_account_join,
    financial_appointment_branches_union,
    _financial_attributed_staff_id,
    _financial_service_catalog_join,
    goods_revenue_filters,
    local_event_moment,
    month_window,
    physical_account_condition,
    reporting_window_clause,
    request_cache,
    schedule_slot_covers_local_moment,
    service_group_key,
    service_paid_filters,
    service_revenue_union,
    staff_match,
    transaction_service_catalog_join,
)
from staff_roles import (
    BranchStaffContext,
    administrator_role_periods_by_company,
    counts_as_staff,
    period_relevant_staff_clause,
    role_segments_with_events,
    staff_role_periods_by_company,
    staff_role_periods_by_staff,
    staff_row_category,
)
from opz_events import (
    OpzEvent,
    fetch_opz_events,
    first_visit_count,
    first_visit_join,
    scope_opz_events,
)
from branches import (
    branch_company_ids,
    branch_order_by,
    fetch_branches,
    resolve_allowed_company_ids,
)
from manual_fact_values import (
    apply_manual_opz,
    countable_manual_months,
    manual_fact_values_by_staff,
    manual_fact_values_for_role_periods,
    manual_opz_scope_total,
)
from plan_values import (
    BRANCH_SETTING_FIELDS,
    STAFF_INPUT_FIELDS,
    setting_display_value,
    staff_metric_values_from_input,
)

logger = logging.getLogger('yclients.dashboard')

PLAN_SETTINGS_SOURCE = 'dashboard_plan_settings'

PLAN_RULE_METRIC_CODES = {
    'cosmo_pct': 'cosmo_qty',
    'opz_pct': 'opz_qty',
}


@dataclass(frozen=True)
class AdminAssignmentEvent:
    event_id: int
    event_date: date
    event_moment: Any
    created_user_id: Optional[int]


@dataclass(frozen=True)
class AdministratorServiceScope:
    is_administrator: bool
    company_id: Optional[int] = None
    source_status: str = 'ready'
    missing_sources: tuple[str, ...] = ()
    appointment_condition: Any = None
    appointment_count: int = 0
    unique_client_count: int = 0


def _pct_change(current: float, previous: float) -> Optional[float]:
    if previous == 0:
        # No base to compare with: a made-up "+100 %" would contradict the report comparison block, which shows a dash.
        return None
    return round(100.0 * (current - previous) / previous, 2)


def _optional_pct_change(
    current: Optional[float],
    previous: Optional[float],
) -> Optional[float]:
    if current is None or previous is None:
        return None
    return _pct_change(current, previous)


def _safe_div(numerator: float, denominator: float) -> float:
    return float(numerator or 0) / float(denominator or 0) if denominator else 0.0


def _appointment_shares(counts: dict[str, int]) -> dict[str, int]:
    total = counts['total']
    fields = ('cancelled', 'completed', 'incomplete')
    if total == 0:
        return {field: 0 for field in fields}

    exact = {field: 100.0 * counts[field] / total for field in fields}
    shares = {field: math.floor(exact[field]) for field in fields}
    remainder = 100 - sum(shares.values())
    ranked = sorted(
        fields,
        key=lambda field: (-(exact[field] - shares[field]), fields.index(field)),
    )
    for field in ranked[:remainder]:
        shares[field] += 1
    return shares


def _unavailable_appointments_breakdown() -> dict[str, Any]:
    return {
        'source_status': 'unavailable',
        'total': None,
        'cancelled': None,
        'completed': None,
        'incomplete': None,
        'total_share_pct': None,
        'cancelled_share_pct': None,
        'completed_share_pct': None,
        'incomplete_share_pct': None,
    }


def _ready_appointments_breakdown(
    counts: dict[str, int],
    source_status: str = 'ready',
    local_reason: Optional[str] = None,
) -> dict[str, Any]:
    """The appointment cards' payload; `local_reason` says why the local count stands in for YClients' own."""
    if any(counts[field] < 0 for field in ('total', 'cancelled', 'completed', 'incomplete')):
        return _unavailable_appointments_breakdown()
    if counts['cancelled'] + counts['completed'] + counts['incomplete'] != counts['total']:
        return _unavailable_appointments_breakdown()

    shares = _appointment_shares(counts)
    return {
        'source_status': source_status,
        **({'local_reason': local_reason} if local_reason else {}),
        **counts,
        'total_share_pct': 100 if counts['total'] else 0,
        'cancelled_share_pct': shares['cancelled'],
        'completed_share_pct': shares['completed'],
        'incomplete_share_pct': shares['incomplete'],
    }


async def _local_appointments_breakdown(
    db: AsyncSession,
    company_ids: list[int],
    start: date,
    end: date,
    staff_id: Optional[StaffSelection] = None,
    factual_at: Optional[datetime] = None,
    *,
    local_reason: str,
) -> dict[str, Any]:
    """Appointment counts from the synchronized records.

    `local_reason`: `period_includes_today` (YClients' stats do not cover today), `reporting_window` (they know
    nothing about a branch's reporting window), `staff_group` (they filter one employee at most) or `upstream_error`
    (the only one that is a degradation).
    """
    if not company_ids:
        return _ready_appointments_breakdown(
            {'total': 0, 'cancelled': 0, 'completed': 0, 'incomplete': 0},
            source_status='local',
            local_reason=local_reason,
        )
    filters = [
        Appointment.company_id.in_(company_ids),
        Appointment.date >= start,
        Appointment.date <= end,
        business_appointment_condition(),
        reporting_window_clause(Appointment.company_id, Appointment.date),
    ]
    if factual_at is not None:
        filters.append(appointment_factual_at_condition(factual_at))
    if staff_id is not None:
        filters.append(staff_match(Appointment.staff_id, staff_id))
    row = (
        await db.execute(
            select(
                func.count(Appointment.id).label('total'),
                func.coalesce(
                    func.sum(case((Appointment.attendance == -1, 1), else_=0)),
                    0,
                ).label('cancelled'),
                func.coalesce(
                    func.sum(case((Appointment.attendance == COMPLETED_ATTENDANCE, 1), else_=0)),
                    0,
                ).label('completed'),
                func.coalesce(
                    func.sum(
                        case(
                            (
                                and_(
                                    Appointment.attendance != COMPLETED_ATTENDANCE,
                                    Appointment.attendance != -1,
                                ),
                                1,
                            ),
                            else_=0,
                        )
                    ),
                    0,
                ).label('incomplete'),
            ).where(*filters)
        )
    ).one()
    return _ready_appointments_breakdown(
        {
            'total': int(row.total or 0),
            'cancelled': int(row.cancelled or 0),
            'completed': int(row.completed or 0),
            'incomplete': int(row.incomplete or 0),
        },
        source_status='local',
        local_reason=local_reason,
    )


async def _appointment_company_ids(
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


async def _fetch_appointments_breakdown(
    db: AsyncSession,
    company_ids: list[int],
    start: date,
    end: date,
    staff_id: Optional[StaffSelection] = None,
    factual_at: Optional[datetime] = None,
) -> dict[str, Any]:
    if isinstance(staff_id, frozenset):
        # YClients' record stats can filter one employee only; a group is counted from the synced records.
        return await _local_appointments_breakdown(
            db, company_ids, start, end, staff_id, factual_at, local_reason='staff_group'
        )
    if factual_at is not None and end >= factual_branch_date(factual_at):
        return await _local_appointments_breakdown(
            db,
            company_ids,
            start,
            end,
            staff_id,
            factual_at,
            local_reason='period_includes_today',
        )

    # Upstream record stats know nothing about the reporting window, so a scope with a
    # cutoff would show untrimmed record cards next to trimmed KPIs and charts. The local
    # counts are not simply "upstream minus out-of-window rows" — they also drop waitlist
    # and administrator records — so switching per period would put two periods of the same
    # scope on different definitions and let a subset report more records than its
    # superset. The choice is therefore made per scope, not per period.
    if await fetch_reporting_windows(db, company_ids):
        return await _local_appointments_breakdown(
            db, company_ids, start, end, staff_id, factual_at, local_reason='reporting_window'
        )

    try:
        counts = await yclients_analytics.fetch_record_stats(company_ids, start, end, staff_id, db=db)
    except yclients_analytics.YClientsAnalyticsError:
        return await _local_appointments_breakdown(
            db, company_ids, start, end, staff_id, factual_at, local_reason='upstream_error'
        )
    return _ready_appointments_breakdown(counts)


async def fetch_appointments_breakdown(
    db: AsyncSession,
    start: date,
    end: date,
    company_id: Optional[int] = None,
    staff_id: Optional[StaffSelection] = None,
    allowed_company_ids: Optional[list[int]] = None,
    factual_at: Optional[datetime] = None,
) -> dict[str, Any]:
    company_ids = await _appointment_company_ids(db, company_id, staff_id, allowed_company_ids)
    return await _fetch_appointments_breakdown(
        db,
        company_ids,
        start,
        end,
        staff_id,
        factual_at,
    )


async def _goods_sold_count(
    db: AsyncSession,
    dr: DateRange,
    company_id: Optional[int],
    staff_id: Optional[StaffSelection] = None,
    allowed_company_ids: Optional[list[int]] = None,
    factual_at: Optional[datetime] = None,
) -> float:
    sold_qty = func.coalesce(
        func.sum(func.abs(func.coalesce(GoodTransaction.amount, 0.0))),
        0.0,
    )
    stmt = (
        select(sold_qty.label('qty'))
        .where(
            goods_revenue_filters(
                dr.start,
                dr.end,
                company_id,
                staff_id,
                allowed_company_ids,
                factual_at,
            )
        )
    )
    row = (await db.execute(stmt)).one()
    return float(row.qty or 0)


async def _personal_account_coverage(
    db: AsyncSession, company_ids: list[int]
) -> dict[int, tuple[Optional[date], Optional[date]]]:
    """Synced top-up range per branch.

    Deliberately NOT cached like fetch_reporting_windows/company_timezone_names: unlike
    those, sync_source_states can change between two calls on the same session (workers
    write it independently of a dashboard request, and tests exercise exactly that by
    mutating it mid-session), so a db.info cache would read a stale coverage verdict
    instead of the current one. A caller that asks for several periods of one request
    (`fetch_summary`) reads it once and passes it on as `covered_ranges`.
    """
    if not company_ids:
        return {}
    return {
        int(row.company_id): (coerce_date(row.period_start), coerce_date(row.period_end))
        for row in (
            await db.execute(
                select(
                    SyncSourceState.company_id,
                    SyncSourceState.period_start,
                    SyncSourceState.period_end,
                ).where(
                    SyncSourceState.company_id.in_(company_ids),
                    SyncSourceState.source == PERSONAL_ACCOUNT_SOURCE,
                )
            )
        ).all()
    }


async def _source_coverage_status(
    db: AsyncSession,
    start: date,
    end: date,
    company_id: Optional[int],
    staff_id: Optional[StaffSelection],
    company_ids_override: Optional[list[int]] = None,
    covered_ranges: Optional[dict[int, tuple[Optional[date], Optional[date]]]] = None,
) -> tuple[str, list[str]]:
    company_ids = (
        company_ids_override
        if company_ids_override is not None
        else await _appointment_company_ids(db, company_id, staff_id)
    )
    if not company_ids:
        return 'partial', ['personal_account_topups']
    reporting_windows = await fetch_reporting_windows(db, company_ids)
    if covered_ranges is None:
        covered_ranges = await _personal_account_coverage(db, company_ids)
    reportable = 0
    for item_company_id in company_ids:
        # A branch contributes no facts outside its reporting window, so demanding sync
        # coverage there would degrade a period the branch simply predates — or one that
        # runs past its departure, where syncing stopped on purpose.
        window = reporting_windows.get(item_company_id)
        required = window.intersect(start, end) if window is not None else (start, end)
        if required is None:
            continue
        reportable += 1
        required_start, required_end = required
        covered = covered_ranges.get(item_company_id)
        if covered is None or covered[0] > required_start or covered[1] < required_end:
            return 'partial', ['personal_account_topups']
    if not reportable:
        # Every branch in scope is outside this period; there is nothing to certify,
        # so do not present the resulting zeroes as factual.
        return 'partial', ['personal_account_topups']
    return 'ready', []


async def _completed_visit_counts(
    db: AsyncSession,
    dr: DateRange,
    company_id: Optional[int],
    staff_id: Optional[StaffSelection],
    allowed_company_ids: Optional[list[int]],
    factual_at: Optional[datetime],
) -> tuple[int, int]:
    """Completed visits and distinct clients of a period: the Overview's denominators."""
    row = (
        await db.execute(
            select(
                func.count(func.distinct(Appointment.id)).label('completed_appointments'),
                func.count(func.distinct(Appointment.client_id)).label('unique_clients'),
            ).where(
                appt_revenue_filters(
                    dr.start,
                    dr.end,
                    company_id,
                    staff_id,
                    allowed_company_ids=allowed_company_ids,
                    factual_at=factual_at,
                )
            )
        )
    ).one()
    return int(row.completed_appointments or 0), int(row.unique_clients or 0)


AVERAGE_CHECK_SUMMARY_KEYS = (
    'source_status',
    'missing_components',
    'service_revenue',
    'goods_revenue',
    'topup_revenue',
    'completed_appointments',
    'unique_clients',
    'numerator',
    'denominator',
)


async def _average_check_block(
    db: AsyncSession,
    dr: DateRange,
    company_id: Optional[int],
    staff_id: Optional[StaffSelection] = None,
    allowed_company_ids: Optional[list[int]] = None,
    factual_at: Optional[datetime] = None,
    covered_ranges: Optional[dict[int, tuple[Optional[date], Optional[date]]]] = None,
) -> dict[str, Any]:
    completed_appointments, unique_clients = await _completed_visit_counts(
        db, dr, company_id, staff_id, allowed_company_ids, factual_at
    )

    service_revenue_branches = service_revenue_union(dr, company_id, staff_id, allowed_company_ids, factual_at)
    service_revenue = float(
        await db.scalar(
            select(func.coalesce(func.sum(service_revenue_branches.c.amount), 0.0))
        )
        or 0
    )

    # goods_revenue and topup_revenue both scan financial_transactions directly (no Appointment
    # join, unlike service_revenue above) and share the exact same base row filter,
    # direct_payment_filters, so they run as one scan with a SUM(CASE ...) column per bucket.
    # Moving a classifying condition from a WHERE into its bucket's CASE cannot change what
    # that bucket computes, whether or not the two conditions can overlap for a row.
    #
    # service_revenue is deliberately NOT folded in: it requires an INNER JOIN to Appointment,
    # which goods/topup transactions mostly do not have (an INNER JOIN would silently drop
    # them), and its base filter is a materially different rule — completed attendance,
    # business_appointment_condition, the visit-side reporting window — rather than just one
    # more classifying condition layered on direct_payment_filters.
    classification_row = (
        await db.execute(
            _direct_revenue_stmt(_direct_payment_filters(dr, company_id, allowed_company_ids, factual_at), staff_id)
        )
    ).one()
    classified_revenue = {
        'goods_revenue': float(classification_row.goods_revenue or 0),
        'topup_revenue': float(classification_row.topup_revenue or 0),
    }

    numerator = (
        service_revenue
        + classified_revenue['goods_revenue']
        + classified_revenue['topup_revenue']
    )
    denominator = completed_appointments
    source_status, missing_components = await _source_coverage_status(
        db,
        dr.start,
        dr.end,
        company_id,
        staff_id,
        company_ids_override=allowed_company_ids,
        covered_ranges=covered_ranges,
    )
    return {
        'source_status': source_status,
        'missing_components': missing_components,
        'service_revenue': service_revenue,
        'goods_revenue': classified_revenue['goods_revenue'],
        'topup_revenue': classified_revenue['topup_revenue'],
        'completed_appointments': completed_appointments,
        'unique_clients': unique_clients,
        'numerator': numerator,
        'denominator': denominator,
        'total': _safe_div(numerator, denominator),
    }


# YClients `account.type`: 0 is a cash drawer, 1 a cashless account. Everything else — and an
# account missing from the catalog altogether — still counts as revenue, so it gets its own
# bucket instead of vanishing from the sum.
ACCOUNT_TYPE_BUCKETS = {0: 'cash', 1: 'cashless'}
OTHER_ACCOUNT_BUCKET = 'other'


async def fetch_revenue_by_account_type(
    db: AsyncSession,
    dr: DateRange,
    company_ids: list[int],
    factual_at: Optional[datetime],
    by_month: bool = False,
    by_moment: bool = False,
) -> dict[Any, dict[str, float]]:
    """Overview revenue split by the type of the account it was paid into, per branch.

    Built from the same row sets `_average_check_block` sums (`service_revenue_union` plus
    the goods and top-up conditions over `_direct_payment_filters`), only grouped by branch
    and account type instead of collapsed, so the buckets add up to that revenue to the
    kopeck. No staff attribution: this is a branch-level view.

    With `by_month` the keys become `(company_id, first day of the payment month)`. Every row
    is windowed by its payment date alone (the visit date only meets the reporting window), so
    the months partition the period and add up to the unsplit buckets exactly.

    With `by_moment` the keys become `(company_id, payment moment)`: the stored, naive-UTC
    `FinancialTransaction.date` as is, for callers that attribute single payments (Yandex Pay shifts).
    """
    buckets: dict[Any, dict[str, float]] = {}
    if by_month:
        month_exprs = (extract('year', FinancialTransaction.date), extract('month', FinancialTransaction.date))
    elif by_moment:
        month_exprs = (FinancialTransaction.date,)
    else:
        month_exprs = ()
    month_columns = tuple(
        expr.label(name) for expr, name in zip(month_exprs, ('pay_year', 'pay_month') if by_month else ('pay_moment',))
    )

    def add(row: Any, amount: Any) -> None:
        bucket = ACCOUNT_TYPE_BUCKETS.get(row.account_type, OTHER_ACCOUNT_BUCKET)
        key: Any = int(row.company_id)
        if by_month:
            key = (key, date(int(row.pay_year), int(row.pay_month), 1))
        elif by_moment:
            key = (key, row.pay_moment)
        branch = buckets.setdefault(key, {name: 0.0 for name in (*ACCOUNT_TYPE_BUCKETS.values(), OTHER_ACCOUNT_BUCKET)})
        branch[bucket] += float(amount or 0)

    service_union = service_revenue_union(
        dr,
        None,
        None,
        company_ids,
        factual_at,
        extra_columns=(
            FinancialTransaction.company_id.label('company_id'),
            AccountCatalog.type.label('account_type'),
            *month_columns,
        ),
    )
    service_keys = [
        service_union.c.company_id,
        service_union.c.account_type,
        *(service_union.c[column.name] for column in month_columns),
    ]
    service_rows = await db.execute(
        select(*service_keys, func.coalesce(func.sum(service_union.c.amount), 0.0).label('amount')).group_by(
            *service_keys
        )
    )
    for row in service_rows.all():
        add(row, row.amount)

    direct_rows = await db.execute(
        _direct_revenue_stmt(
            _direct_payment_filters(dr, None, company_ids, factual_at),
            columns=(
                FinancialTransaction.company_id.label('company_id'),
                AccountCatalog.type.label('account_type'),
                *month_columns,
            ),
            group_by=(FinancialTransaction.company_id, AccountCatalog.type, *month_exprs),
        )
    )
    for row in direct_rows.all():
        add(row, row.goods_revenue + row.topup_revenue)
    return buckets


def _returning_bucket(count: int, total: int) -> dict[str, Any]:
    return {
        'count': count,
        'pct': 100.0 * _safe_div(float(count), float(total)),
    }


def _client_scope_filters(
    company_id: Optional[int],
    allowed_company_ids: Optional[list[int]],
    factual_at: Optional[datetime],
) -> list:
    """Completed, attributable visits of a known client: the history both client blocks read."""
    filters = [
        Appointment.attendance == COMPLETED_ATTENDANCE,
        Appointment.client_id.is_not(None),
        business_appointment_condition(),
        reporting_window_clause(Appointment.company_id, Appointment.date),
    ]
    scope = company_scope_clause(Appointment.company_id, company_id, allowed_company_ids)
    if scope is not None:
        filters.append(scope)
    if factual_at is not None:
        filters.append(appointment_factual_at_condition(factual_at))
    return filters


async def _client_visit_frequency_block(
    db: AsyncSession,
    dr: DateRange,
    company_id: Optional[int],
    staff_id: Optional[StaffSelection] = None,
    allowed_company_ids: Optional[list[int]] = None,
    factual_at: Optional[datetime] = None,
) -> dict[str, Any]:
    """Split the period's clients by how often they have ever visited the branch.

    Buckets follow the client's whole history, the way YClients counts them. A
    period-scoped count answers a different question and reads as a broken metric:
    almost nobody reaches four visits inside one month, so the 4+ bucket sits at
    zero while "one visit" swallows ~85% of the base.
    """
    scope_filters = _client_scope_filters(company_id, allowed_company_ids, factual_at)

    period_filters = [*scope_filters, Appointment.date >= dr.start, Appointment.date <= dr.end]
    if staff_id is not None:
        period_filters.append(staff_match(Appointment.staff_id, staff_id))

    current_clients = (
        select(Appointment.client_id.label('client_id'))
        .where(*period_filters)
        .group_by(Appointment.client_id)
        .subquery()
    )
    # The staff filter decides which clients are shown, not how often they came:
    # counting one master's visits would understate every client's history. The
    # window stops at the period end so a past period keeps reporting what was
    # true back then, like every other factual figure on the Overview.
    lifetime_visits = (
        select(
            Appointment.client_id.label('client_id'),
            func.count(Appointment.id).label('visit_count'),
        )
        .where(
            *scope_filters,
            Appointment.date <= dr.end,
            Appointment.client_id.in_(select(current_clients.c.client_id)),
        )
        .group_by(Appointment.client_id)
        .subquery()
    )
    row = (
        await db.execute(
            select(
                func.count(current_clients.c.client_id).label('total_clients'),
                func.coalesce(
                    func.sum(case((lifetime_visits.c.visit_count == 1, 1), else_=0)),
                    0,
                ).label('one_visit'),
                func.coalesce(
                    func.sum(
                        case(
                            (
                                and_(
                                    lifetime_visits.c.visit_count >= 2,
                                    lifetime_visits.c.visit_count <= 3,
                                ),
                                1,
                            ),
                            else_=0,
                        )
                    ),
                    0,
                ).label('two_to_three_visits'),
                func.coalesce(
                    func.sum(case((lifetime_visits.c.visit_count >= 4, 1), else_=0)),
                    0,
                ).label('four_plus_visits'),
            )
            .select_from(current_clients)
            .join(lifetime_visits, lifetime_visits.c.client_id == current_clients.c.client_id)
        )
    ).one()

    total_clients = int(row.total_clients or 0)
    one_visit = int(row.one_visit or 0)
    two_to_three_visits = int(row.two_to_three_visits or 0)
    four_plus_visits = int(row.four_plus_visits or 0)
    return {
        'total_clients': total_clients,
        'one_visit': _returning_bucket(one_visit, total_clients),
        'two_to_three_visits': _returning_bucket(two_to_three_visits, total_clients),
        'four_plus_visits': _returning_bucket(four_plus_visits, total_clients),
    }


async def _client_recency_block(
    db: AsyncSession,
    dr: DateRange,
    company_id: Optional[int],
    staff_id: Optional[StaffSelection] = None,
    allowed_company_ids: Optional[list[int]] = None,
    factual_at: Optional[datetime] = None,
) -> dict[str, Any]:
    scope_filters = _client_scope_filters(company_id, allowed_company_ids, factual_at)
    current_filters = list(scope_filters)
    if staff_id is not None:
        current_filters.append(staff_match(Appointment.staff_id, staff_id))

    current_clients = (
        select(Appointment.client_id.label('client_id'))
        .where(
            *current_filters,
            Appointment.date >= dr.start,
            Appointment.date <= dr.end,
        )
        .group_by(Appointment.client_id)
        .subquery()
    )
    first_visits = (
        select(
            Appointment.client_id.label('client_id'),
            func.min(Appointment.date).label('first_visit_date'),
        )
        .where(*scope_filters, Appointment.client_id.in_(select(current_clients.c.client_id)))
        .group_by(Appointment.client_id)
        .subquery()
    )
    row = (
        await db.execute(
            select(
                func.count(current_clients.c.client_id).label('total_clients'),
                func.coalesce(
                    func.sum(
                        case((first_visits.c.first_visit_date >= dr.start, 1), else_=0)
                    ),
                    0,
                ).label('new_clients'),
                func.coalesce(
                    func.sum(
                        case((first_visits.c.first_visit_date < dr.start, 1), else_=0)
                    ),
                    0,
                ).label('repeat_clients'),
            )
            .select_from(current_clients)
            .join(first_visits, first_visits.c.client_id == current_clients.c.client_id)
        )
    ).one()

    total_clients = int(row.total_clients or 0)
    new_clients = int(row.new_clients or 0)
    repeat_clients = int(row.repeat_clients or 0)
    return {
        'total_clients': total_clients,
        'new_clients': new_clients,
        'new_clients_pct': 100.0 * _safe_div(float(new_clients), float(total_clients)),
        'repeat_clients': repeat_clients,
        'repeat_clients_pct': 100.0 * _safe_div(float(repeat_clients), float(total_clients)),
    }


def _transaction_title_lookup():
    """Visit lines' own service titles, keyed by internal visit id and service id.

    A payment's `record_id` is the YClients (external) visit id, so payments reach this lookup
    through the matched `Appointment.id`, never through `record_id` itself.
    """
    return (
        select(
            Transaction.appointment_id.label('appointment_id'),
            Transaction.service_id.label('service_id'),
            func.min(func.nullif(Transaction.service_title, '')).label('service_title'),
        )
        .group_by(Transaction.appointment_id, Transaction.service_id)
        .subquery()
    )


async def _revenue_block(
    db: AsyncSession,
    dr: DateRange,
    company_id: Optional[int],
    staff_id: Optional[StaffSelection] = None,
    include_goods: bool = True,
    allowed_company_ids: Optional[list[int]] = None,
    factual_at: Optional[datetime] = None,
    extra_appointment_condition: Any = None,
) -> dict[str, Any]:
    """Extra-service counts and revenue for a period.

    Deliberately does not compute service/goods/total revenue, nor the visit and client
    counts: fetch_summary's only caller overwrites those fields with _average_check_block's
    right after calling this (see the `for block, average_check in (...)` loop there), which
    is the single implementation of "revenue for a period". Computing them here too used to
    mean the same business rule lived in two places kept in sync by hand, for a value that
    was thrown away on every call. The visit and client counts are the same two COUNT
    DISTINCTs over the same `appt_revenue_filters` that block runs.
    """
    cond = appt_revenue_filters(
        dr.start,
        dr.end,
        company_id,
        staff_id,
        allowed_company_ids=allowed_company_ids,
        factual_at=factual_at,
    )
    timeline = await group_timeline(db)
    extra_condition = IS_EXTRA_GROUP
    if extra_appointment_condition is not None:
        extra_condition = and_(
            extra_condition,
            extra_appointment_condition,
        )
    extra_client = case(
        (extra_condition, Appointment.client_id),
        else_=None,
    )
    service_count = func.coalesce(func.sum(func.coalesce(Transaction.amount, 0)), 0)
    extra_service_count = func.coalesce(
        func.sum(
            case(
                (extra_condition, func.coalesce(Transaction.amount, 0)),
                else_=0,
            )
        ),
        0,
    )
    counts_stmt = (
        select(
            service_count.label('service_count'),
            extra_service_count.label('extra_service_count'),
            func.count(func.distinct(extra_client)).label('extra_service_clients'),
        )
        .select_from(Appointment)
        .outerjoin(Transaction, Transaction.appointment_id == Appointment.id)
        .outerjoin(ACTIVE_GROUP_LINK, transaction_group_on(timeline))
        .where(cond)
    )
    # Only extra_amount is projected: the plain per-row amount would let us sum a
    # "service revenue" here too, but every caller already gets that number from
    # _average_check_block and discards this one (see the docstring above).
    extra_branches = financial_appointment_branches_union(
        lambda join_condition: (
            select(
                case(
                    (extra_condition, FinancialTransaction.amount),
                    else_=0.0,
                ).label('extra_amount'),
            )
            .select_from(FinancialTransaction)
            .join(Appointment, join_condition)
            .outerjoin(ACTIVE_GROUP_LINK, financial_group_on(timeline))
            .outerjoin(AccountCatalog, _financial_account_join())
            .where(
                service_paid_filters(
                    dr.start,
                    dr.end,
                    company_id,
                    staff_id,
                    allowed_company_ids=allowed_company_ids,
                    factual_at=factual_at,
                ),
                physical_account_condition(),
            )
        )
    )
    paid_stmt = select(
        func.coalesce(func.sum(extra_branches.c.extra_amount), 0.0).label('extra_service_revenue'),
    )
    row = (await db.execute(counts_stmt)).one()
    paid_row = (await db.execute(paid_stmt)).one()
    extra_service_revenue = float(paid_row.extra_service_revenue or 0)
    goods_count = (
        await _goods_sold_count(
            db, dr, company_id, staff_id, allowed_company_ids, factual_at
        )
        if include_goods
        else 0.0
    )
    return {
        'extra_service_revenue': extra_service_revenue,
        'service_count': float(row.service_count or 0),
        'goods_count': goods_count,
        'extra_service_count': float(row.extra_service_count or 0),
        'extra_service_clients': int(row.extra_service_clients or 0),
    }


EXTRA_SERVICE_FIELDS = (
    'extra_service_revenue',
    'extra_service_count',
    'extra_service_clients',
)


def _extra_service_metrics(
    block: dict[str, Any], scope: AdministratorServiceScope, appointments: float
) -> dict[str, Optional[float]]:
    """Extra-service figures of one period as the Overview shows them; `None` while the scope is not ready."""
    ready = scope.source_status == 'ready'
    revenue = float(block['extra_service_revenue']) if ready else None
    count = float(block['extra_service_count']) if ready else None
    clients = float(block['extra_service_clients']) if ready else None
    unique_clients = float(block['unique_clients'] or 0)
    appointment_denominator = float(scope.appointment_count) if scope.is_administrator else appointments
    client_denominator = float(scope.unique_client_count) if scope.is_administrator else unique_clients
    return {
        'revenue': revenue,
        'count': count,
        'clients': clients,
        'average': _safe_div(revenue, count) if revenue is not None and count is not None else None,
        'per_appointment_pct': 100.0 * _safe_div(count, appointment_denominator) if count is not None else None,
        'clients_pct': 100.0 * _safe_div(clients, client_denominator) if clients is not None else None,
    }


def _visit_count_metrics(
    cur_appointments: int, cur_unique_clients: int, prev_appointments: int, prev_unique_clients: int
) -> dict[str, Any]:
    cur_visits_per_client = _safe_div(float(cur_appointments), float(cur_unique_clients))
    prev_visits_per_client = _safe_div(float(prev_appointments), float(prev_unique_clients))
    return {
        'unique_clients': cur_unique_clients,
        'unique_clients_change_pct': _pct_change(float(cur_unique_clients), float(prev_unique_clients)),
        'visits_per_client': cur_visits_per_client,
        'visits_per_client_change_pct': _pct_change(cur_visits_per_client, prev_visits_per_client),
    }


async def _client_recency_metrics(
    db: AsyncSession,
    current_dr: DateRange,
    prev_dr: DateRange,
    company_id: Optional[int],
    staff_id: Optional[StaffSelection],
    allowed_company_ids: Optional[list[int]],
    factual_at: Optional[datetime],
) -> dict[str, Any]:
    """New and repeat client counts, shares and their change against the previous window."""
    cur, prev = [
        await _client_recency_block(
            db, period, company_id, staff_id, allowed_company_ids=allowed_company_ids, factual_at=factual_at
        )
        for period in (current_dr, prev_dr)
    ]
    metrics: dict[str, Any] = {}
    for kind in ('new', 'repeat'):
        metrics[f'{kind}_clients'] = cur[f'{kind}_clients']
        metrics[f'{kind}_clients_change_pct'] = _pct_change(
            float(cur[f'{kind}_clients']), float(prev[f'{kind}_clients'])
        )
        metrics[f'{kind}_clients_pct'] = cur[f'{kind}_clients_pct']
        metrics[f'{kind}_clients_pct_change_pct'] = _pct_change(cur[f'{kind}_clients_pct'], prev[f'{kind}_clients_pct'])
    return metrics


async def fetch_client_mix_metrics(
    db: AsyncSession,
    start: date,
    end: date,
    company_id: Optional[int] = None,
    staff_id: Optional[StaffSelection] = None,
    allowed_company_ids: Optional[list[int]] = None,
    *,
    factual_at: Optional[datetime] = None,
    period_preset: Optional[str] = None,
) -> dict[str, Any]:
    """The Overview's unique/new/repeat client metrics and the OPZ split, without the rest of `fetch_summary`.

    Same numbers and the same comparison baseline (`period_preset`) as the matching keys of
    `fetch_summary()['visit_metrics']`, for the report those cards link to.
    """
    factual_at = factual_at or factual_now()
    current_dr = DateRange(start=start, end=end)
    prev_dr = current_dr.previous_period(period_preset)
    company_ids = await _appointment_company_ids(db, company_id, staff_id, allowed_company_ids)
    cur_appointments, cur_unique = await _completed_visit_counts(
        db, current_dr, company_id, staff_id, company_ids, factual_at
    )
    prev_appointments, prev_unique = await _completed_visit_counts(
        db, prev_dr, company_id, staff_id, company_ids, factual_at
    )
    administrator_scope = await _administrator_service_scope(db, start, end, staff_id, company_ids, factual_at)
    opz_split, _, _ = await _opz_split_metrics(
        db,
        current_dr,
        prev_dr,
        company_id=company_id,
        staff_id=staff_id,
        company_ids=company_ids,
        factual_at=factual_at,
        visits=(cur_appointments, prev_appointments),
        administrator_company_id=administrator_scope.company_id if administrator_scope.is_administrator else None,
    )
    return {
        **_visit_count_metrics(cur_appointments, cur_unique, prev_appointments, prev_unique),
        **await _client_recency_metrics(db, current_dr, prev_dr, company_id, staff_id, company_ids, factual_at),
        **opz_split,
    }


def _summary_payload(
    *,
    start: date,
    end: date,
    prev_dr: DateRange,
    current_service_scope: AdministratorServiceScope,
    cur: dict[str, Any],
    prev: dict[str, Any],
    cur_average_check: dict[str, Any],
    prev_average_check: dict[str, Any],
    cur_appointments: float,
    prev_appointments: float,
    cur_extra: dict[str, Optional[float]],
    prev_extra: dict[str, Optional[float]],
    cur_opz_qty: float,
    prev_opz_qty: float,
    cur_opz_visits: float,
    prev_opz_visits: float,
    opz_split: dict[str, Any],
    client_frequency: dict[str, Any],
    client_recency_metrics: dict[str, Any],
    administrator_personal: Optional[dict[str, Any]],
    appointments_breakdown: dict[str, Any],
) -> dict[str, Any]:
    """The Overview's summary answer, assembled from the blocks `fetch_summary` has already read; no I/O.

    Money fields are spelled out key by key on purpose: a field added to a block is a decision made here, because
    redaction keeps only the listed count fields of `revenue` and `average_check` takes `AVERAGE_CHECK_SUMMARY_KEYS`.
    """
    cur_rev = cur['revenue']
    prev_rev = prev['revenue']
    cur_avg_total = float(cur_average_check['total'])
    prev_avg_total = float(prev_average_check['total'])
    cur_avg_services = _safe_div(cur['service_revenue'], cur_appointments)
    prev_avg_services = _safe_div(prev['service_revenue'], prev_appointments)
    cur_avg_goods = _safe_div(cur['goods_revenue'], float(cur['goods_count'] or 0))
    prev_avg_goods = _safe_div(prev['goods_revenue'], float(prev['goods_count'] or 0))
    cur_opz_pct = 100.0 * _safe_div(cur_opz_qty, float(cur_opz_visits))
    prev_opz_pct = 100.0 * _safe_div(prev_opz_qty, float(prev_opz_visits))

    return {
        'period': {'start': start.isoformat(), 'end': end.isoformat()},
        'previous_period': {'start': prev_dr.start.isoformat(), 'end': prev_dr.end.isoformat()},
        'source_status': current_service_scope.source_status,
        'missing_sources': list(current_service_scope.missing_sources),
        'service_attribution': {
            'mode': (
                'administrator_schedule'
                if current_service_scope.is_administrator
                else 'master'
            ),
            'source_status': current_service_scope.source_status,
            'appointment_count': (
                current_service_scope.appointment_count
                if current_service_scope.is_administrator
                and current_service_scope.source_status == 'ready'
                else None
            ),
            'unique_client_count': (
                current_service_scope.unique_client_count
                if current_service_scope.is_administrator
                and current_service_scope.source_status == 'ready'
                else None
            ),
        },
        'revenue': {
            'total': cur_rev,
            'service_revenue': cur['service_revenue'],
            'goods_revenue': cur['goods_revenue'],
            'topup_revenue': cur['topup_revenue'],
            'extra_service_revenue': cur_extra['revenue'],
            'change_pct': _pct_change(cur_rev, prev_rev),
            'service_revenue_change_pct': _pct_change(
                float(cur['service_revenue']), float(prev['service_revenue'])
            ),
            'goods_revenue_change_pct': _pct_change(
                float(cur['goods_revenue']), float(prev['goods_revenue'])
            ),
            'extra_service_revenue_change_pct': _optional_pct_change(
                cur_extra['revenue'],
                prev_extra['revenue'],
            ),
            'service_count': cur['service_count'],
            'service_count_change_pct': _pct_change(
                float(cur['service_count']), float(prev['service_count'])
            ),
            'goods_count': cur['goods_count'],
            'goods_count_change_pct': _pct_change(
                float(cur['goods_count']), float(prev['goods_count'])
            ),
            'extra_service_count': cur_extra['count'],
            'extra_service_count_change_pct': _optional_pct_change(
                cur_extra['count'],
                prev_extra['count'],
            ),
            'appointments': int(cur_appointments),
            'appointments_change_pct': _pct_change(
                cur_appointments, prev_appointments
            ),
            'unique_clients': cur['unique_clients'],
            'unique_clients_change_pct': _pct_change(
                float(cur['unique_clients']), float(prev['unique_clients'])
            ),
        },
        'visit_metrics': {
            'opz_qty': cur_opz_qty,
            'opz_qty_change_pct': _pct_change(cur_opz_qty, prev_opz_qty),
            'opz_pct': cur_opz_pct,
            'opz_pct_change_pct': _pct_change(cur_opz_pct, prev_opz_pct),
            **opz_split,
            'extra_services_per_appointment_pct': cur_extra['per_appointment_pct'],
            'extra_services_per_appointment_pct_change_pct': _optional_pct_change(
                cur_extra['per_appointment_pct'],
                prev_extra['per_appointment_pct'],
            ),
            **_visit_count_metrics(
                cur_average_check['completed_appointments'],
                cur_average_check['unique_clients'],
                prev_average_check['completed_appointments'],
                prev_average_check['unique_clients'],
            ),
            'extra_service_clients': cur_extra['clients'],
            'extra_service_clients_pct': cur_extra['clients_pct'],
            'client_visit_frequency': client_frequency,
            **client_recency_metrics,
        },
        # Listed key by key: the block is gated by `avg_check`, so a field added to `_average_check_block`
        # must be classified here (and in AVERAGE_CHECK_REVENUE_FIELDS if it is money) before it ships.
        'average_check': {
            **{key: cur_average_check[key] for key in AVERAGE_CHECK_SUMMARY_KEYS},
            'total': cur_avg_total,
            'services': cur_avg_services,
            'goods': cur_avg_goods,
            'extra_services': cur_extra['average'],
            'total_change_pct': _pct_change(cur_avg_total, prev_avg_total),
            'services_change_pct': _pct_change(cur_avg_services, prev_avg_services),
            'goods_change_pct': _pct_change(cur_avg_goods, prev_avg_goods),
            'extra_services_change_pct': _optional_pct_change(
                cur_extra['average'],
                prev_extra['average'],
            ),
            'appointments': int(cur_appointments),
        },
        'appointments_breakdown': appointments_breakdown,
        **({'administrator_personal': administrator_personal} if administrator_personal is not None else {}),
    }


async def fetch_summary(
    db: AsyncSession,
    start: date,
    end: date,
    company_id: Optional[int] = None,
    staff_id: Optional[StaffSelection] = None,
    allowed_company_ids: Optional[list[int]] = None,
    *,
    factual_at: Optional[datetime] = None,
    period_preset: Optional[str] = None,
) -> dict[str, Any]:
    factual_at = factual_at or factual_now()
    current_dr = DateRange(start=start, end=end)
    prev_dr = current_dr.previous_period(period_preset)
    appointment_company_ids = await _appointment_company_ids(
        db, company_id, staff_id, allowed_company_ids
    )
    current_service_scope = await _administrator_service_scope(
        db,
        start,
        end,
        staff_id,
        appointment_company_ids,
        factual_at,
    )
    previous_service_scope = await _administrator_service_scope(
        db,
        prev_dr.start,
        prev_dr.end,
        staff_id,
        appointment_company_ids,
        factual_at,
    )
    cur = await _revenue_block(
        db,
        current_dr,
        company_id,
        staff_id,
        allowed_company_ids=appointment_company_ids,
        factual_at=factual_at,
    )
    prev = await _revenue_block(
        db,
        prev_dr,
        company_id,
        staff_id,
        allowed_company_ids=appointment_company_ids,
        factual_at=factual_at,
    )
    for block, scope, period in ((cur, current_service_scope, current_dr), (prev, previous_service_scope, prev_dr)):
        if scope.is_administrator:
            attributed = await _revenue_block(
                db,
                period,
                scope.company_id,
                include_goods=False,
                allowed_company_ids=appointment_company_ids,
                factual_at=factual_at,
                extra_appointment_condition=scope.appointment_condition,
            )
            for field in EXTRA_SERVICE_FIELDS:
                block[field] = attributed[field]
    cur_manual_opz = await manual_opz_scope_total(
        db,
        start,
        end,
        appointment_company_ids,
        staff_id,
        factual_at,
    )
    prev_manual_opz = await manual_opz_scope_total(
        db,
        prev_dr.start,
        prev_dr.end,
        appointment_company_ids,
        staff_id,
        factual_at,
    )
    # Coverage does not depend on the period, so both blocks share one read of it.
    covered_ranges = await _personal_account_coverage(db, appointment_company_ids)
    cur_average_check = await _average_check_block(
        db,
        current_dr,
        company_id,
        staff_id,
        allowed_company_ids=appointment_company_ids,
        factual_at=factual_at,
        covered_ranges=covered_ranges,
    )
    prev_average_check = await _average_check_block(
        db,
        prev_dr,
        company_id,
        staff_id,
        allowed_company_ids=appointment_company_ids,
        factual_at=factual_at,
        covered_ranges=covered_ranges,
    )
    client_frequency = await _client_visit_frequency_block(
        db,
        current_dr,
        company_id,
        staff_id,
        allowed_company_ids=appointment_company_ids,
        factual_at=factual_at,
    )
    client_recency_metrics = await _client_recency_metrics(
        db, current_dr, prev_dr, company_id, staff_id, appointment_company_ids, factual_at
    )
    for block, average_check in ((cur, cur_average_check), (prev, prev_average_check)):
        block['service_revenue'] = average_check['service_revenue']
        block['goods_revenue'] = average_check['goods_revenue']
        block['topup_revenue'] = average_check['topup_revenue']
        block['revenue'] = average_check['numerator']
        block['unique_clients'] = average_check['unique_clients']
    # Awaited inline: one AsyncSession is one connection, a concurrent `create_task` on it raises
    # `InvalidRequestError` (reproduced on a copy of prod); aiosqlite tests cannot catch a regression.
    appointments_breakdown = await _fetch_appointments_breakdown(
        db,
        appointment_company_ids,
        start,
        end,
        staff_id,
        factual_at,
    )

    # Overview, plan/fact and reports must share one denominator. YClients
    # record_stats remains a reconciliation diagnostic, but it must not silently
    # replace the locally attributable completed visits used by all breakdowns.
    cur_appointments = float(cur_average_check['completed_appointments'])
    prev_appointments = float(prev_average_check['completed_appointments'])
    cur_extra = _extra_service_metrics(cur, current_service_scope, cur_appointments)
    prev_extra = _extra_service_metrics(prev, previous_service_scope, prev_appointments)
    opz_split, (cur_opz_calculated, prev_opz_calculated), (cur_opz_visits, prev_opz_visits) = (
        await _opz_split_metrics(
            db,
            current_dr,
            prev_dr,
            company_id=company_id,
            staff_id=staff_id,
            company_ids=appointment_company_ids,
            factual_at=factual_at,
            visits=(int(cur_appointments), int(prev_appointments)),
            administrator_company_id=(
                current_service_scope.company_id if current_service_scope.is_administrator else None
            ),
        )
    )
    administrator_personal = None
    if current_service_scope.is_administrator:
        # `is_administrator` implies `staff_id` is one person: a group is never an administrator.
        # The manual top-up is part of an administrator's Plan/fact row, so it is part of the cards too.
        administrator_personal, cur_manual_opz, prev_manual_opz = await _administrator_personal_block(
            db,
            current_dr,
            prev_dr,
            int(current_service_scope.company_id),
            int(staff_id),
            factual_at,
            (cur_opz_calculated, prev_opz_calculated),
        )
    return _summary_payload(
        start=start,
        end=end,
        prev_dr=prev_dr,
        current_service_scope=current_service_scope,
        cur=cur,
        prev=prev,
        cur_average_check=cur_average_check,
        prev_average_check=prev_average_check,
        cur_appointments=cur_appointments,
        prev_appointments=prev_appointments,
        cur_extra=cur_extra,
        prev_extra=prev_extra,
        cur_opz_qty=cur_opz_calculated + cur_manual_opz,
        prev_opz_qty=prev_opz_calculated + prev_manual_opz,
        cur_opz_visits=cur_opz_visits,
        prev_opz_visits=prev_opz_visits,
        opz_split=opz_split,
        client_frequency=client_frequency,
        client_recency_metrics=client_recency_metrics,
        administrator_personal=administrator_personal,
        appointments_breakdown=appointments_breakdown,
    )


async def fetch_revenue_daily(
    db: AsyncSession,
    start: date,
    end: date,
    company_id: Optional[int] = None,
    staff_id: Optional[StaffSelection] = None,
    allowed_company_ids: Optional[list[int]] = None,
    include_financials: bool = True,
    include_opz: bool = True,
    factual_at: Optional[datetime] = None,
    administrator_attribution: bool = False,
) -> list[dict[str, Any]]:
    """Per-day visits, OPZ and revenue of the scope.

    `administrator_attribution` is the Overview's: for a selected administrator the visits and OPZ columns are
    the ones credited to them as in their Plan/fact row (`fetch_administrator_opz_daily`) instead of the visits
    they performed as a master, which are almost none. Revenue stays the master/seller one.
    """
    factual_at = factual_at or factual_now()
    allowed_company_ids = await _appointment_company_ids(db, company_id, staff_id, allowed_company_ids)
    appt_stmt = (
        select(
            Appointment.date.label('d'),
            func.count(func.distinct(Appointment.id)).label('appointments'),
        )
        .select_from(Appointment)
        .where(
            appt_revenue_filters(
                start,
                end,
                company_id,
                staff_id,
                allowed_company_ids=allowed_company_ids,
                factual_at=factual_at,
            )
        )
        .group_by(Appointment.date)
    )

    if include_financials:
        payment_day = func.date(FinancialTransaction.date)
        svc_branches = service_revenue_union(
            DateRange(start, end),
            company_id,
            staff_id,
            allowed_company_ids,
            factual_at,
            extra_columns=(payment_day.label('d'),),
        )
        svc_stmt = (
            select(
                svc_branches.c.d.label('d'),
                func.coalesce(func.sum(svc_branches.c.amount), 0.0).label('revenue'),
            )
            .group_by(svc_branches.c.d)
        )
        direct_stmt = _direct_revenue_stmt(
            _direct_payment_filters(DateRange(start, end), company_id, allowed_company_ids, factual_at),
            staff_id,
            columns=(payment_day.label('d'),),
            group_by=(payment_day,),
            classified_only=True,
        )
        svc_rows = (await db.execute(svc_stmt)).all()
        direct_rows = (await db.execute(direct_stmt)).all()
    else:
        svc_rows = []
        direct_rows = []

    appt_rows = (await db.execute(appt_stmt)).all()
    opz_by_date: dict[date, int] = {}
    administrator_days: Optional[dict[date, tuple[int, int]]] = None
    if administrator_attribution and include_opz and staff_id is not None:
        scope = await _administrator_service_scope(db, start, end, staff_id, allowed_company_ids, factual_at)
        if scope.is_administrator:  # never for a group, so `staff_id` is an int here
            administrator_days = await fetch_administrator_opz_daily(
                db, start, end, int(scope.company_id), int(staff_id), factual_at
            )
    if administrator_days is not None:
        opz_by_date = {day: events for day, (events, _) in administrator_days.items() if events}
    elif include_opz:
        for _, event in await scope_opz_events(db, start, end, allowed_company_ids, staff_id, factual_at):
            opz_by_date[event.event_date] = opz_by_date.get(event.event_date, 0) + 1

    def _empty_day() -> dict[str, float | int]:
        return {'service_revenue': 0.0, 'goods_revenue': 0.0, 'topup_revenue': 0.0, 'appointments': 0, 'opz_qty': 0}

    by_date: dict[date, dict[str, float | int]] = defaultdict(_empty_day)
    for r in svc_rows:
        by_date[coerce_date(r.d)]['service_revenue'] = float(r.revenue or 0)
    for r in appt_rows:
        by_date[coerce_date(r.d)]['appointments'] = int(r.appointments or 0)
    if administrator_days is not None:
        for day in by_date:
            by_date[day]['appointments'] = 0
        for day, (_, visits) in administrator_days.items():
            by_date[day]['appointments'] = visits
    for r in direct_rows:
        by_date[coerce_date(r.d)]['goods_revenue'] = float(r.goods_revenue or 0)
        by_date[coerce_date(r.d)]['topup_revenue'] = float(r.topup_revenue or 0)
    for day, opz_qty in opz_by_date.items():
        by_date[day]['opz_qty'] = opz_qty

    rows = []
    for d, v in sorted(by_date.items(), key=lambda kv: kv[0]):
        row = {
            'date': d.isoformat(),
            'appointments': int(v['appointments']),
            'opz_qty': int(v['opz_qty']),
            'opz_pct': 100.0 * _safe_div(float(v['opz_qty']), float(v['appointments'])),
        }
        if include_financials:
            row.update({
                'revenue': (
                    float(v['service_revenue'])
                    + float(v['goods_revenue'])
                    + float(v['topup_revenue'])
                ),
                'service_revenue': float(v['service_revenue']),
                'goods_revenue': float(v['goods_revenue']),
                'topup_revenue': float(v['topup_revenue']),
            })
        rows.append(row)
    return rows


def _top_services_counted_stmt(
    filters: list, *, group_by_staff: bool, only_extra: bool, timeline: tuple[date, ...]
):
    """Units sold per service group over the lines of the completed visits `filters` keep."""
    title_expr = func.trim(func.coalesce(func.nullif(Transaction.service_title, ''), ServiceCatalog.title, ''))
    group_key = service_group_key(title_expr, Transaction.service_id)
    staff_group = (Appointment.staff_id,) if group_by_staff else ()
    count_stmt = (
        select(
            group_key.label('group_key'),
            func.min(Transaction.service_id).label('service_id'),
            func.min(title_expr).label('service_title'),
            func.sum(Transaction.amount).label('sold'),
            func.count(func.distinct(Transaction.service_id)).label('service_count'),
            func.count(func.distinct(Appointment.company_id)).label('branch_count'),
            *(
                (
                    Appointment.staff_id.label('staff_id'),
                    func.min(Staff.name).label('staff_name'),
                    func.min(Company.title).label('company_title'),
                )
                if group_by_staff
                else ()
            ),
        )
        .select_from(Transaction)
        .join(Appointment, Appointment.id == Transaction.appointment_id)
    )
    if only_extra:
        count_stmt = count_stmt.join(ACTIVE_GROUP_LINK, transaction_group_on(timeline))
    count_stmt = (
        count_stmt.outerjoin(ServiceCatalog, transaction_service_catalog_join())
        .where(*filters)
        .group_by(*staff_group, group_key)
    )
    if group_by_staff:
        count_stmt = count_stmt.outerjoin(Staff, Staff.id == Appointment.staff_id).outerjoin(
            Company, Company.id == Appointment.company_id
        )
    return count_stmt


def _top_services_paid_stmt(
    filters: Callable[[], list], *, group_by_staff: bool, only_extra: bool, timeline: tuple[date, ...]
):
    """Revenue paid per service group over the payments `filters()` keep, on cash accounts only.

    `filters` is called once per UNION branch: each branch keeps its own bind parameters and aliases.
    """
    tx_titles = _transaction_title_lookup()
    paid_title_expr = func.trim(
        func.coalesce(
            tx_titles.c.service_title,
            func.nullif(ServiceCatalog.title, ''),
            cast(FinancialTransaction.sold_item_id, String),
        )
    )
    paid_group_key = service_group_key(paid_title_expr, FinancialTransaction.sold_item_id)

    # Row-level UNION ALL, like every other call site of the helper — it requires an
    # unaggregated Select, so none of them pre-aggregate per branch. Spelled out here
    # because this is the site where doing so would actually be wrong rather than merely
    # unsupported: service_count/branch_count are COUNT(DISTINCT ...) over
    # columns that are NOT exclusive to one branch (the same sold_item_id or company_id can
    # legitimately appear via both branches), so pre-aggregating each branch and summing the
    # partial counts would double-count. Projecting raw rows and aggregating once, on top of
    # the union, is safe for every aggregate type because the union reproduces exactly the
    # same (FinancialTransaction, Appointment) row pairs the OR-based join would have.
    def paid_branch(join_condition):
        branch = (
            select(
                paid_group_key.label('group_key'),
                FinancialTransaction.sold_item_id.label('service_id'),
                paid_title_expr.label('service_title'),
                FinancialTransaction.amount.label('amount'),
                Appointment.company_id.label('company_id'),
                *(
                    (
                        Appointment.staff_id.label('staff_id'),
                        Staff.name.label('staff_name'),
                        Company.title.label('company_title'),
                    )
                    if group_by_staff
                    else ()
                ),
            )
            .select_from(FinancialTransaction)
            .join(Appointment, join_condition)
            .outerjoin(
                tx_titles,
                and_(
                    tx_titles.c.appointment_id == Appointment.id,
                    tx_titles.c.service_id == FinancialTransaction.sold_item_id,
                ),
            )
        )
        if only_extra:
            branch = branch.join(ACTIVE_GROUP_LINK, financial_group_on(timeline))
        branch = (
            branch.outerjoin(ServiceCatalog, _financial_service_catalog_join())
            .outerjoin(AccountCatalog, _financial_account_join())
            .where(*filters(), physical_account_condition())
        )
        if group_by_staff:
            branch = branch.outerjoin(Staff, Staff.id == Appointment.staff_id).outerjoin(
                Company, Company.id == Appointment.company_id
            )
        return branch

    paid_branches = financial_appointment_branches_union(paid_branch)
    paid_revenue = func.coalesce(func.sum(paid_branches.c.amount), 0.0)
    return (
        select(
            paid_branches.c.group_key.label('group_key'),
            func.min(paid_branches.c.service_id).label('service_id'),
            func.min(paid_branches.c.service_title).label('service_title'),
            paid_revenue.label('revenue'),
            func.count(func.distinct(paid_branches.c.service_id)).label('service_count'),
            func.count(func.distinct(paid_branches.c.company_id)).label('branch_count'),
            *(
                (
                    paid_branches.c.staff_id.label('staff_id'),
                    func.min(paid_branches.c.staff_name).label('staff_name'),
                    func.min(paid_branches.c.company_title).label('company_title'),
                )
                if group_by_staff
                else ()
            ),
        )
        .group_by(*((paid_branches.c.staff_id,) if group_by_staff else ()), paid_branches.c.group_key)
        .order_by(paid_revenue.desc())
    )


def _merge_top_services(
    count_rows: list[Any],
    paid_rows: list[Any],
    *,
    group_by_staff: bool,
    only_extra: bool,
    limit: Optional[int],
) -> list[dict[str, Any]]:
    """Join the units (counted rows) and the revenue (paid rows) of each service group, ranked and cut to `limit`.

    Ranked by revenue, then units; `only_extra` ranks units first and lists only the counted keys.
    """

    def row_key(row):
        return (row.staff_id, str(row.group_key)) if group_by_staff else str(row.group_key)

    counts_by_key = {row_key(r): r for r in count_rows}
    paid_by_key = {row_key(r): r for r in paid_rows}
    out = []
    for key in counts_by_key.keys() if only_extra else counts_by_key.keys() | paid_by_key.keys():
        counts = counts_by_key.get(key)
        paid = paid_by_key.get(key)
        source = counts if counts is not None else paid
        # Paid-side counts stay out of an extra-only row: its counts come from the counted rows alone.
        paid_counts = None if only_extra else paid
        out.append({
            **(
                {
                    'staff_id': source.staff_id,
                    'staff_name': source.staff_name,
                    'company_title': source.company_title,
                }
                if group_by_staff
                else {}
            ),
            'service_id': counts.service_id if counts is not None else paid.service_id,
            'title': (
                counts.service_title if counts is not None else paid.service_title
            ) or '',
            'sold': int((counts.sold if counts is not None else 0) or 0),
            'revenue': float((paid.revenue if paid is not None else 0) or 0),
            'service_count': max(
                int((counts.service_count if counts is not None else 0) or 0),
                int((paid_counts.service_count if paid_counts is not None else 0) or 0),
            ),
            'branch_count': max(
                int((counts.branch_count if counts is not None else 0) or 0),
                int((paid_counts.branch_count if paid_counts is not None else 0) or 0),
            ),
        })
    # Numbers are negated, not sorted with reverse=True, so that ties list the title ascending (А before Я).
    # service_id ends the key: two groups can share a blank title. The tie-break decides who takes the last slot
    # of `out[:limit]`; how the order came to be is in `git log -S`.
    primary, secondary = ('sold', 'revenue') if only_extra else ('revenue', 'sold')
    out.sort(
        key=lambda item: (
            -float(item[primary]),
            -float(item[secondary]),
            str(item['title']),
            item['service_id'] if item['service_id'] is not None else -1,
        ),
    )
    return out[:limit] if limit is not None else out


async def fetch_top_services(
    db: AsyncSession,
    start: date,
    end: date,
    company_id: Optional[int] = None,
    limit: Optional[int] = 10,
    staff_id: Optional[StaffSelection] = None,
    allowed_company_ids: Optional[list[int]] = None,
    factual_at: Optional[datetime] = None,
    *,
    use_administrator_schedule: bool = False,
    group_by_staff: bool = False,
    only_extra: bool = False,
) -> list[dict[str, Any]]:
    """Services of completed visits: units sold and revenue paid for them.

    `group_by_staff` splits every service by the visit's master (`Appointment.staff_id`, the
    attribution `_staff_rows` uses); rows then carry `staff_id`, `staff_name` and `company_title`.
    The counted rows are the same either way, so totals do not move.

    `only_extra` keeps the services of the active groups that count as extra. Such a list is
    keyed by the counted rows alone — a paid-only service is not listed — and ordered by units
    sold before revenue, the reverse of the plain list.
    """
    factual_at = factual_at or factual_now()
    allowed_company_ids = await _appointment_company_ids(
        db, company_id, staff_id, allowed_company_ids
    )
    administrator_scope = (
        await _administrator_service_scope(
            db,
            start,
            end,
            staff_id,
            allowed_company_ids,
            factual_at,
        )
        if use_administrator_schedule
        else AdministratorServiceScope(is_administrator=False)
    )
    effective_staff_id = None if administrator_scope.is_administrator else staff_id
    administrator_filter = (
        administrator_scope.appointment_condition
        if administrator_scope.is_administrator
        else None
    )
    narrowing = [
        *([administrator_filter] if administrator_filter is not None else []),
        *([IS_EXTRA_GROUP] if only_extra else []),
    ]
    timeline = await group_timeline(db) if only_extra else ()  # the link is joined only for extras
    count_stmt = _top_services_counted_stmt(
        [
            appt_revenue_filters(
                start,
                end,
                company_id,
                effective_staff_id,
                allowed_company_ids=allowed_company_ids,
                factual_at=factual_at,
            ),
            *narrowing,
        ],
        group_by_staff=group_by_staff,
        only_extra=only_extra,
        timeline=timeline,
    )
    paid_stmt = _top_services_paid_stmt(
        lambda: [
            service_paid_filters(
                start,
                end,
                company_id,
                effective_staff_id,
                allowed_company_ids=allowed_company_ids,
                factual_at=factual_at,
            ),
            *narrowing,
        ],
        group_by_staff=group_by_staff,
        only_extra=only_extra,
        timeline=timeline,
    )
    count_rows = (await db.execute(count_stmt)).all()
    paid_rows = (await db.execute(paid_stmt)).all()
    return _merge_top_services(
        count_rows, paid_rows, group_by_staff=group_by_staff, only_extra=only_extra, limit=limit
    )


def _service_group_stmt(
    start: date,
    end: date,
    company_id: int,
    factual_at: Optional[datetime],
    *,
    by_staff: bool,
    timeline: tuple[date, ...],
):
    """Units sold per KPI group of the branch (the group of each visit's own date); with `by_staff`, per master.

    The branch row and the staff rows read the same lines through this one statement, so a condition added here
    reaches both and the Goods KPI tile stays equal to the branch row. The extra flag is the one of the group period the
    membership stretch of the visit's date points at, so a range over a flag change yields two rows for the group.
    """
    staff_column = (Appointment.staff_id,) if by_staff else ()
    return (
        select(
            *staff_column,
            KpiGroup.code,
            KpiGroupPeriod.counts_as_extra,
            func.coalesce(func.sum(func.coalesce(Transaction.amount, 0)), 0).label('qty'),
        )
        .select_from(Transaction)
        .join(Appointment, Appointment.id == Transaction.appointment_id)
        .join(ACTIVE_GROUP_LINK, transaction_group_on(timeline))
        .where(appt_revenue_filters(start, end, company_id, factual_at=factual_at))
        .group_by(*staff_column, KpiGroup.code, KpiGroupPeriod.counts_as_extra)
    )


async def _service_group_counts(
    db: AsyncSession,
    start: date,
    end: date,
    company_id: int,
    factual_at: Optional[datetime] = None,
) -> dict[str, float]:
    """Units sold per KPI group of the branch (zero without sales) and the extra-services sum."""
    groups = await active_groups(db, [company_id], start, end)
    stmt = _service_group_stmt(start, end, company_id, factual_at, by_staff=False, timeline=await group_timeline(db))
    return _group_facts(groups, (await db.execute(stmt)).all())


def _group_facts(groups: list[GroupInfo], rows) -> dict[str, float]:
    """Facts of one scope from `(code, counts_as_extra, qty)` rows: every catalog code plus `extra_services_qty`."""
    facts = {group.code: 0.0 for group in groups}
    facts['extra_services_qty'] = 0.0
    for row in rows:
        facts[row.code] = facts.get(row.code, 0.0) + float(row.qty or 0)
        if row.counts_as_extra:
            facts['extra_services_qty'] += float(row.qty or 0)
    return facts


def _extra_service_revenue_stmt(
    start: date,
    end: date,
    allowed_company_ids: list[int] | None,
    factual_at: Optional[datetime],
    timeline: tuple[date, ...],
):
    """Paid revenue of the services of extra-service groups per visit master (`staff_id`, `revenue`)."""
    branches = financial_appointment_branches_union(
        lambda join_condition: (
            select(
                Appointment.staff_id.label('staff_id'),
                FinancialTransaction.amount.label('amount'),
            )
            .select_from(FinancialTransaction)
            .join(Appointment, join_condition)
            .join(ACTIVE_GROUP_LINK, financial_group_on(timeline))
            .outerjoin(AccountCatalog, _financial_account_join())
            .where(
                service_paid_filters(
                    start,
                    end,
                    None,
                    None,
                    allowed_company_ids=allowed_company_ids,
                    factual_at=factual_at,
                ),
                physical_account_condition(),
                IS_EXTRA_GROUP,
                Appointment.staff_id.is_not(None),
            )
        )
    )
    return (
        select(
            branches.c.staff_id.label('staff_id'),
            func.coalesce(func.sum(branches.c.amount), 0.0).label('revenue'),
        )
        .group_by(branches.c.staff_id)
    )


async def _extra_service_revenue_by_staff(
    db: AsyncSession,
    start: date,
    end: date,
    allowed_company_ids: list[int] | None,
    factual_at: Optional[datetime] = None,
) -> dict[int, float] | None:
    """Paid revenue of the services of extra-service groups, per visit master.

    Grouped by ``Appointment.staff_id`` to match how the plan/fact quantities are attributed.
    """
    if allowed_company_ids is not None and not allowed_company_ids:
        return {}
    try:
        # A savepoint keeps the rollback local: the session is the request's, and a plain
        # rollback would expire its ORM objects and drop whatever the caller had pending.
        async with db.begin_nested():
            timeline = await group_timeline(db)
            stmt = _extra_service_revenue_stmt(start, end, allowed_company_ids, factual_at, timeline)
            rows = (await db.execute(stmt)).all()
    except SQLAlchemyError as error:
        # The other ranking variants are still usable, but a missing aggregate must
        # not be represented as a real zero.
        logger.warning('extra-service revenue aggregation failed: %s', error)
        return None
    return {int(row.staff_id): float(row.revenue or 0.0) for row in rows}


def _goods_sales_stmt(start: date, end: date, company_id: int, factual_at: Optional[datetime], *, by_master: bool):
    """Cosmetics sold in the branch (units, rubles); with `by_master`, per seller.

    The branch total also counts sales that name no master, which the per-master rows cannot credit to anyone.
    One statement serves both, so a new condition cannot reach only one of them.
    """
    # YClients stores goods sales as negative stock movements.
    sold_qty = func.sum(-func.coalesce(GoodTransaction.amount, 0.0))
    sold_sum = func.sum(func.coalesce(GoodTransaction.cost, 0.0))
    master_column = (GoodTransaction.master_id,) if by_master else ()
    return (
        select(
            *master_column,
            func.coalesce(sold_qty, 0.0).label('qty'),
            func.coalesce(sold_sum, 0.0).label('revenue'),
        )
        .where(
            goods_revenue_filters(start, end, company_id, factual_at=factual_at),
            cosmetics_goods_clause(),
        )
        .group_by(*master_column)
    )


async def _goods_sales_metrics(
    db: AsyncSession,
    start: date,
    end: date,
    company_id: int,
    factual_at: Optional[datetime] = None,
) -> dict[str, float]:
    stmt = _goods_sales_stmt(start, end, company_id, factual_at, by_master=False)
    # An aggregate without GROUP BY answers one row even when nothing was sold.
    row = (await db.execute(stmt)).one()
    return {
        'cosmo_qty': float(row.qty or 0),
        'cosmo_sum': float(row.revenue or 0),
    }


async def _opz_split_scope(
    db: AsyncSession,
    start: date,
    end: date,
    staff_id: Optional[StaffSelection],
    company_ids: list[int],
    factual_at: Optional[datetime] = None,
) -> tuple[float, float]:
    """Calculated OPZ of the scope as (after a first visit, after a repeat visit)."""
    first = repeat = 0.0
    for _, event in await scope_opz_events(db, start, end, company_ids, staff_id, factual_at):
        if event.first_visit:
            first += 1.0
        else:
            repeat += 1.0
    return first, repeat


def _opz_rate(qty: float, visits: float) -> Optional[float]:
    """OPZ % of a split part; a part without visits has no rate rather than a zero one."""
    return 100.0 * qty / visits if visits else None


def _opz_split_fields(first_qty: float, repeat_qty: float, visits: float, first_visits: float) -> dict[str, Any]:
    """Counts and rates of both split parts for one window, the Overview's and the year-over-year rows' alike.

    `visits` are the window's completed visits and `first_visits` the subset that were first: the
    repeat part divides by the rest of them.
    """
    return {
        'opz_first_visit_qty': first_qty,
        'opz_first_visit_pct': _opz_rate(first_qty, first_visits),
        'opz_repeat_visit_qty': repeat_qty,
        'opz_repeat_visit_pct': _opz_rate(repeat_qty, visits - first_visits),
    }


def _opz_split_block(
    current: tuple[float, float, float, float],
    previous: tuple[float, float, float, float],
) -> dict[str, Any]:
    """The split block of the Overview from each window's `(first qty, repeat qty, visits, first visits)`.

    `visits` are the completed visits the OPZ % divides by and `first_visits` the subset that were first.
    """
    cur = _opz_split_fields(*current)
    prev = _opz_split_fields(*previous)
    out: dict[str, Any] = {**cur, 'first_visits': current[3], 'repeat_visits': current[2] - current[3]}
    for key in ('first', 'repeat'):
        out[f'opz_{key}_visit_qty_change_pct'] = _pct_change(cur[f'opz_{key}_visit_qty'], prev[f'opz_{key}_visit_qty'])
        out[f'opz_{key}_visit_pct_change_pct'] = _optional_pct_change(
            cur[f'opz_{key}_visit_pct'], prev[f'opz_{key}_visit_pct']
        )
        # `None` is a previous window without such visits (no base), not a 0 % — the card must not say "was 0".
        out[f'opz_{key}_visit_pct_previous'] = prev[f'opz_{key}_visit_pct']
    return out


async def _opz_split_metrics(
    db: AsyncSession,
    current_dr: DateRange,
    prev_dr: DateRange,
    *,
    company_id: Optional[int],
    staff_id: Optional[StaffSelection],
    company_ids: list[int],
    factual_at: Optional[datetime],
    visits: tuple[int, int],
    administrator_company_id: Optional[int] = None,
) -> tuple[dict[str, Any], tuple[float, float], tuple[float, float]]:
    """OPZ after a first visit and after a repeat one, each over its own completed visits.

    `visits` is the (current, previous) completed-visit count the total OPZ % divides by — from
    `_completed_visit_counts` over the same scope, staff and `factual_at`, since the repeat base is
    what is left of it after the first visits. For an administrator (`administrator_company_id` is
    the branch the selected employee administers) OPZ is attributed the way Plan/fact attributes it
    and divided by the records credited to them, so `visits` is not used. Returns the block, the
    calculated OPZ of both windows, which the total is made of, so the two cannot be counted apart,
    and the visits the total % divides by. The manual top-up belongs to neither part: it is one
    number per administrator and month. The Overview and the new/repeat clients report show the same block.
    """
    windows = []
    for dr, period_visits in zip((current_dr, prev_dr), visits):
        if administrator_company_id is None:
            first, repeat = await _opz_split_scope(db, dr.start, dr.end, staff_id, company_ids, factual_at=factual_at)
            first_visits = await first_visit_count(db, dr, company_id, staff_id, company_ids, factual_at)
        else:
            # `administrator_company_id` is set only for an administrator, i.e. `staff_id` is an int.
            plan_start, plan_end = await resolve_plan_period(db, dr.start, dr.end, [administrator_company_id])
            first, repeat, period_visits, first_visits = await _staff_opz_window_facts(
                db, dr.start, dr.end, plan_start, plan_end, administrator_company_id, int(staff_id), factual_at
            )
        windows.append((first, repeat, period_visits, first_visits))
    current, previous = windows
    return (
        _opz_split_block(current, previous),
        (current[0] + current[1], previous[0] + previous[1]),
        (current[2], previous[2]),
    )


async def _admin_event_context(
    db: AsyncSession,
    start: date,
    end: date,
    company_id: int,
    ordered_staff_ids: list[int],
) -> tuple[ZoneInfo, dict[date, list[Any]]]:
    """Branch timezone and StaffSchedule rows (bucketed by local date) for a staff segment.

    Returns the CACHED structure itself, not a copy — read the buckets, or copy before
    changing them (_admin_event_assignments does `list(...)` for exactly this reason). Appending
    to a bucket in place would corrupt every later caller in the same request. Same
    read-only contract as fetch_opz_events, stated because a dict of lists cannot enforce it.

    _admin_assigned_records and _admin_opz_events_by_created_appointments both
    call _admin_event_assignments for the same (company, staff segment, period) but with
    different event lists — this is the part of that call that does not depend on which
    events are being assigned, so it is fetched once per request instead of twice.
    Cached on the staff-id SET, not just company_id: a different admin roster (a
    different role segment in the same company/period) needs its own schedule rows.
    """
    cache: dict[tuple[Any, ...], tuple[ZoneInfo, dict[date, list[Any]]]] = request_cache(db, 'admin_event_context')
    cache_key = (company_id, tuple(ordered_staff_ids), start, end)
    cached = cache.get(cache_key)
    if cached is not None:
        return cached
    timezone_name = (await company_timezone_names(db, [company_id])).get(company_id)
    timezone = branch_timezone(timezone_name)
    schedule_rows = (
        await db.execute(
            select(
                StaffSchedule.staff_id,
                StaffSchedule.date,
                StaffSchedule.slot_from,
                StaffSchedule.slot_to,
            )
            .where(
                StaffSchedule.staff_id.in_(ordered_staff_ids),
                StaffSchedule.company_id == company_id,
                StaffSchedule.date >= start - timedelta(days=1),
                StaffSchedule.date <= end + timedelta(days=1),
            )
            .order_by(StaffSchedule.date.asc(), StaffSchedule.slot_from.asc(), StaffSchedule.staff_id.asc())
        )
    ).all()
    schedules_by_date: dict[date, list[Any]] = {}
    for row in schedule_rows:
        schedules_by_date.setdefault(coerce_date(row.date), []).append(row)
    result = (timezone, schedules_by_date)
    cache[cache_key] = result
    return result


async def _admin_event_assignments(
    db: AsyncSession,
    start: date,
    end: date,
    company_id: int,
    staff_ids: list[int],
    user_id_by_staff: dict[int, Optional[int]],
    events: list[AdminAssignmentEvent],
) -> dict[int, int]:
    """Which administrator each event belongs to: `event_id` → staff id.

    The creator if they were on shift, else the on-shift administrator with the fewest events that
    local day (so a double-shift day is split evenly), then the fewest over the window, else the creator
    or the least loaded of all over the window. Every event goes to exactly one administrator, so the
    shares sum to the events.
    """
    if not staff_ids or not events:
        return {}
    ordered_staff_ids = sorted({int(staff_id) for staff_id in staff_ids})
    counts = {staff_id: 0 for staff_id in ordered_staff_ids}
    day_counts: dict[date, dict[int, int]] = {}
    assignments: dict[int, int] = {}

    user_to_staff = {
        int(user_id): staff_id
        for staff_id, user_id in user_id_by_staff.items()
        if staff_id in counts and user_id is not None
    }
    timezone, schedules_by_date = await _admin_event_context(
        db, start, end, company_id, ordered_staff_ids
    )

    for event in sorted(events, key=lambda item: (item.event_date, item.event_moment or datetime.min, item.event_id)):
        local_moment = local_event_moment(event.event_moment, timezone)
        local_date = local_moment.date() if local_moment is not None else event.event_date
        creator_staff_id = (
            user_to_staff.get(int(event.created_user_id))
            if event.created_user_id is not None
            else None
        )
        candidate_schedules = list(schedules_by_date.get(local_date, []))
        if local_moment is not None:
            candidate_schedules = [
                *schedules_by_date.get(local_date - timedelta(days=1), []),
                *candidate_schedules,
            ]
        scheduled_staff_ids = {
            int(schedule.staff_id)
            for schedule in candidate_schedules
            # Without a timestamp there is no slot to test: anyone scheduled that day qualifies.
            if local_moment is None
            or schedule_slot_covers_local_moment(
                coerce_date(schedule.date),
                schedule.slot_from,
                schedule.slot_to,
                local_moment,
            )
        }
        if creator_staff_id in scheduled_staff_ids:
            assigned_staff_id = creator_staff_id
        elif scheduled_staff_ids:
            today_counts = day_counts.get(local_date, {})
            assigned_staff_id = min(scheduled_staff_ids, key=lambda sid: (today_counts.get(sid, 0), counts[sid], sid))
        elif creator_staff_id in counts:
            assigned_staff_id = creator_staff_id
        else:
            assigned_staff_id = min(ordered_staff_ids, key=lambda sid: (counts[sid], sid))
        counts[assigned_staff_id] += 1
        today_counts = day_counts.setdefault(local_date, {})
        today_counts[assigned_staff_id] = today_counts.get(assigned_staff_id, 0) + 1
        assignments[event.event_id] = assigned_staff_id

    return assignments


def _scheduled_staff_ids_by_appointment(
    appointment_rows: list[Any],
    schedule_rows: list[Any],
    timezone: ZoneInfo,
    start: date,
    end: date,
) -> dict[int, set[int]]:
    unique_slots = {
        (
            int(row.staff_id),
            coerce_date(row.date),
            coerce_time(row.slot_from),
            coerce_time(row.slot_to),
        )
        for row in schedule_rows
    }
    slots_by_date: dict[date, list[tuple[int, date, time | None, time | None]]] = {}
    for staff_id, schedule_date, slot_from, slot_to in unique_slots:
        slots_by_date.setdefault(schedule_date, []).append(
            (staff_id, schedule_date, slot_from, slot_to)
        )

    result: dict[int, set[int]] = {}
    for appointment in appointment_rows:
        local_moment = local_event_moment(appointment.datetime, timezone)
        if local_moment is None or not start <= local_moment.date() <= end:
            continue
        local_date = local_moment.date()
        candidate_slots = [
            *slots_by_date.get(local_date - timedelta(days=1), []),
            *slots_by_date.get(local_date, []),
        ]
        covered_staff_ids = {
            staff_id
            for staff_id, schedule_date, slot_from, slot_to in candidate_slots
            if schedule_slot_covers_local_moment(
                schedule_date,
                slot_from,
                slot_to,
                local_moment,
            )
        }
        if covered_staff_ids:
            result[int(appointment.id)] = covered_staff_ids
    return result


def _date_period_condition(column: Any, periods: list[tuple[date, date]]) -> Any:
    return or_(*[
        and_(column >= period_start, column <= period_end)
        for period_start, period_end in periods
    ])


def _merge_date_periods(periods: list[tuple[date, date]]) -> list[tuple[date, date]]:
    merged: list[tuple[date, date]] = []
    for period_start, period_end in sorted(periods):
        if merged and period_start <= merged[-1][1] + timedelta(days=1):
            merged[-1] = (merged[-1][0], max(merged[-1][1], period_end))
        else:
            merged.append((period_start, period_end))
    return merged


def _postgres_administrator_schedule_condition(staff_id: int, timezone_name: str) -> Any:
    """Whether the administrator's shift covers the visit (an EXISTS over `StaffSchedule`). PostgreSQL only.

    SQL mirror of `schedule_slot_covers_local_moment`; change both together. An overnight shift is matched by the
    morning it runs into, so the shift's day is pinned up front with `IN (day, day - 1)`: leaving the date inside
    the `OR` of the match made the predicate unusable for the planner.
    """
    schedule = StaffSchedule
    local_moment = branch_local_moment(Appointment.datetime, timezone_name)
    local_date = cast(local_moment, SQLDate)
    local_time = cast(local_moment, SQLTime)
    same_day = schedule.date == local_date
    regular_shift = and_(
        schedule.slot_to > schedule.slot_from,
        same_day,
        local_time >= schedule.slot_from,
        local_time < schedule.slot_to,
    )
    overnight_shift = and_(
        schedule.slot_to <= schedule.slot_from,
        or_(
            and_(same_day, local_time >= schedule.slot_from),
            and_(not_(same_day), local_time < schedule.slot_to),
        ),
    )
    return exists(
        select(1).where(
            and_(
                schedule.company_id == Appointment.company_id,
                # Redundant with the match below — every shift it accepts falls on one of these two days — but
                # stated up front it gives the planner a sargable date.
                schedule.date.in_([local_date, local_date - 1]),
                and_(
                    schedule.slot_from.is_not(None),
                    schedule.slot_to.is_not(None),
                    or_(regular_shift, overnight_shift),
                ),
            ),
            schedule.staff_id == staff_id,
        )
    )


async def _administrator_service_scope(
    db: AsyncSession,
    start: date,
    end: date,
    staff_id: Optional[StaffSelection],
    allowed_company_ids: Optional[list[int]] = None,
    factual_at: Optional[datetime] = None,
) -> AdministratorServiceScope:
    """Resolve each selected-staff month using its historical role. A group of people is never an administrator."""
    if staff_id is None or isinstance(staff_id, frozenset):
        return AdministratorServiceScope(is_administrator=False)

    factual_at = factual_at or factual_now()
    cache: dict[tuple[Any, ...], AdministratorServiceScope] = request_cache(db, 'administrator_service_scopes')
    key = (
        start,
        end,
        int(staff_id),
        tuple(sorted(allowed_company_ids)) if allowed_company_ids is not None else None,
        factual_at,
    )
    if key in cache:
        return cache[key]

    staff = (
        await db.execute(
            select(Staff.company_id, Staff.position).where(Staff.id == staff_id)
        )
    ).one_or_none()
    if staff is None or staff.position in PORTAL_MIRROR_POSITIONS or (
        allowed_company_ids is not None
        and int(staff.company_id) not in {int(value) for value in allowed_company_ids}
    ):
        result = AdministratorServiceScope(is_administrator=False)
        cache[key] = result
        return result

    company_id = int(staff.company_id)
    admin_periods, master_periods = (
        await staff_role_periods_by_staff(
            db,
            start,
            end,
            company_id,
            {int(staff_id): staff.position},
        )
    )[int(staff_id)]
    if not admin_periods:
        result = AdministratorServiceScope(is_administrator=False)
        cache[key] = result
        return result

    coverage_rows = [
        await _staff_schedule_coverage_info(
            db,
            period_start,
            period_end,
            company_id,
            factual_at=factual_at,
        )
        for period_start, period_end in admin_periods
    ]
    missing_sources = tuple(sorted({
        source
        for coverage in coverage_rows
        for source in coverage.get('missing_sources', [])
    }))
    if any(not coverage['ready'] for coverage in coverage_rows):
        result = AdministratorServiceScope(
            is_administrator=True,
            company_id=company_id,
            source_status='partial',
            missing_sources=missing_sources,
            appointment_condition=Appointment.id.in_([]),
        )
        cache[key] = result
        return result

    timezone_name = (
        await company_timezone_names(db, [company_id])
    ).get(company_id) or DEFAULT_BRANCH_TIMEZONE
    base_filters = appt_revenue_filters(
        start,
        end,
        company_id,
        allowed_company_ids=[company_id],
        factual_at=factual_at,
    )
    admin_date_filter = _date_period_condition(Appointment.date, admin_periods)
    master_filter = (
        and_(
            _date_period_condition(Appointment.date, master_periods),
            Appointment.staff_id == staff_id,
        )
        if master_periods
        else None
    )

    dialect_name = db.get_bind().dialect.name
    if dialect_name == 'postgresql':
        schedule_filter = _postgres_administrator_schedule_condition(
            int(staff_id),
            branch_timezone(timezone_name).key,
        )
        appointment_condition = or_(
            and_(admin_date_filter, schedule_filter),
            *([master_filter] if master_filter is not None else []),
        )
        counts = (
            await db.execute(
                select(
                    func.count(func.distinct(Appointment.id)).label('appointments'),
                    func.count(func.distinct(Appointment.client_id)).label('clients'),
                ).where(base_filters, appointment_condition)
            )
        ).one()
        result = AdministratorServiceScope(
            is_administrator=True,
            company_id=company_id,
            appointment_condition=appointment_condition,
            appointment_count=int(counts.appointments or 0),
            unique_client_count=int(counts.clients or 0),
        )
        cache[key] = result
        return result

    appointment_rows = (
        await db.execute(
            select(
                Appointment.id,
                Appointment.date,
                Appointment.datetime,
                Appointment.staff_id,
                Appointment.client_id,
            ).where(base_filters)
        )
    ).all()
    schedule_rows = (
        await db.execute(
            select(
                StaffSchedule.staff_id,
                StaffSchedule.date,
                StaffSchedule.slot_from,
                StaffSchedule.slot_to,
            ).where(
                StaffSchedule.company_id == company_id,
                StaffSchedule.staff_id == staff_id,
                StaffSchedule.date >= min(period[0] for period in admin_periods) - timedelta(days=1),
                StaffSchedule.date <= max(period[1] for period in admin_periods),
            )
        )
    ).all()
    scheduled = _scheduled_staff_ids_by_appointment(
        appointment_rows,
        schedule_rows,
        branch_timezone(timezone_name),
        start,
        end,
    )

    def _inside(value: date, periods: list[tuple[date, date]]) -> bool:
        return any(period_start <= value <= period_end for period_start, period_end in periods)

    appointment_ids = frozenset(
        int(row.id)
        for row in appointment_rows
        if (
            _inside(coerce_date(row.date), admin_periods)
            and int(staff_id) in scheduled.get(int(row.id), set())
        ) or (
            _inside(coerce_date(row.date), master_periods)
            and row.staff_id == staff_id
        )
    )
    result = AdministratorServiceScope(
        is_administrator=True,
        company_id=company_id,
        appointment_condition=Appointment.id.in_(appointment_ids),
        appointment_count=len(appointment_ids),
        unique_client_count=len({
            int(row.client_id)
            for row in appointment_rows
            if int(row.id) in appointment_ids and row.client_id is not None
        }),
    )
    cache[key] = result
    return result


async def _staff_schedule_coverage_info(
    db: AsyncSession,
    start: date,
    end: date,
    company_id: int,
    factual_at: Optional[datetime] = None,
) -> dict[str, Any]:
    """Schedule/timestamp coverage of one branch and period, memoised for the request.

    Plan/fact asks the same (period, branch) from the role segment and again from the
    diagnostic; callers only read the dict, and nothing in a request writes the sync state.
    """
    factual_at = factual_at or factual_now()
    cache: dict[tuple, dict[str, Any]] = request_cache(db, 'staff_schedule_coverage')
    key = (start, end, company_id, factual_at)
    if key not in cache:
        cache[key] = await _load_staff_schedule_coverage(db, start, end, company_id, factual_at)
    return cache[key]


async def _load_staff_schedule_coverage(
    db: AsyncSession,
    start: date,
    end: date,
    company_id: int,
    factual_at: datetime,
) -> dict[str, Any]:
    reporting_start, reporting_end, state = (
        await db.execute(
            select(Company.reporting_start_date, Company.reporting_end_date, SyncSourceState)
            .outerjoin(
                SyncSourceState,
                and_(
                    SyncSourceState.company_id == Company.id,
                    SyncSourceState.source == STAFF_SCHEDULE_SOURCE,
                ),
            )
            .where(Company.id == company_id)
        )
    ).one()
    if reporting_start is None:
        reporting_start = await db.scalar(
            select(func.min(Appointment.date)).where(Appointment.company_id == company_id)
        ) or factual_branch_date()
    first_reportable_date = max(start, coerce_date(reporting_start))
    # A branch that left the tenant stops being synced, so schedule coverage must not be
    # demanded past its last day — it would never arrive and the period would read partial.
    last_reportable_date = (
        min(end, coerce_date(reporting_end)) if reporting_end is not None else end
    )
    required_start = first_reportable_date - timedelta(days=1)
    no_reportable_period = first_reportable_date > last_reportable_date
    invalid_event_timestamps = False
    if not no_reportable_period:
        invalid_event_timestamps = bool(
            await db.scalar(
                select(
                    exists(
                        select(1).where(
                            appt_revenue_filters(
                                first_reportable_date,
                                last_reportable_date,
                                company_id,
                                factual_at=factual_at,
                            ),
                            Appointment.datetime.is_(None),
                        )
                    )
                )
            )
        )
    covered = (no_reportable_period or (
        state is not None
        and coerce_date(state.period_start) <= required_start
        and coerce_date(state.period_end) >= last_reportable_date
    )) and not invalid_event_timestamps
    missing_sources = []
    if invalid_event_timestamps:
        missing_sources.append('appointments_detail')
    if not no_reportable_period and (
        state is None
        or coerce_date(state.period_start) > required_start
        or coerce_date(state.period_end) < last_reportable_date
    ):
        missing_sources.append(STAFF_SCHEDULE_SOURCE)
    return {
        'ready': covered,
        'required_start': required_start,
        'required_end': last_reportable_date,
        'covered_start': coerce_date(state.period_start) if state is not None else None,
        'covered_end': coerce_date(state.period_end) if state is not None else None,
        'missing_sources': missing_sources,
        'invalid_event_timestamps': invalid_event_timestamps,
    }


async def _staff_schedule_coverage_diagnostic(
    db: AsyncSession,
    start: date,
    end: date,
    company_id: int,
    company_title: str | None = None,
    factual_at: Optional[datetime] = None,
    periods: Optional[list[tuple[date, date]]] = None,
) -> dict[str, Any] | None:
    coverage_periods = periods or [(start, end)]
    infos = [
        await _staff_schedule_coverage_info(
            db,
            period_start,
            period_end,
            company_id,
            factual_at=factual_at,
        )
        for period_start, period_end in coverage_periods
    ]
    unavailable = [info for info in infos if not info['ready']]
    if not unavailable:
        return None
    invalid_timestamps = any(
        bool(info.get('invalid_event_timestamps'))
        for info in unavailable
    )
    required_start = min(info['required_start'] for info in unavailable)
    required_end = max(info['required_end'] for info in unavailable)
    covered_starts = [
        info['covered_start'] for info in unavailable
        if info['covered_start'] is not None
    ]
    covered_ends = [
        info['covered_end'] for info in unavailable
        if info['covered_end'] is not None
    ]
    return {
        'code': (
            'appointment_timestamp_coverage'
            if invalid_timestamps
            else 'staff_schedule_coverage'
        ),
        'severity': 'warning',
        'message': (
            'Не у всех завершенных записей есть время для сопоставления со сменой'
            if invalid_timestamps
            else 'Графики администраторов покрывают не весь выбранный период'
        ),
        'company_id': company_id,
        'company_title': company_title,
        'required_start': required_start.isoformat(),
        'required_end': required_end.isoformat(),
        'covered_start': min(covered_starts).isoformat() if covered_starts else None,
        'covered_end': max(covered_ends).isoformat() if covered_ends else None,
    }


async def _admin_extra_services_by_staff(
    db: AsyncSession,
    start: date,
    end: date,
    company_id: int,
    staff_ids: list[int],
    user_id_by_staff: dict[int, Optional[int]],
    barber_staff_ids: list[int] | None = None,
    factual_at: Optional[datetime] = None,
) -> dict[int, dict[str, float]]:
    """Extra-service quantity of the visits each administrator is credited with, as `staff id → components`.

    The visits are `_admin_assigned_records` — the ones the administrator's `clients` fact counts — so the shares add
    up to the branch's extra services, and `extra_services_pct` divides by those same visits.
    """
    records = await _admin_assigned_records(
        db, start, end, company_id, staff_ids, user_id_by_staff, barber_staff_ids, factual_at
    )
    # Only the visits that sold an extra: the rest add nothing and are the bulk of the branch's visits.
    timeline = await group_timeline(db)
    extra_by_appointment = {
        int(row.appointment_id): float(row.qty or 0.0)
        for row in (
            await db.execute(
                select(
                    Transaction.appointment_id.label('appointment_id'),
                    func.sum(func.coalesce(Transaction.amount, 0)).label('qty'),
                )
                .select_from(Transaction)
                .join(Appointment, Appointment.id == Transaction.appointment_id)
                .join(ACTIVE_GROUP_LINK, transaction_group_on(timeline))
                .where(
                    appt_revenue_filters(start, end, company_id, factual_at=factual_at),
                    IS_EXTRA_GROUP,
                )
                .group_by(Transaction.appointment_id)
            )
        ).all()
    }
    return {
        staff_id: {
            'extra_services_qty': sum(extra_by_appointment.get(int(row.id), 0.0) for row in rows),
        }
        for staff_id, rows in records.items()
    }


async def _admin_opz_events_by_created_appointments(
    db: AsyncSession,
    start: date,
    end: date,
    company_id: int,
    staff_ids: list[int],
    user_id_by_staff: dict[int, Optional[int]],
    barber_staff_ids: list[int] | None = None,
    *,
    opz_events: list[OpzEvent],
) -> dict[int, list[OpzEvent]]:
    """The OPZ events each administrator is credited with, by who was on shift when the rebooking was made."""
    if not staff_ids:
        return {}
    if barber_staff_ids:
        allowed_barbers = {int(staff_id) for staff_id in barber_staff_ids}
        opz_events = [
            event for event in opz_events
            if event.barber_staff_id in allowed_barbers
        ]
    events = [
        AdminAssignmentEvent(
            event_id=event.event_id,
            event_date=event.event_date,
            event_moment=event.create_date,
            created_user_id=event.created_user_id,
        )
        for event in opz_events
    ]
    assignments = await _admin_event_assignments(db, start, end, company_id, staff_ids, user_id_by_staff, events)
    by_staff: dict[int, list[OpzEvent]] = {int(staff_id): [] for staff_id in staff_ids}
    for event in opz_events:
        by_staff[assignments[event.event_id]].append(event)
    return by_staff


async def _admin_opz_by_created_appointments(
    db: AsyncSession,
    start: date,
    end: date,
    company_id: int,
    staff_ids: list[int],
    user_id_by_staff: dict[int, Optional[int]],
    barber_staff_ids: list[int] | None = None,
    *,
    opz_events: list[OpzEvent],
) -> dict[int, int]:
    by_staff = await _admin_opz_events_by_created_appointments(
        db, start, end, company_id, staff_ids, user_id_by_staff, barber_staff_ids, opz_events=opz_events
    )
    return {staff_id: len(events) for staff_id, events in by_staff.items()}


async def _admin_assigned_records(
    db: AsyncSession,
    start: date,
    end: date,
    company_id: int,
    staff_ids: list[int],
    user_id_by_staff: dict[int, Optional[int]],
    barber_staff_ids: list[int] | None = None,
    factual_at: Optional[datetime] = None,
    *,
    with_first_visits: bool = False,
) -> dict[int, tuple[Any, ...]]:
    """Assign each finished appointment to at most one admin, keeping admin totals aligned with barbers.

    Returns `staff id → their appointment rows` (`id`, `date`, and `is_first_visit` — the client's first visit in the
    branch — when `with_first_visits`, which costs one more grouped query). Cached per request on every
    argument that shapes the answer: the Overview's administrator mode and the Plan/fact row it must equal ask for the
    same segment up to five times. The result is read-only, hence the tuples; a cached answer that has the first-visit
    flag also serves a caller that does not need it.
    """
    if not staff_ids:
        return {}
    cache: dict[tuple[Any, ...], tuple[bool, dict[int, tuple[Any, ...]]]] = request_cache(db, 'admin_assigned_records')
    cache_key = (
        start,
        end,
        company_id,
        tuple(sorted(int(staff_id) for staff_id in staff_ids)),
        tuple(sorted((int(staff_id), user_id) for staff_id, user_id in user_id_by_staff.items())),
        tuple(sorted(barber_staff_ids)) if barber_staff_ids else None,
        factual_at,
    )
    cached = cache.get(cache_key)
    if cached is not None and (cached[0] or not with_first_visits):
        return cached[1]

    # The visits the branch's "clients" fact counts, so a segment without barbers (no staff_id
    # clause to hide the difference) cannot hand administrators the placeholder-staffed ones.
    appointment_filters = [appt_revenue_filters(start, end, company_id, factual_at=factual_at)]
    if barber_staff_ids:
        appointment_filters.append(Appointment.staff_id.in_(barber_staff_ids))

    columns = [Appointment.id, Appointment.date, Appointment.datetime, Appointment.created_user_id]
    stmt = select(*columns)
    if with_first_visits:
        first_days, on_first_day = first_visit_join(DateRange(start, end), company_id, [company_id])
        stmt = select(*columns, first_days.c.client_id.is_not(None).label('is_first_visit')).outerjoin(
            first_days, on_first_day
        )
    appointment_rows = (
        await db.execute(
            stmt.where(*appointment_filters).order_by(
                Appointment.date.asc(), Appointment.datetime.asc(), Appointment.id.asc()
            )
        )
    ).all()
    events = [
        AdminAssignmentEvent(
            event_id=int(appointment.id),
            event_date=coerce_date(appointment.date),
            event_moment=appointment.datetime,
            created_user_id=(
                int(appointment.created_user_id)
                if appointment.created_user_id is not None
                else None
            ),
        )
        for appointment in appointment_rows
    ]
    assignments = await _admin_event_assignments(db, start, end, company_id, staff_ids, user_id_by_staff, events)
    grouped: dict[int, list[Any]] = {int(staff_id): [] for staff_id in staff_ids}
    for appointment in appointment_rows:
        grouped[assignments[int(appointment.id)]].append(appointment)
    records = {staff_id: tuple(rows) for staff_id, rows in grouped.items()}
    cache[cache_key] = (with_first_visits, records)
    return records


async def _admin_clients_by_finished_appointments(
    db: AsyncSession,
    start: date,
    end: date,
    company_id: int,
    staff_ids: list[int],
    user_id_by_staff: dict[int, Optional[int]],
    barber_staff_ids: list[int] | None = None,
    factual_at: Optional[datetime] = None,
) -> dict[int, int]:
    records = await _admin_assigned_records(
        db, start, end, company_id, staff_ids, user_id_by_staff, barber_staff_ids, factual_at
    )
    return {staff_id: len(rows) for staff_id, rows in records.items()}


async def _fact_metric_components(
    db: AsyncSession,
    start: date,
    end: date,
    company_id: int,
    *,
    opz_override: float,
    factual_at: Optional[datetime] = None,
) -> dict[str, float]:
    """Branch-level plan/fact components; the caller counts OPZ events once per branch and passes the count."""
    factual_at = factual_at or factual_now()
    average_check = await _average_check_block(
        db,
        DateRange(start, end),
        company_id,
        factual_at=factual_at,
    )
    goods_metrics = await _goods_sales_metrics(
        db, start, end, company_id, factual_at=factual_at
    )
    values: dict[str, float] = {
        'revenue': float(average_check['numerator'] or 0),
        # The block counts exactly the branch's completed visits that "clients" means here.
        'clients': float(average_check['completed_appointments']),
        'avg_check_denominator': float(average_check['denominator'] or 0),
        'opz_qty': float(opz_override),
    }
    values.update(
        await _service_group_counts(db, start, end, company_id, factual_at)
    )
    values.update(goods_metrics)
    return derive_metric_values(values, include_zero_derived=True, prefer_explicit=False)


async def _staff_fact_components_by_branch(
    db: AsyncSession,
    start: date,
    end: date,
    company_id: int,
    staff_ids: list[int],
    category_by_staff_id: dict[int, str],
    admin_clients_by_staff: dict[int, int],
    admin_opz_by_staff: dict[int, int],
    admin_extra_metrics_by_staff: dict[int, dict[str, float]],
    review_facts_by_staff: dict[int, float],
    manual_opz_by_staff: dict[int, float],
    opz_events: list[OpzEvent],
    factual_at: Optional[datetime] = None,
) -> dict[int, dict[str, float]]:
    """Calculate staff facts with a bounded set of branch-level aggregate queries."""
    factual_at = factual_at or factual_now()
    if not staff_ids:
        return {}

    appointment_rows = (
        await db.execute(
            select(
                Appointment.staff_id,
                func.count(func.distinct(Appointment.id)).label('appointments'),
            )
            .where(
                appt_revenue_filters(
                    start, end, company_id, factual_at=factual_at
                )
            )
            .group_by(Appointment.staff_id)
        )
    ).all()
    appointments_by_staff: dict[int, float] = defaultdict(float)
    for row in appointment_rows:
        if row.staff_id is not None:
            appointments_by_staff[int(row.staff_id)] += float(row.appointments or 0)

    service_branches = service_revenue_union(
        DateRange(start, end),
        company_id,
        None,
        None,
        factual_at,
        extra_columns=(Appointment.staff_id.label('staff_id'),),
    )
    service_rows = (
        await db.execute(
            select(
                service_branches.c.staff_id,
                func.coalesce(func.sum(service_branches.c.amount), 0.0).label('revenue'),
            )
            .group_by(service_branches.c.staff_id)
        )
    ).all()
    service_revenue_by_staff: dict[int, float] = defaultdict(float)
    for row in service_rows:
        if row.staff_id is not None:
            service_revenue_by_staff[int(row.staff_id)] += float(row.revenue or 0.0)

    attributed_staff_id = _financial_attributed_staff_id()
    direct_rows = (
        await db.execute(
            _direct_revenue_stmt(
                _direct_payment_filters(DateRange(start, end), company_id, None, factual_at),
                columns=(attributed_staff_id.label('attributed_staff_id'),),
                group_by=(attributed_staff_id,),
                classified_only=True,
            )
        )
    ).all()
    goods_revenue_by_staff: dict[int, float] = defaultdict(float)
    topup_revenue_by_staff: dict[int, float] = defaultdict(float)
    for row in direct_rows:
        goods_revenue = float(row.goods_revenue or 0.0)
        topup_revenue = float(row.topup_revenue or 0.0)
        if row.attributed_staff_id is not None:
            goods_revenue_by_staff[int(row.attributed_staff_id)] += goods_revenue
            topup_revenue_by_staff[int(row.attributed_staff_id)] += topup_revenue

    goods_rows = (
        await db.execute(_goods_sales_stmt(start, end, company_id, factual_at, by_master=True))
    ).all()
    goods_metrics_by_staff = {
        int(row.master_id): {
            'cosmo_qty': float(row.qty or 0.0),
            'cosmo_sum': float(row.revenue or 0.0),
        }
        for row in goods_rows
        if row.master_id is not None
    }

    groups = await active_groups(db, [company_id], start, end)
    service_group_rows = (
        await db.execute(
            _service_group_stmt(start, end, company_id, factual_at, by_staff=True, timeline=await group_timeline(db))
        )
    ).all()
    rows_by_staff: dict[int, list] = defaultdict(list)
    for row in service_group_rows:
        if row.staff_id is not None:
            rows_by_staff[int(row.staff_id)].append(row)
    service_groups_by_staff = {
        staff_id: _group_facts(groups, rows) for staff_id, rows in rows_by_staff.items()
    }

    barber_opz_by_staff: dict[int, float] = defaultdict(float)
    for event in opz_events:
        if event.barber_staff_id is not None:
            barber_opz_by_staff[int(event.barber_staff_id)] += 1.0

    facts_by_staff: dict[int, dict[str, float]] = {}
    for staff_id in staff_ids:
        is_admin = category_by_staff_id.get(staff_id) == 'administrator'
        denominator = appointments_by_staff.get(staff_id, 0.0)
        revenue = (
            service_revenue_by_staff.get(staff_id, 0.0)
            + goods_revenue_by_staff.get(staff_id, 0.0)
            + topup_revenue_by_staff.get(staff_id, 0.0)
        )
        if is_admin:
            values = {
                'revenue': revenue,
                'clients': float(admin_clients_by_staff.get(staff_id, 0)),
                # The share of extras is over the visits credited to him, and segments sum numerator and base alike.
                'extra_services_denominator': float(admin_clients_by_staff.get(staff_id, 0)),
                'avg_check_denominator': denominator,
                'opz_qty': (
                    float(admin_opz_by_staff.get(staff_id, 0))
                    + float(manual_opz_by_staff.get(staff_id, 0.0))
                ),
                REVIEWS_QTY_CODE: float(review_facts_by_staff.get(staff_id, 0.0)),
            }
            values.update(admin_extra_metrics_by_staff.get(staff_id, {}))
        else:
            values = {
                'revenue': revenue,
                'clients': denominator,
                'avg_check_denominator': denominator,
                'extra_services_denominator': denominator,
                'opz_qty': barber_opz_by_staff.get(staff_id, 0.0),
            }
            values.update(service_groups_by_staff.get(staff_id) or _group_facts(groups, []))
        values.update(goods_metrics_by_staff.get(staff_id, {}))
        facts_by_staff[staff_id] = derive_metric_values(
            values,
            include_zero_derived=True,
            prefer_explicit=False,
        )
    return facts_by_staff


def _with_derived_extras_plan(values: dict[str, float], catalog: MetricCatalog) -> dict[str, float]:
    """A barber's or branch's plan of extra services is the sum of the plans of the groups counting as extra.

    Read, not stored: the stored `extra_services_qty` / `_pct` are dropped. `catalog` is the one of the PLAN's month
    (`metric_catalog(.., plan_start, plan_end)`), so a month sums the groups that counted as extra in it, whatever the
    owner changed later. Only groups with a plan add to it; none has one — no extras plan.
    """
    out = {code: value for code, value in values.items() if code not in ('extra_services_qty', 'extra_services_pct')}
    if any(code in out for code in catalog.extra_codes):
        out['extra_services_qty'] = sum(out.get(code, 0.0) for code in catalog.extra_codes)
    return out


async def group_plan_pcts(
    db: AsyncSession,
    start: date,
    end: date,
    company_ids: list[int],
) -> dict[int, dict[int, tuple[str, bool, float]]]:
    """`{company: {group_id: (code, is_active, fraction)}}` of the group percents saved for exactly this period.

    `is_active` is the group's state on `start`, the first day of the plan's month. A group with no stretch covering
    that day did not exist yet: its stored percent is returned as inactive, never as one that plans.
    """
    if not company_ids:
        return {}
    rows = await db.execute(
        select(
            PlanBranchGroupSetting.company_id,
            PlanBranchGroupSetting.group_id,
            KpiGroup.code,
            KpiGroupPeriod.is_active,
            PlanBranchGroupSetting.pct,
        )
        .join(KpiGroup, KpiGroup.id == PlanBranchGroupSetting.group_id)
        .outerjoin(
            KpiGroupPeriod,
            and_(
                KpiGroupPeriod.group_id == KpiGroup.id,
                KpiGroupPeriod.valid_from <= start,
                start < KpiGroupPeriod.valid_to,
            ),
        )
        .where(
            PlanBranchGroupSetting.period_start == start,
            PlanBranchGroupSetting.period_end == end,
            PlanBranchGroupSetting.company_id.in_(company_ids),
        )
    )
    out: dict[int, dict[int, tuple[str, bool, float]]] = {}
    for company_id, group_id, code, is_active, pct in rows:
        out.setdefault(int(company_id), {})[int(group_id)] = (code, bool(is_active), float(pct))
    return out


async def _plan_metric_components_by_company(
    db: AsyncSession,
    start: date,
    end: date,
    company_ids: list[int],
) -> dict[int, dict[str, float]]:
    if not company_ids:
        return {}
    # The catalog of the plan's own month: its groups are the columns the plan was made for and its extra flags the
    # ones the derived extras plan sums (the request's catalog may span other months).
    catalog = await metric_catalog(db, company_ids, start, end)
    metric_codes = {metric['code'] for metric in catalog.metrics}
    stmt = (
        select(PlanMetric.company_id, PlanMetric.metric_code, PlanMetric.value)
        .where(
            PlanMetric.period_start == start,
            PlanMetric.period_end == end,
            PlanMetric.company_id.in_(company_ids),
            PlanMetric.staff_id.is_(None),
            PlanMetric.metric_code.in_(metric_codes),
            # A plan for a period outside the branch's window is not the tenant's to meet:
            # its facts are trimmed, so counting the plan alone would read as a total miss
            # and drag the whole network's execution down with it.
            reporting_window_clause(PlanMetric.company_id, PlanMetric.period_end),
        )
    )
    rows = (await db.execute(stmt)).all()
    out: dict[int, dict[str, float]] = {company_id: {} for company_id in company_ids}
    for row in rows:
        out.setdefault(row.company_id, {})[row.metric_code] = float(row.value or 0)
    return {
        company_id: derive_metric_values(_with_derived_extras_plan(values, catalog), include_zero_derived=False)
        for company_id, values in out.items()
    }


async def _plan_branch_setting(
    db: AsyncSession, start: date, end: date, company_id: int
) -> PlanBranchSetting | None:
    """The branch's saved percent rules for exactly this plan period."""
    return await db.scalar(
        select(PlanBranchSetting).where(
            PlanBranchSetting.period_start == start,
            PlanBranchSetting.period_end == end,
            PlanBranchSetting.company_id == company_id,
        )
    )


async def _plan_rules_for_branch(
    db: AsyncSession,
    start: date,
    end: date,
    company_id: int,
) -> dict[str, float] | None:
    """Percent rules the branch plan was generated from, keyed by the metric code each one produces."""
    catalog = await metric_catalog(db, [company_id], start, end)
    setting = await _plan_branch_setting(db, start, end, company_id)
    group_pcts = (await group_plan_pcts(db, start, end, [company_id])).get(company_id, {})
    window = (await fetch_reporting_windows(db, [company_id])).get(company_id)
    if window is not None and not window.covers(end):
        return None
    rules: dict[str, float] = {}
    for code in catalog.group_codes:
        for group_code, is_active, fraction in group_pcts.values():
            if is_active and group_code == code:
                rules[code] = round_optional(fraction * 100.0)
    for field, code in PLAN_RULE_METRIC_CODES.items():
        if (value := setting_display_value(setting, field)) is not None:
            rules[code] = value
    return rules or None


async def _plan_metric_components_by_staff(
    db: AsyncSession,
    start: date,
    end: date,
    company_id: int,
    staff_ids: list[int],
) -> tuple[dict[int, dict[str, float]], dict[int, str]]:
    if not staff_ids:
        return {}, {}
    catalog = await metric_catalog(db, [company_id], start, end)
    metric_codes = {metric['code'] for metric in catalog.metrics}
    stmt = (
        select(PlanMetric.staff_id, PlanMetric.staff_category, PlanMetric.metric_code, PlanMetric.value)
        .where(
            PlanMetric.period_start == start,
            PlanMetric.period_end == end,
            PlanMetric.company_id == company_id,
            PlanMetric.staff_id.in_(staff_ids),
            PlanMetric.metric_code.in_(metric_codes),
            reporting_window_clause(PlanMetric.company_id, PlanMetric.period_end),
        )
    )
    rows = (await db.execute(stmt)).all()
    out: dict[int, dict[str, float]] = {staff_id: {} for staff_id in staff_ids}
    input_rows = (
        await db.execute(
            select(PlanStaffInput).where(
                PlanStaffInput.period_start == start,
                PlanStaffInput.period_end == end,
                PlanStaffInput.company_id == company_id,
                PlanStaffInput.staff_id.in_(staff_ids),
            )
        )
    ).scalars().all()
    branch_setting = await _plan_branch_setting(db, start, end, company_id)
    branch_values: dict[str, Any] = {
        field: getattr(branch_setting, field, None)
        for field in BRANCH_SETTING_FIELDS
    }
    branch_values['group_pcts'] = {
        code: fraction
        for code, is_active, fraction in (await group_plan_pcts(db, start, end, [company_id])).get(
            company_id, {}
        ).values()
        if is_active
    }
    # The PlanMetric query above is cut by the window; input-derived values must follow it,
    # or a month the tenant does not own would keep its staff plans against a trimmed fact.
    window = (await fetch_reporting_windows(db, [company_id])).get(company_id)
    if window is None or window.covers(end):
        for row in input_rows:
            staff_id = int(row.staff_id)
            out.setdefault(staff_id, {}).update(
                staff_metric_values_from_input(
                    {
                        'staff_category': row.staff_category,
                        **{
                            field: getattr(row, field, None)
                            for field in STAFF_INPUT_FIELDS
                        },
                    },
                    branch_values,
                    catalog,
                )
            )
    categories: dict[int, str] = {
        int(row.staff_id): row.staff_category
        for row in input_rows
        if row.staff_category in STAFF_CATEGORIES
    }
    for row in rows:
        if row.staff_id is None:
            continue
        staff_id = int(row.staff_id)
        out.setdefault(staff_id, {})[row.metric_code] = float(row.value or 0)
        if row.staff_category in STAFF_CATEGORIES:
            categories[staff_id] = row.staff_category
    return {
        staff_id: derive_metric_values(
            values if categories.get(staff_id) == 'administrator' else _with_derived_extras_plan(values, catalog),
            include_zero_derived=False,
        )
        for staff_id, values in out.items()
    }, categories


async def resolve_plan_period(
    db: AsyncSession,
    start: date,
    end: date,
    company_ids: list[int],
) -> tuple[date, date]:
    if not company_ids:
        return start, end

    if start.year == end.year and start.month == end.month:
        month_start, month_end = month_window(start, start)
        month_count = await db.scalar(
            select(func.count())
            .select_from(PlanMetric)
            .where(
                PlanMetric.period_start == month_start,
                PlanMetric.period_end == month_end,
                PlanMetric.company_id.in_(company_ids),
            )
        )
        if month_count:
            return month_start, month_end

    return start, end


async def _fetch_company_staff(
    db: AsyncSession,
    company_id: int,
    start: date,
    end: date,
    plan_start: date,
    plan_end: date,
) -> list[Any]:
    stmt = (
        select(Staff.id, Staff.name, Staff.position, Staff.user_id, Staff.fired)
        .where(
            Staff.company_id == company_id,
            period_relevant_staff_clause(start, end, plan_start, plan_end),
        )
        # Staff.id as the final tiebreaker: two staff can share a position and name.
        .order_by(Staff.position.asc(), Staff.name.asc(), Staff.id.asc())
    )
    return [
        row for row in (await db.execute(stmt)).all()
        if not is_service_staff_name(row.name)
    ]


async def _branch_staff_role_context(
    db: AsyncSession,
    start: date,
    end: date,
    plan_start: date,
    plan_end: date,
    branch_id: int,
) -> BranchStaffContext:
    """Staff, plan categories and monthly role periods of one branch.

    Plan/fact rows, the additional-OPZ editor and the Overview of an administrator must spread the same events over
    the same people, so all of them read the branch staff through this one helper.
    """
    staff_rows = await _fetch_company_staff(
        db,
        branch_id,
        start,
        end,
        plan_start,
        plan_end,
    )
    staff_ids = [int(row.id) for row in staff_rows]
    plans_by_staff, categories_by_staff = await _plan_metric_components_by_staff(
        db,
        plan_start,
        plan_end,
        branch_id,
        staff_ids,
    )
    categories_by_staff_id: dict[int, str] = {}
    for staff in staff_rows:
        sid = int(staff.id)
        plan_values = plans_by_staff.get(sid, {})
        categories_by_staff_id[sid] = staff_row_category(staff, categories_by_staff.get(sid), plan_values)
    role_periods_by_staff = await staff_role_periods_by_staff(
        db,
        start,
        end,
        branch_id,
        {int(staff.id): staff.position for staff in staff_rows},
    )
    return BranchStaffContext(
        staff_rows=staff_rows,
        staff_ids=staff_ids,
        plans_by_staff=plans_by_staff,
        categories_by_staff_id=categories_by_staff_id,
        role_periods_by_staff=role_periods_by_staff,
        user_id_by_staff={int(staff.id): staff.user_id for staff in staff_rows},
    )


async def admin_opz_by_staff_for_period(
    db: AsyncSession,
    start: date,
    end: date,
    plan_start: date,
    plan_end: date,
    branch_id: int,
) -> dict[int, float]:
    """Calculated OPZ per administrator, exactly as the Plan/fact staff rows count it.

    The barber filter and the role segments are part of the result: an event anchored on
    a barber the branch no longer lists never reaches an administrator row, so a column
    that skipped them would offer a larger baseline than the fact it is added to.
    """
    factual_at = factual_now()
    ctx = await _branch_staff_role_context(db, start, end, plan_start, plan_end, branch_id)
    if not ctx.staff_ids:
        return {}
    opz_events = await fetch_opz_events(db, start, end, branch_id, factual_at=factual_at)
    totals: dict[int, float] = {}
    for segment in role_segments_with_events(ctx, start, end, opz_events):
        if not segment.admin_ids:
            continue
        counts = await _admin_opz_by_created_appointments(
            db,
            segment.start,
            segment.end,
            branch_id,
            segment.admin_ids,
            ctx.user_id_by_staff,
            segment.barber_ids,
            opz_events=segment.events,
        )
        for sid, value in counts.items():
            totals[sid] = totals.get(sid, 0.0) + float(value)
    return totals


@dataclass(frozen=True)
class _StaffOpzSegment:
    """One role segment of a window with an employee's calculated OPZ in it.

    `records` are the appointment rows credited to them as an administrator (`None` in a month as a barber,
    where the visits are their own).
    """

    start: date
    end: date
    events: tuple[OpzEvent, ...]
    records: Optional[tuple[Any, ...]]


async def _staff_opz_segments(
    db: AsyncSession,
    start: date,
    end: date,
    plan_start: date,
    plan_end: date,
    branch_id: int,
    staff_id: int,
    factual_at: Optional[datetime] = None,
) -> tuple[_StaffOpzSegment, ...]:
    """The employee's OPZ attributed the way Plan/fact attributes it, per role segment of the window.

    In a month as an administrator the events credited to them by who made the rebooking, over the records
    credited to them; in a month as a barber the events of their own visits. Cached per request: the Overview asks
    for the current window twice (the split cards and the daily series). Immutable, so callers cannot corrupt it.
    """
    factual_at = factual_at or factual_now()
    cache: dict[tuple[Any, ...], tuple[_StaffOpzSegment, ...]] = request_cache(db, 'staff_opz_segments')
    cache_key = (start, end, plan_start, plan_end, int(branch_id), int(staff_id), factual_at)
    cached = cache.get(cache_key)
    if cached is not None:
        return cached
    segments = await _compute_staff_opz_segments(
        db, start, end, plan_start, plan_end, branch_id, staff_id, factual_at
    )
    cache[cache_key] = segments
    return segments


async def _compute_staff_opz_segments(
    db: AsyncSession,
    start: date,
    end: date,
    plan_start: date,
    plan_end: date,
    branch_id: int,
    staff_id: int,
    factual_at: datetime,
) -> tuple[_StaffOpzSegment, ...]:
    ctx = await _branch_staff_role_context(db, start, end, plan_start, plan_end, branch_id)
    if staff_id not in ctx.staff_ids:
        return ()
    opz_events = await fetch_opz_events(db, start, end, branch_id, factual_at=factual_at)
    segments = []
    for segment in role_segments_with_events(ctx, start, end, opz_events):
        if segment.categories.get(staff_id) != 'administrator':
            segments.append(_StaffOpzSegment(
                segment.start,
                segment.end,
                tuple(event for event in segment.events if event.barber_staff_id == staff_id),
                None,
            ))
            continue
        events_by_admin = await _admin_opz_events_by_created_appointments(
            db,
            segment.start,
            segment.end,
            branch_id,
            segment.admin_ids,
            ctx.user_id_by_staff,
            segment.barber_ids,
            opz_events=segment.events,
        )
        records = await _admin_assigned_records(
            db,
            segment.start,
            segment.end,
            branch_id,
            segment.admin_ids,
            ctx.user_id_by_staff,
            segment.barber_ids,
            factual_at,
            with_first_visits=True,
        )
        segments.append(
            _StaffOpzSegment(segment.start, segment.end, tuple(events_by_admin[staff_id]), records[staff_id])
        )
    return tuple(segments)


async def _staff_opz_window_facts(
    db: AsyncSession,
    start: date,
    end: date,
    plan_start: date,
    plan_end: date,
    branch_id: int,
    staff_id: int,
    factual_at: Optional[datetime] = None,
) -> tuple[float, float, int, int]:
    """One employee's calculated OPZ as Plan/fact counts it: `(after first, after repeat, visits, first visits)`.

    `visits` are what OPZ % divides by and `first visits` the part of them that were the client's first in the
    branch. The manual top-up is not included.
    """
    factual_at = factual_at or factual_now()
    first = repeat = 0.0
    visits = first_visits = 0
    for segment in await _staff_opz_segments(db, start, end, plan_start, plan_end, branch_id, staff_id, factual_at):
        first += sum(1 for event in segment.events if event.first_visit)
        repeat += sum(1 for event in segment.events if not event.first_visit)
        if segment.records is not None:
            visits += len(segment.records)
            first_visits += sum(1 for record in segment.records if record.is_first_visit)
            continue
        segment_range = DateRange(segment.start, segment.end)
        segment_visits, _ = await _completed_visit_counts(
            db, segment_range, branch_id, staff_id, [branch_id], factual_at
        )
        visits += segment_visits
        first_visits += await first_visit_count(db, segment_range, branch_id, staff_id, [branch_id], factual_at)
    return first, repeat, visits, first_visits


async def _administrator_personal_block(
    db: AsyncSession,
    current_dr: DateRange,
    prev_dr: DateRange,
    branch_id: int,
    staff_id: int,
    factual_at: datetime,
    calculated_opz: tuple[float, float],
) -> tuple[dict[str, Any], float, float]:
    """An administrator's own row of Plan/fact for the two Overview windows, so both screens agree.

    Reads `_staff_plan_groups_for_branch`, the Plan/fact path itself, once per window, each counting its manual
    values by the rule of its own window, as the Overview's own delta does. `calculated_opz` is the
    calculated OPZ of both windows (the split's sum): what Plan/fact adds on top of it is the manual top-up, which
    is returned for each window next to the block so the total OPZ of the cards can be built from the same parts.
    """
    facts = []
    for window in (current_dr, prev_dr):
        plan_start, plan_end = await resolve_plan_period(db, window.start, window.end, [branch_id])
        groups = await _staff_plan_groups_for_branch(
            db,
            window.start,
            window.end,
            plan_start,
            plan_end,
            branch_id,
            staff_id,
            factual_at=factual_at,
        )
        cells = {cell['code']: cell['fact'] for cell in groups[0]['metrics']} if groups else None
        # A row Plan/fact does not list is a person with no facts: zeros, not blanks.
        facts.append(cells if cells is not None else {code: 0.0 for code in ADMIN_METRIC_CODES})
    current, previous = facts
    manual = [float(fact.get(OPZ_QTY_CODE) or 0.0) - calculated for fact, calculated in zip(facts, calculated_opz)]
    if any(top_up < 0 for top_up in manual):
        # The Overview and Plan/fact count the same OPZ twice, so Plan/fact can never fall short of the calculated
        # part. The clamp below only keeps a negative top-up off the screen; this says the two have diverged.
        logger.warning(
            'Administrator OPZ in Plan/fact is below the Overview calculation: branch=%s staff=%s '
            'plan_fact=%s overview=%s',
            branch_id,
            staff_id,
            [fact.get(OPZ_QTY_CODE) for fact in facts],
            list(calculated_opz),
        )
    manual = [max(0.0, top_up) for top_up in manual]
    metrics = {
        code: {
            'value': current.get(code),
            'previous_value': previous.get(code),
            'change_pct': _optional_pct_change(current.get(code), previous.get(code)),
        }
        for code in ADMIN_METRIC_CODES
    }
    block = {'staff_id': staff_id, 'company_id': branch_id, 'metrics': metrics, 'opz_manual_qty': manual[0]}
    return block, manual[0], manual[1]


async def fetch_administrator_opz_daily(
    db: AsyncSession,
    start: date,
    end: date,
    branch_id: int,
    staff_id: int,
    factual_at: Optional[datetime] = None,
) -> dict[date, tuple[int, int]]:
    """The employee's calculated OPZ per day as the Overview cards count it: `day → (events, visits)`.

    Manual values stay out of the series (it is shared with the financial overview report), so it sums to the
    cards' calculated part, not to their total.
    """
    factual_at = factual_at or factual_now()
    plan_start, plan_end = await resolve_plan_period(db, start, end, [branch_id])
    days: defaultdict[date, list[int]] = defaultdict(lambda: [0, 0])
    for segment in await _staff_opz_segments(db, start, end, plan_start, plan_end, branch_id, staff_id, factual_at):
        for event in segment.events:
            days[event.event_date][0] += 1
        if segment.records is not None:
            for record in segment.records:
                days[coerce_date(record.date)][1] += 1
            continue
        rows = await db.execute(
            select(Appointment.date, func.count(func.distinct(Appointment.id)))
            .where(appt_revenue_filters(segment.start, segment.end, branch_id, staff_id, factual_at=factual_at))
            .group_by(Appointment.date)
        )
        for day, visits in rows.all():
            days[coerce_date(day)][1] += int(visits or 0)
    return {day: (events, visits) for day, (events, visits) in days.items()}


async def _staff_plan_groups_for_branch(
    db: AsyncSession,
    start: date,
    end: date,
    plan_start: date,
    plan_end: date,
    branch_id: int,
    staff_id: Optional[int] = None,
    include_all_staff: bool = False,
    company_title: str | None = None,
    opz_events: list[OpzEvent] | None = None,
    factual_at: Optional[datetime] = None,
) -> list[dict[str, Any]]:
    """Plan/fact rows of a branch's staff."""
    factual_at = factual_at or factual_now()
    # Categories, attribution and facts are calculated for the whole branch, and only
    # the rendered rows are filtered afterwards. Narrowing the staff scope earlier
    # assigns every unclaimed event to the remaining administrators and changes facts.
    ctx = await _branch_staff_role_context(db, start, end, plan_start, plan_end, branch_id)
    if opz_events is None:
        opz_events = await fetch_opz_events(
            db, start, end, branch_id, factual_at=factual_at
        )
    # The legacy month set is decided once for the whole period: a role segment is a slice of it,
    # and deciding per slice would let a partial period claim a whole month after all.
    legacy_manual_months = countable_manual_months(start, end, factual_at)
    fact_components_by_staff: dict[int, list[dict[str, float]]] = {
        sid: [] for sid in ctx.staff_ids
    }
    for segment in role_segments_with_events(ctx, start, end, opz_events):
        admin_clients_by_staff = await _admin_clients_by_finished_appointments(
            db,
            segment.start,
            segment.end,
            branch_id,
            segment.admin_ids,
            ctx.user_id_by_staff,
            segment.barber_ids,
            factual_at=factual_at,
        )
        admin_opz_by_staff = await _admin_opz_by_created_appointments(
            db,
            segment.start,
            segment.end,
            branch_id,
            segment.admin_ids,
            ctx.user_id_by_staff,
            segment.barber_ids,
            opz_events=segment.events,
        )
        admin_extra_metrics_by_staff = await _admin_extra_services_by_staff(
            db,
            segment.start,
            segment.end,
            branch_id,
            segment.admin_ids,
            ctx.user_id_by_staff,
            segment.barber_ids,
            factual_at=factual_at,
        )
        admin_review_facts_by_staff = await manual_fact_values_by_staff(
            db,
            segment.start,
            segment.end,
            branch_id,
            segment.admin_ids,
            REVIEWS_QTY_CODE,
            legacy_manual_months,
        )
        admin_manual_opz_by_staff = await manual_fact_values_by_staff(
            db,
            segment.start,
            segment.end,
            branch_id,
            segment.admin_ids,
            OPZ_QTY_CODE,
            legacy_manual_months,
        )
        segment_facts = await _staff_fact_components_by_branch(
            db,
            segment.start,
            segment.end,
            branch_id,
            ctx.staff_ids,
            segment.categories,
            admin_clients_by_staff,
            admin_opz_by_staff,
            admin_extra_metrics_by_staff,
            admin_review_facts_by_staff,
            admin_manual_opz_by_staff,
            segment.events,
            factual_at,
        )
        for sid, values in segment_facts.items():
            fact_components_by_staff.setdefault(sid, []).append(values)
    catalog = await metric_catalog(db, [branch_id], start, end)
    facts_by_staff = {
        sid: sum_metric_components(component_rows, catalog)
        for sid, component_rows in fact_components_by_staff.items()
    }

    staff_rows = ctx.staff_rows
    if not include_all_staff:
        staff_rows = [
            staff for staff in staff_rows
            if is_visible_staff_row(
                ctx.plans_by_staff.get(int(staff.id), {}),
                facts_by_staff.get(int(staff.id), {}),
                ctx.categories_by_staff_id[int(staff.id)],
            )
        ]

    groups: list[dict[str, Any]] = []
    for staff in staff_rows:
        sid = int(staff.id)
        plan_values = ctx.plans_by_staff.get(sid, {})
        category = ctx.categories_by_staff_id[sid]
        metrics = catalog.for_category(category)
        cells = metric_cells(
            plan_values,
            facts_by_staff.get(sid, {}),
            metrics,
        )
        for cell in cells:
            cell['calculation_scope'] = metric_scope_for_category(
                category,
                cell['code'],
            )
        groups.append({
            'company_id': branch_id,
            'company_title': company_title,
            'staff_id': sid,
            'title': staff.name,
            'position': staff.position,
            # Dismissed people stay in the months they worked in (`_period_relevant_staff_clause`); the page marks them.
            'fired': bool(staff.fired),
            'scope': 'staff',
            'category': category,
            'category_label': STAFF_CATEGORY_LABELS.get(category, STAFF_CATEGORY_LABELS['unknown']),
            'metrics': cells,
        })
    if staff_id is not None:
        return [group for group in groups if group.get('staff_id') == staff_id]
    return groups


# What a position title can read as to be a «Роль» of the filters: a barber level or the administrator position.
LEVEL_KINDS = ('barber', 'administrator')


def level_titles_include_administrators(titles: Collection[str]) -> bool:
    """Whether any of the matched role titles is the administrator position."""
    return any(normalize_staff_category(title) == 'administrator' for title in titles)


def level_key(title: Optional[str]) -> Optional[str]:
    """Spelling-proof key of a position title: «ТОП-барбер», «ТОП Барбер» and «топ барбер» share one.

    Lowercase, `ё` as `е`, letters and digits only. `None` for an empty title.
    """
    key = ''.join(char for char in str(title or '').lower().replace('ё', 'е') if char.isalnum())
    return key or None


async def _staff_positions_for_period(
    db: AsyncSession,
    staff_ids: Collection[int],
    end: date,
) -> dict[int, tuple[Optional[int], Optional[str]]]:
    """`{staff_id: (position_id, position_title)}` — the barber level of each person as of the period END.

    It is the latest `staff_position_months` row with `month <= first day of the end's month`: a promotion
    counts from the month the sync snapshotted it, so a period spanning one reads the new level. A person with
    no such row (the period starts before the sync began to snapshot) falls back to the current `staff` position.
    The title always comes from the same source as the id.
    """
    month = end.replace(day=1)
    cache: dict[tuple[date, int], tuple[Optional[int], Optional[str]]] = request_cache(db, 'staff_positions')
    missing = sorted({int(staff_id) for staff_id in staff_ids if (month, int(staff_id)) not in cache})
    if missing:
        resolved: dict[int, tuple[Optional[int], Optional[str]]] = {}
        snapshots = await db.execute(
            select(StaffPositionMonth.staff_id, StaffPositionMonth.position_id, StaffPositionMonth.position_title)
            .where(StaffPositionMonth.staff_id.in_(missing), StaffPositionMonth.month <= month)
            .order_by(StaffPositionMonth.staff_id.asc(), StaffPositionMonth.month.desc())
        )
        for row in snapshots.all():
            resolved.setdefault(int(row.staff_id), (row.position_id, row.position_title))
        unresolved = [staff_id for staff_id in missing if staff_id not in resolved]
        if unresolved:
            current = await db.execute(
                select(Staff.id, Staff.position_id, Staff.position).where(Staff.id.in_(unresolved))
            )
            for row in current.all():
                resolved[int(row.id)] = (row.position_id, row.position)
        for staff_id in missing:
            cache[(month, staff_id)] = resolved.get(staff_id, (None, None))
    return {int(staff_id): cache[(month, int(staff_id))] for staff_id in staff_ids}


async def fetch_staff(
    db: AsyncSession,
    company_id: Optional[int] = None,
    allowed_company_ids: Optional[list[int]] = None,
    force_allowed: bool = False,
    include_staff_ids: Optional[list[int]] = None,
    start: Optional[date] = None,
    end: Optional[date] = None,
    staff_id: Optional[StaffSelection] = None,
) -> list[dict[str, Any]]:
    """Staff of the branches in scope, optionally narrowed to one reporting period or to one employee or a group.

    The employee filter sits next to the branch filter and has to agree with it: a period
    the branch cannot report on must not offer its people either. Without a period the
    whole scope is listed, which is what the callers that only administer staff want.

    The synthetic mirror rows of portal owners, branch admins and managers
    (`PORTAL_MIRROR_POSITIONS`) are never listed: they are accounts, not staff.
    """
    allowed = await resolve_allowed_company_ids(db, allowed_company_ids, force_allowed)
    stmt = (
        select(
            Staff.id,
            Staff.name,
            Staff.position,
            Staff.position_id,
            Staff.user_id,
            Staff.company_id,
            Staff.fired,
            Company.title.label('company_title'),
        )
        .select_from(Staff)
        .join(Company, Company.id == Staff.company_id)
        .where(
            counts_as_staff(),
            or_(
                period_relevant_staff_clause(start, end, *month_window(start, end))
                if start is not None and end is not None
                else Staff.fired == 0,
                Staff.id.in_(sorted(set(include_staff_ids or []))),
            ),
        )
        .order_by(*branch_order_by(), Staff.name.asc(), Staff.id.asc())
    )
    if allowed is not None:
        stmt = stmt.where(Company.id.in_(allowed))
    if company_id is not None:
        stmt = stmt.where(Company.id == company_id)
    if staff_id is not None:
        stmt = stmt.where(staff_match(Staff.id, staff_id))
    if start is not None and end is not None:
        stmt = stmt.where(branch_window_overlap_clause(Staff.company_id, start, end))

    rows = [
        row
        for row in (await db.execute(stmt)).all()
        if not is_service_staff_name(row.name)
    ]
    categories = await _staff_label_categories(db, rows, start, end)
    if start is not None and end is not None:
        positions = await _staff_positions_for_period(db, [int(row.id) for row in rows], end)
    else:
        positions = {int(row.id): (row.position_id, row.position) for row in rows}
    items = []
    for row in rows:
        category = categories.get((int(row.company_id), int(row.id)))
        position_id, position_title = positions[int(row.id)]
        # A level needs both its id (the filter) and its title (the label). Its kind is what the title reads as, the
        # same rule `staff_ids_for_levels` applies, so an option never stands for people the Overview group omits:
        # a barber level belongs to barbers and mixed people, «Администратор» to administrators and mixed people.
        # A mixed person gets the level their position at the period end names.
        level_kind = normalize_staff_category(position_title)
        has_level = (
            position_id is not None
            and level_key(position_title)
            and level_kind in LEVEL_KINDS
            and category in (level_kind, 'mixed')
        )
        items.append({
            'id': row.id,
            'name': row.name,
            'position': row.position,
            'position_id': position_id,
            'level': {'key': level_key(position_title), 'title': position_title, 'kind': level_kind}
            if has_level else None,
            'user_id': row.user_id,
            'company_id': row.company_id,
            'company_title': row.company_title,
            'is_active': not bool(row.fired),
            'category': category,
        })
    return items


async def fetch_last_shift_days(db: AsyncSession, rows: list[dict[str, Any]]) -> dict[tuple[int, int], date]:
    """Latest shift day on or before the branch «today» per `(company_id, staff_id)` of the given staff rows.

    Only for the rows asked about (a personal role's own), one grouped query. Rows without any past shift are absent.
    """
    ids = sorted({int(row['id']) for row in rows})
    if not ids:
        return {}
    found = await db.execute(
        select(StaffSchedule.company_id, StaffSchedule.staff_id, func.max(StaffSchedule.date))
        .where(StaffSchedule.staff_id.in_(ids), StaffSchedule.date <= factual_branch_date())
        .group_by(StaffSchedule.company_id, StaffSchedule.staff_id)
    )
    return {(int(company_id), int(staff_id)): day for company_id, staff_id, day in found.all()}


async def staff_ids_for_levels(
    db: AsyncSession,
    end: date,
    company_id: Optional[int],
    allowed_company_ids: Optional[list[int]],
    position_ids: frozenset[int],
) -> tuple[frozenset[int], list[str]]:
    """The people an Overview role filter stands for, and the titles of the roles that matched.

    Members are the staff of the request's branch scope (`company_id` / `allowed_company_ids`, resolved like the
    Overview's own) that are people, not portal mirror rows, waitlist or administrator placeholders, whose position
    id as of the period `end` (`_staff_positions_for_period`) is in `position_ids` and whose position title reads as
    a barber level or as the administrator position (`LEVEL_KINDS`). Fired people are members too, when they resolve
    into the set: their visits in the period are real. A person without a monthly snapshot falls back to the current
    `staff.position_id`.

    The result is resolved once for the selected period and then stands for the SAME people in every window of the
    request, including the comparison baseline: the deltas compare this group with itself, not with whoever held
    the level a month earlier. Nobody matching gives an empty set, which callers must treat as a filter that matches
    no rows (zeros), never as no filter.
    """
    scope_ids = await _appointment_company_ids(db, company_id, None, allowed_company_ids)
    if not scope_ids:
        return frozenset(), []
    rows = (
        await db.execute(
            select(Staff.id, Staff.name).where(Staff.company_id.in_(scope_ids), counts_as_staff()).order_by(Staff.id)
        )
    ).all()
    people = [
        int(row.id) for row in rows
        if not is_service_staff_name(row.name)
    ]
    positions = await _staff_positions_for_period(db, people, end)
    members: set[int] = set()
    titles: dict[str, str] = {}
    for staff_id in people:
        position_id, title = positions[staff_id]
        if position_id not in position_ids or normalize_staff_category(title) not in LEVEL_KINDS:
            continue
        members.add(staff_id)
        titles.setdefault(level_key(title) or str(title), str(title))
    return frozenset(members), sorted(titles.values())


async def level_group_staff_count(
    db: AsyncSession,
    members: Collection[int],
    start: date,
    end: date,
    company_id: Optional[int],
    allowed_company_ids: Optional[list[int]],
    factual_at: Optional[datetime],
) -> int:
    """People an Overview level group's numbers are about: members still working or with a completed visit.

    A fired member without a completed visit (the Overview's own definition, `appt_revenue_filters`) contributes
    nothing to the figures, so he is not counted. One query for the whole group.
    """
    if not members:
        return 0
    completed_visit = exists().where(
        Appointment.staff_id == Staff.id,
        appt_revenue_filters(
            start, end, company_id, None, allowed_company_ids=allowed_company_ids, factual_at=factual_at
        ),
    )
    count = await db.scalar(
        select(func.count()).select_from(Staff).where(
            Staff.id.in_(sorted(members)), or_(Staff.fired == 0, completed_visit)
        )
    )
    return int(count or 0)


async def _staff_label_categories(
    db: AsyncSession,
    rows: list[Any],
    start: Optional[date],
    end: Optional[date],
) -> dict[tuple[int, int], str]:
    """`administrator` / `barber` / `mixed` for the selector label, keyed by `(company, staff)`.

    The period answer comes from the same monthly roles the Overview uses to pick administrator mode
    (`staff_role_periods_by_company`), in one batched call; without a period it is the position alone.
    """
    if start is None or end is None:
        return {
            (int(row.company_id), int(row.id)): normalize_staff_category(row.position) or 'barber'
            for row in rows
        }
    positions: dict[int, dict[int, Optional[str]]] = defaultdict(dict)
    for row in rows:
        positions[int(row.company_id)][int(row.id)] = row.position
    if not positions:
        return {}
    resolved = await staff_role_periods_by_company(db, start, end, positions)
    return {
        (company_id, staff_id): (
            'mixed' if admin_periods and master_periods else 'administrator' if admin_periods else 'barber'
        )
        for company_id, by_staff in resolved.items()
        for staff_id, (admin_periods, master_periods) in by_staff.items()
    }


async def _branch_manual_facts(
    db: AsyncSession,
    start: date,
    end: date,
    branch_ids: list[int],
    factual_at: datetime,
) -> tuple[dict[int, dict[int, list[tuple[date, date]]]], dict[int, float], dict[int, float]]:
    """Administrator role periods of the branches and, by branch, the manual reviews and OPZ top-ups they carry."""
    role_periods_by_company = await administrator_role_periods_by_company(db, start, end, branch_ids)
    legacy_manual_months = countable_manual_months(start, end, factual_at)
    reviews_by_company = await manual_fact_values_for_role_periods(
        db,
        role_periods_by_company,
        REVIEWS_QTY_CODE,
        start,
        end,
        legacy_manual_months,
    )
    manual_opz_by_company = await manual_fact_values_for_role_periods(
        db,
        role_periods_by_company,
        OPZ_QTY_CODE,
        start,
        end,
        legacy_manual_months,
    )
    return role_periods_by_company, reviews_by_company, manual_opz_by_company


def _apply_branch_manual_facts(
    fact: dict[str, float],
    reviews_by_company: dict[int, float],
    manual_opz_by_company: dict[int, float],
    branch_id: int,
) -> None:
    """Add a branch's manual values to a fact row whose components are known: the OPZ top-up re-derives `opz_pct`."""
    fact[REVIEWS_QTY_CODE] = reviews_by_company.get(branch_id, 0.0)
    apply_manual_opz(fact, manual_opz_by_company.get(branch_id, 0.0))


async def _schedule_diagnostics(
    db: AsyncSession,
    start: date,
    end: date,
    branches: list[dict[str, Any]],
    role_periods_by_company: dict[int, dict[int, list[tuple[date, date]]]],
    factual_at: datetime,
) -> list[dict[str, Any]]:
    """Schedule-coverage warnings of the branches that had an administrator in the period, in branch order."""
    diagnostics: list[dict[str, Any]] = []
    for branch in branches:
        branch_id = int(branch['id'])
        admin_periods = _merge_date_periods([
            period
            for periods in role_periods_by_company.get(branch_id, {}).values()
            for period in periods
        ])
        if not admin_periods:
            continue
        schedule_diagnostic = await _staff_schedule_coverage_diagnostic(
            db,
            start,
            end,
            branch_id,
            branch['title'],
            factual_at=factual_at,
            periods=admin_periods,
        )
        if schedule_diagnostic is not None:
            diagnostics.append(schedule_diagnostic)
    return diagnostics


async def _branch_row_and_diagnostics(
    db: AsyncSession,
    start: date,
    end: date,
    branch: dict[str, Any],
    groups: list[dict[str, Any]],
    branch_opz_events: list[OpzEvent],
    branch_plan: dict[str, float],
    factual_at: datetime,
    catalog: MetricCatalog,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Whole-branch plan/fact row plus the branch-wide diagnostics of a single-branch view."""
    branch_id = int(branch['id'])
    branch_fact = await _fact_metric_components(
        db,
        start,
        end,
        branch_id,
        opz_override=float(len(branch_opz_events)),
        factual_at=factual_at,
    )
    role_periods_by_company, reviews_by_company, manual_opz_by_company = await _branch_manual_facts(
        db, start, end, [branch_id], factual_at
    )
    _apply_branch_manual_facts(branch_fact, reviews_by_company, manual_opz_by_company, branch_id)
    parent_group = {
        'company_id': branch_id,
        'title': branch['title'],
        'scope': 'branch',
        'metrics': metric_cells(branch_plan, branch_fact, catalog.metrics),
    }
    diagnostics = client_fact_diagnostics(branch_id, groups) + await _schedule_diagnostics(
        db, start, end, [branch], role_periods_by_company, factual_at
    )
    return parent_group, diagnostics


async def _filter_groups_by_level(
    db: AsyncSession,
    groups: list[dict[str, Any]],
    end: date,
    position_ids: frozenset[int],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Keep the rows whose role (position id as of the period end) is in `position_ids`.

    A barber row matches by the id alone; an administrator row only when its position also reads as the administrator
    position, so a barber level never pulls in a person the plan merely counts as an administrator. Rows of unknown
    category carry no role and never match. Returns the kept rows and the `level_filter` echo: the requested ids, the
    distinct role titles of the rows that matched and whether administrators are among them.
    """
    candidates = [
        group for group in groups
        if group.get('staff_id') is not None and group.get('category') in LEVEL_KINDS
    ]
    positions = await _staff_positions_for_period(db, [int(group['staff_id']) for group in candidates], end)

    def matches(group: dict[str, Any]) -> bool:
        position_id, title = positions[int(group['staff_id'])]
        if position_id not in position_ids:
            return False
        return group['category'] == 'barber' or normalize_staff_category(title) == 'administrator'

    kept = [group for group in candidates if matches(group)]
    titles = {}
    for group in kept:
        title = positions[int(group['staff_id'])][1]
        titles.setdefault(level_key(title), title)
    return kept, {
        'position_ids': sorted(position_ids),
        'titles': sorted(title for title in titles.values() if title),
        'includes_administrators': any(group['category'] == 'administrator' for group in kept),
    }


def staff_filter_echo(staff_ids: Collection[int]) -> dict[str, Any]:
    """`staff_filter` of a response about a chosen group of people, so the page can title the view."""
    return {'staff_ids': sorted(staff_ids), 'staff_count': len(staff_ids)}


async def _staff_without_rows(
    db: AsyncSession, chosen_ids: Collection[int], groups: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Chosen people the Plan/fact has no row for: no plan and no visits in the period (`is_visible_staff_row`).

    Without them named, a chosen barber on leave silently vanished from the table under «3 selected».
    """
    shown = {group.get('staff_id') for group in groups}
    missing = sorted(set(chosen_ids) - shown)
    if not missing:
        return []
    rows = (await db.execute(
        select(Staff.id, Staff.name, Staff.fired)
        .where(Staff.id.in_(missing))
        .order_by(Staff.name.asc(), Staff.id.asc())
    )).all()
    return [{'staff_id': int(row.id), 'name': row.name, 'fired': bool(row.fired)} for row in rows]


def _plan_fact_empty(
    *,
    start: date,
    end: date,
    plan_start: date,
    plan_end: date,
    catalog: MetricCatalog,
    selected_staff: dict[str, Any] | None,
    staff_group: Optional[frozenset[int]],
    staff_position_ids: Optional[frozenset[int]],
    for_ratings: bool,
) -> dict[str, Any]:
    """The answer about one branch the scope does not hold (unknown, left the tenant, or not the staff member's)."""
    empty = {
        **plan_fact_period_keys(start, end, plan_start, plan_end),
        'view_scope': 'staff',
        'selected_staff': selected_staff,
        'selected_staff_plan': None,
        **plan_fact_metric_keys(catalog),
        'plan_rules': None,
        'diagnostics': [],
        'goods_kpi_execution': goods_kpi_execution_payload([], catalog),
        'groups': [],
    }
    if staff_position_ids is not None:
        empty['level_filter'] = {
            'position_ids': sorted(staff_position_ids), 'titles': [], 'includes_administrators': False,
        }
    if staff_group is not None:
        empty['staff_filter'] = staff_filter_echo(staff_group)
    if for_ratings:
        empty['staff_leaderboards'] = staff_leaderboards_payload([])
    return empty


async def _plan_fact_single_branch(
    db: AsyncSession,
    *,
    start: date,
    end: date,
    plan_start: date,
    plan_end: date,
    branch: dict[str, Any],
    branch_plan: dict[str, float],
    catalog: MetricCatalog,
    staff_id: Optional[int],
    staff_group: Optional[frozenset[int]],
    staff_position_ids: Optional[frozenset[int]],
    staff_view: bool,
    selected_staff: dict[str, Any] | None,
    for_ratings: bool,
    include_branch_row: bool,
    factual_at: datetime,
) -> dict[str, Any]:
    """The staff rows of one branch, with the branch's own row and diagnostics where the view and role allow."""
    branch_id = int(branch['id'])
    branch_opz_events = await fetch_opz_events(
        db, start, end, branch_id, factual_at=factual_at
    )
    groups = await _staff_plan_groups_for_branch(
        db,
        start,
        end,
        plan_start,
        plan_end,
        branch_id,
        staff_id,
        include_all_staff=for_ratings,
        company_title=branch['title'],
        opz_events=branch_opz_events,
        factual_at=factual_at,
    )
    level_filter = None
    if staff_position_ids is not None:
        groups, level_filter = await _filter_groups_by_level(db, groups, end, staff_position_ids)
    elif staff_group is not None:
        groups = [group for group in groups if group.get('staff_id') in staff_group]
    selected_staff_plan = selected_staff_plan_payload(selected_staff, groups, catalog)
    parent_group = None
    diagnostics: list[dict[str, Any]] = []
    if include_branch_row and not staff_view:
        parent_group, diagnostics = await _branch_row_and_diagnostics(
            db,
            start,
            end,
            branch,
            groups,
            branch_opz_events,
            branch_plan,
            factual_at,
            catalog,
        )
    extra_revenue_result = (
        await _extra_service_revenue_by_staff(db, start, end, [branch_id], factual_at) if for_ratings else None
    )

    payload = {
        **plan_fact_period_keys(start, end, plan_start, plan_end),
        'view_scope': 'staff',
        'branch': branch,
        'selected_staff': selected_staff,
        'selected_staff_plan': selected_staff_plan,
        **({'parent_group': parent_group} if parent_group is not None else {}),
        **plan_fact_metric_keys(catalog),
        # Not money, so personal roles keep it even without the branch row; the ratings report never reads it.
        'plan_rules': (
            None if for_ratings else await _plan_rules_for_branch(db, plan_start, plan_end, branch_id)
        ),
        'diagnostics': diagnostics,
        'goods_kpi_execution': goods_kpi_execution_payload(groups, catalog),
        'groups': groups,
    }
    if level_filter is not None:
        payload['level_filter'] = level_filter
    if staff_group is not None:
        payload['staff_filter'] = staff_filter_echo(staff_group)
    chosen_ids = staff_group if staff_group is not None else ([staff_id] if selected_staff is not None else [])
    if chosen_ids and not for_ratings:
        if without_rows := await _staff_without_rows(db, chosen_ids, groups):
            payload['staff_without_rows'] = without_rows
    if for_ratings:
        payload['staff_leaderboards'] = staff_leaderboards_payload(
            groups,
            extra_revenue_by_staff=extra_revenue_result or {},
            extra_revenue_available=extra_revenue_result is not None,
            branch_groups=[parent_group] if parent_group is not None and staff_id is None else [],
        )
    return payload


async def _plan_fact_network(
    db: AsyncSession,
    *,
    start: date,
    end: date,
    plan_start: date,
    plan_end: date,
    branches: list[dict[str, Any]],
    plans_by_company: dict[int, dict[str, float]],
    catalog: MetricCatalog,
    staff_group: Optional[frozenset[int]],
    staff_position_ids: Optional[frozenset[int]],
    staff_view: bool,
    for_ratings: bool,
    factual_at: datetime,
) -> dict[str, Any]:
    """The network row and every branch's row, or (a level or staff view) the staff rows of all branches."""
    level_view = staff_position_ids is not None
    company_ids = [int(branch['id']) for branch in branches]
    facts_by_company: dict[int, dict[str, float]] = {}
    opz_events_by_company: dict[int, list[OpzEvent]] = {}
    staff_groups_by_company: dict[int, list[dict[str, Any]]] = {}
    await company_timezone_names(db, company_ids)
    # A group only has rows in the branches its members work in; the others would be computed to be thrown away.
    staff_company_ids = company_ids
    if staff_group:
        member_branches = set((await db.execute(
            select(Staff.company_id).where(Staff.id.in_(sorted(staff_group))).distinct()
        )).scalars().all())
        staff_company_ids = [branch_id for branch_id in company_ids if branch_id in member_branches]
    for branch_id in staff_company_ids:
        opz_events_by_company[branch_id] = await fetch_opz_events(
            db, start, end, branch_id, factual_at=factual_at
        )
        if not staff_view:
            facts_by_company[branch_id] = await _fact_metric_components(
                db,
                start,
                end,
                branch_id,
                opz_override=float(len(opz_events_by_company[branch_id])),
                factual_at=factual_at,
            )
    # The level and staff views return staff rows only: branch facts and the administrator diagnostics are never shown.
    role_periods_by_company: dict[int, dict[int, list[tuple[date, date]]]] = {}
    review_facts_by_company: dict[int, float] = {}
    manual_opz_by_company: dict[int, float] = {}
    if not staff_view:
        role_periods_by_company, review_facts_by_company, manual_opz_by_company = await _branch_manual_facts(
            db, start, end, company_ids, factual_at
        )
    for branch_id in staff_company_ids:
        if not staff_view:
            _apply_branch_manual_facts(
                facts_by_company[branch_id], review_facts_by_company, manual_opz_by_company, branch_id
            )
        staff_groups_by_company[branch_id] = await _staff_plan_groups_for_branch(
            db,
            start,
            end,
            plan_start,
            plan_end,
            branch_id,
            None,
            include_all_staff=for_ratings,
            company_title=next(
                (branch['title'] for branch in branches if int(branch['id']) == branch_id),
                None,
            ),
            opz_events=opz_events_by_company[branch_id],
            factual_at=factual_at,
        )

    groups: list[dict[str, Any]] = []
    if company_ids and not staff_view:
        network_plan = sum_metric_components(
            [plans_by_company.get(branch_id, {}) for branch_id in company_ids], catalog
        )
        # The network row is the sum of the branch rows, including the two average-check
        # components: the numerator is a sum of payment amounts, and the denominator counts
        # distinct appointment ids, each of which belongs to exactly one branch. Both are
        # additive, so recomputing them over the whole scope re-runs the heaviest query in
        # the report to land on the number the sum already holds. (`unique_clients` would
        # not be additive, which is why it is not one of these two and is not read here.)
        network_fact = sum_metric_components(
            [facts_by_company.get(branch_id, {}) for branch_id in company_ids], catalog
        )
        network_fact = derive_metric_values(
            network_fact,
            include_zero_derived=True,
            prefer_explicit=False,
        )
        groups.append({
            'company_id': None,
            'title': 'Сеть',
            'scope': 'network',
            'metrics': metric_cells(network_plan, network_fact, catalog.metrics),
        })

    for branch in ([] if staff_view else branches):
        branch_id = int(branch['id'])
        groups.append({
            'company_id': branch_id,
            'title': branch['title'],
            'scope': 'branch',
            'metrics': metric_cells(
                plans_by_company.get(branch_id, {}),
                facts_by_company.get(branch_id, {}),
                catalog.metrics,
            ),
        })

    all_staff_groups = [
        group
        for branch_id in staff_company_ids
        for group in staff_groups_by_company.get(branch_id, [])
    ]
    level_filter = None
    if level_view:
        all_staff_groups, level_filter = await _filter_groups_by_level(db, all_staff_groups, end, staff_position_ids)
        groups = all_staff_groups
    elif staff_group is not None:
        all_staff_groups = [group for group in all_staff_groups if group.get('staff_id') in staff_group]
        groups = all_staff_groups
    extra_revenue_result = (
        await _extra_service_revenue_by_staff(db, start, end, staff_company_ids, factual_at) if for_ratings else None
    )
    diagnostics = await _schedule_diagnostics(db, start, end, branches, role_periods_by_company, factual_at)

    payload = {
        **plan_fact_period_keys(start, end, plan_start, plan_end),
        'view_scope': 'staff' if staff_view else 'branch',
        **plan_fact_metric_keys(catalog),
        'diagnostics': diagnostics,
        'goods_kpi_execution': goods_kpi_execution_payload(all_staff_groups, catalog),
        'groups': groups,
    }
    if staff_view:
        payload['plan_rules'] = None
    if level_view:
        payload['level_filter'] = level_filter
    if staff_group is not None:
        payload['staff_filter'] = staff_filter_echo(staff_group)
        if not for_ratings and (without_rows := await _staff_without_rows(db, staff_group, groups)):
            payload['staff_without_rows'] = without_rows
    if for_ratings:
        payload['staff_leaderboards'] = staff_leaderboards_payload(
            all_staff_groups,
            extra_revenue_by_staff=extra_revenue_result or {},
            extra_revenue_available=extra_revenue_result is not None,
            branch_groups=[group for group in groups if group.get('scope') == 'branch'],
        )
    return payload


async def fetch_plan_fact(
    db: AsyncSession,
    start: date,
    end: date,
    company_id: Optional[int] = None,
    staff_id: Optional[StaffSelection] = None,
    allowed_company_ids: Optional[list[int]] = None,
    force_allowed: bool = False,
    for_ratings: bool = False,
    include_branch_row: bool = True,
    factual_at: Optional[datetime] = None,
    staff_position_ids: Optional[frozenset[int]] = None,
) -> dict[str, Any]:
    """Plan/fact payload.

    `for_ratings` is the ratings report's mode: every staff row of the branch (not just the selected
    one), the extra-service revenue per staff, and `staff_leaderboards`, which the SPA never reads.

    `include_branch_row=False` withholds the single-branch view's `parent_group` and diagnostics (whole-branch
    totals) from a staff-clamped personal role; only that role's own rows remain.

    `staff_position_ids` narrows the staff rows to barbers whose level (position id as of the period end, see
    `_staff_positions_for_period`) is in the set. A selected `staff_id` wins and the filter is ignored. Whole-branch
    totals would sit above a filtered list and mislead, so the branch row and diagnostics are omitted; the network
    view then lists the staff rows of every branch (`view_scope == 'staff'`) instead of network and branch rows.
    The payload echoes the active filter as `level_filter`.

    A `staff_id` that is a group of people (`frozenset`, see `StaffSelection`) is the same kind of view as the level
    filter, over exactly those people whatever their category: staff rows only, no branch row or diagnostics, and
    `plan_rules` only where one branch is shown. It wins over `staff_position_ids` and is echoed as `staff_filter`.

    Chosen people (the group, or the one selected `staff_id`) the period has no row for are named in
    `staff_without_rows`; the key is present only when there are any.
    """
    factual_at = factual_at or factual_now()
    staff_group = staff_id if isinstance(staff_id, frozenset) else None
    if staff_group is not None:
        staff_id = None
    if staff_id is not None or staff_group is not None:
        staff_position_ids = None
    staff_view = staff_position_ids is not None or staff_group is not None
    branches = await fetch_branches(db, allowed_company_ids, force_allowed=force_allowed)
    # A branch that left the tenant contributes neither plan nor fact, so its row could only
    # ever read "0 of nothing" under the network total. A branch that has not opened yet is
    # left alone: its zeroes are the tenant's own history and tests pin that shape.
    branches = await branches_not_yet_left(db, branches, start)
    selected_staff: dict[str, Any] | None = None
    if staff_id is not None:
        staff_rows = await fetch_staff(
            db,
            allowed_company_ids=allowed_company_ids,
            force_allowed=force_allowed,
            include_staff_ids=[staff_id],
            staff_id=staff_id,
        )
        selected_staff = staff_rows[0] if staff_rows else None
        if selected_staff is not None:
            if company_id is None:
                company_id = int(selected_staff['company_id'])
            elif int(selected_staff['company_id']) != company_id:
                selected_staff = None
        if selected_staff is None and company_id is None:
            company_id = -1

    if company_id is not None:
        branches = [branch for branch in branches if branch['id'] == company_id]

    company_ids = [int(branch['id']) for branch in branches]
    plan_start, plan_end = await resolve_plan_period(db, start, end, company_ids)
    # Columns, facts and totals follow the request's range; the plan side builds its own catalog from the plan's month.
    catalog = await metric_catalog(db, company_ids, start, end)
    plans_by_company = await _plan_metric_components_by_company(db, plan_start, plan_end, company_ids)

    if company_id is None:
        return await _plan_fact_network(
            db,
            start=start,
            end=end,
            plan_start=plan_start,
            plan_end=plan_end,
            branches=branches,
            plans_by_company=plans_by_company,
            catalog=catalog,
            staff_group=staff_group,
            staff_position_ids=staff_position_ids,
            staff_view=staff_view,
            for_ratings=for_ratings,
            factual_at=factual_at,
        )
    if not company_ids:
        return _plan_fact_empty(
            start=start,
            end=end,
            plan_start=plan_start,
            plan_end=plan_end,
            catalog=catalog,
            selected_staff=selected_staff,
            staff_group=staff_group,
            staff_position_ids=staff_position_ids,
            for_ratings=for_ratings,
        )
    return await _plan_fact_single_branch(
        db,
        start=start,
        end=end,
        plan_start=plan_start,
        plan_end=plan_end,
        branch=branches[0],
        branch_plan=plans_by_company.get(company_ids[0], {}),
        catalog=catalog,
        staff_id=staff_id,
        staff_group=staff_group,
        staff_position_ids=staff_position_ids,
        staff_view=staff_view,
        selected_staff=selected_staff,
        for_ratings=for_ratings,
        include_branch_row=include_branch_row,
        factual_at=factual_at,
    )


