"""Aggregated metrics for the product dashboard (JSON for SPA / Chart.js)."""

from __future__ import annotations

import logging
import math
import re
from bisect import bisect_right
from calendar import monthrange
from collections import defaultdict
from collections.abc import Collection
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, Literal, Optional, get_args
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import Date as SQLDate
from sqlalchemy import DateTime as SQLDateTime
from sqlalchemy import (
    Boolean,
    String,
    Time as SQLTime,
    and_,
    case,
    cast,
    delete,
    exists,
    extract,
    false,
    func,
    literal,
    not_,
    or_,
    select,
    tuple_,
    union_all,
)
from sqlalchemy.exc import IntegrityError, ProgrammingError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import aliased
from sqlalchemy.sql.expression import FunctionElement
from sqlalchemy.sql.visitors import InternalTraversal

import yclients_analytics
from clock import utcnow
from config import DEFAULT_BRANCH_TIMEZONE
from models import (
    ADMIN_PLACEHOLDER_STAFF_PREFIX,
    WAITLIST_STAFF_NAME,
    AccountCatalog,
    Appointment,
    Company,
    FinancialTransaction,
    GoodCatalog,
    GoodCategoryCatalog,
    GoodTransaction,
    ManualFactMetric,
    PlanBranchSetting,
    PlanMetric,
    PlanStaffInput,
    PortalBranch,
    PortalUser,
    PORTAL_MIRROR_POSITIONS,
    ServiceCatalog,
    ServiceLabel,
    Staff,
    StaffPositionMonth,
    StaffSchedule,
    SyncSourceState,
    Transaction,
    is_service_staff_name,
)
from auth_hierarchy import PLATFORM_ADMIN_ROLE
from portal_audit import log_portal_audit
from plan_config import (
    ADMIN_METRIC_CODES,
    OPZ_QTY_CODE,
    PLAN_FACT_METRICS,
    RAW_PLAN_FACT_CODES,
    REVIEWS_QTY_CODE,
    STAFF_CATEGORY_LABELS,
    STAFF_CATEGORY_METRIC_CODES,
    metric_scope_for_category,
    is_visible_staff_plan,
    metrics_for_category,
    normalize_plan_text,
    normalize_staff_category,
)
from sync_control import PERSONAL_ACCOUNT_SOURCE, STAFF_SCHEDULE_SOURCE

logger = logging.getLogger('yclients.dashboard')

GOODS_SALE_TYPE_ID = 1
SERVICE_SOLD_ITEM_TYPE = 'service'
GOODS_SOLD_ITEM_TYPE = 'goods_transaction'
PLAN_SETTINGS_SOURCE = 'dashboard_plan_settings'
GOODS_KPI_CODES = ('wax_qty', 'camouflage_qty', 'face_care_qty', 'head_care_qty')
COMPLETED_ATTENDANCE = 1
# Months asked per query of `_fired_staff_active_months`: every month binds its own dates and branch ids, and one
# query for a window of the whole allowed calendar (2000-2099) would exceed the driver's limit on parameters.
FIRED_STAFF_MONTHS_PER_QUERY = 100
# Ids bound into the OPZ visits read; asyncpg allows 32767 parameters per statement.
OPZ_SURVIVOR_ID_LIMIT = 20000
# Same ceiling as the Yandex Pay amount (`payment_methods.MAX_AMOUNT`): an unbounded typed value overflows to inf
# downstream (OPZ percent, plan revenue) and inf cannot be serialized.
MAX_INPUT_VALUE = 1e9
# Facts start in 2018; the bounds keep one request from sweeping thousands of empty months (and keep the
# half-open window arithmetic far from the ends of the calendar).
MIN_REPORT_DATE = date(2000, 1, 1)
MAX_REPORT_DATE = date(2099, 12, 31)
PERSONAL_ACCOUNT_TYPES = ('client_account', 'personal_account', 'account_replenishment')
PERSONAL_ACCOUNT_EXPENSE_MARKERS = ('пополн', 'личн', 'депозит')
NON_CASH_ACCOUNT_MARKERS = ('бонус', 'скид', 'лояльн', 'сертификат')
NON_COSMETICS_GOODS_MARKERS = ('сертификат', 'абонемент', 'налог')

WAX_TITLE_PARTS = ('воск',)
CAMOUFLAGE_TITLE_PARTS = ('камуфляж',)
FACE_CARE_TITLE_PARTS = (
    'spa volcano',
    'спа volcano',
    'black mask',
    'спа для лица',
    'для лица',
    'уход за кожей лица',
    'уход за бородой и кожей лица',
    'кожей лица',
)
HEAD_CARE_TITLE_PARTS = (
    'пилинг',
    'компл. мойка',
    'комплексное мытье головы',
    'комплексное мытьё головы',
    'мытье головы',
    'мытьё головы',
    'уход за гол',
    'уход за кожей головы',
    'кожей головы',
)

BRANCH_SETTING_FIELDS = (
    'wax_pct',
    'head_care_pct',
    'face_care_pct',
    'camouflage_pct',
    'cosmo_pct',
    'opz_pct',
    'cosmo_price',
)
PERCENT_SETTING_FIELDS = (
    'wax_pct',
    'head_care_pct',
    'face_care_pct',
    'camouflage_pct',
    'cosmo_pct',
    'opz_pct',
)
PLAN_RULE_METRIC_CODES = {
    'wax_pct': 'wax_qty',
    'head_care_pct': 'head_care_qty',
    'face_care_pct': 'face_care_qty',
    'camouflage_pct': 'camouflage_qty',
    'cosmo_pct': 'cosmo_qty',
    'opz_pct': 'opz_qty',
}
STAFF_INPUT_FIELDS = (
    'clients',
    'avg_check_total',
    'reviews_qty',
    'cosmo_qty',
    'extra_services_qty',
    'extra_services_pct',
)


# Overview period presets, and how far back each one reaches for its baseline. The
# presets all run "since the start of X until today", so stepping back by one of their
# own units lands on the same stretch of the previous X. `week` steps by days instead,
# which is what keeps the weekdays lined up.
OverviewPeriodPreset = Literal['today', 'week', 'month', 'quarter', 'year']
PRESET_MONTHS_BACK = {'today': 1, 'month': 1, 'quarter': 3, 'year': 12}
if set(get_args(OverviewPeriodPreset)) != {*PRESET_MONTHS_BACK, 'week'}:
    raise RuntimeError('OverviewPeriodPreset and PRESET_MONTHS_BACK disagree')


def shift_months_back(day: date, months: int) -> date:
    """Same day of month `months` earlier, clamped to the target month's last day."""
    index = day.year * 12 + day.month - 1 - months
    year, month_index = divmod(index, 12)
    month = month_index + 1
    return date(year, month, min(day.day, monthrange(year, month)[1]))


class PeriodOutOfRangeError(ValueError):
    """A window at the very start of the calendar has no earlier window to be measured against."""


@dataclass(frozen=True)
class DateRange:
    start: date
    end: date

    @property
    def days(self) -> int:
        return (self.end - self.start).days + 1

    def _preceding_window(self) -> DateRange:
        prev_end = self.start - timedelta(days=1)
        return DateRange(start=prev_end - timedelta(days=self.days - 1), end=prev_end)

    def previous_period(self, preset: Optional[str] = None) -> DateRange:
        """The window this one is measured against.

        A month-to-date is measured against the same dates a month earlier, a quarter
        against the same stretch of the previous quarter, a year against the previous
        year, and a week against the same weekdays seven days back. Stepping back by the
        window's length instead would put 1-5 September against 27-31 August — the end of
        the month, its busiest days, and a different mix of weekdays. `today` follows the
        month rather than the weekday: the same date one month back, which is what the
        month-over-month reading of the rest of the page compares against.

        Without a preset the window keeps the plain range of equal length immediately
        before it. Guessing month-to-date from the dates alone would put the reports page
        at odds with itself: its compare field is pre-filled by `defaultComparePeriod`,
        which steps back by days, and the two would then render different deltas for the
        same metric on the same screen.

        The baseline never overlaps the period it measures. A preset that does not match
        the window it arrived with (only reachable by calling the API directly) would
        otherwise compare the period against itself.

        Raises:
            PeriodOutOfRangeError: the baseline would start before year 1; the API answers 400.
        """
        try:
            previous = self._shifted_period(preset)
            return previous if previous.end < self.start else self._preceding_window()
        except (OverflowError, ValueError) as exc:
            raise PeriodOutOfRangeError('the period has no previous period to compare with') from exc

    def _shifted_period(self, preset: Optional[str]) -> DateRange:
        if preset == 'week':
            week = timedelta(days=7)
            return DateRange(start=self.start - week, end=self.end - week)
        months = PRESET_MONTHS_BACK.get(preset or '')
        if months is None:
            return self._preceding_window()
        start = shift_months_back(self.start, months)
        end = shift_months_back(self.end, months)
        # A window covering whole months must land on whole months. Carrying the day
        # number alone would measure February against 1-28 January and report the three
        # dropped days as growth.
        if self.start.day == 1 and self.end.day == monthrange(self.end.year, self.end.month)[1]:
            end = end.replace(day=monthrange(end.year, end.month)[1])
        return DateRange(start=start, end=end)


@dataclass(frozen=True)
class AdminAssignmentEvent:
    event_id: int
    event_date: date
    event_moment: Any
    created_user_id: Optional[int]


@dataclass(frozen=True)
class OpzEvent:
    event_id: int
    company_id: int
    client_id: int
    create_date: datetime
    event_date: date
    appointment_date: date
    last_visit_date: date
    barber_staff_id: Optional[int]
    created_user_id: Optional[int]
    # The anchor visit is the client's first in the branch (`_first_visit_days`).
    first_visit: bool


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
        filters.append(_appointment_factual_at_condition(factual_at))
    if staff_id is not None:
        filters.append(_staff_match(Appointment.staff_id, staff_id))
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


# A staff filter is one person (`int`) or a group of people (`frozenset[int]`, see `staff_ids_for_levels`). Every
# `staff_id` parameter annotated `Optional[StaffSelection]` takes either, so it must never be passed to `int()` or
# compared with `==`: use `_staff_match` (SQL) / `_staff_in` (rows in memory). `is not None` still means "a staff
# filter is active", and an EMPTY group is a filter that matches nobody, never "no filter". The administrator
# paths keep `Optional[int]`: a group never reaches them (`_administrator_service_scope` answers "not an
# administrator" for a group). Plan/fact and the reports take a group too (several chosen people).
StaffSelection = int | frozenset[int]


def _staff_match(column, selection: StaffSelection):
    """`column` is the selected person, or one of the selected group (nobody for an empty group)."""
    if isinstance(selection, frozenset):
        return column.in_(sorted(selection)) if selection else false()
    return column == selection


def _staff_in(selection: StaffSelection, staff_id: Any) -> bool:
    """Python mirror of `_staff_match` for rows already in memory."""
    if isinstance(selection, frozenset):
        return staff_id in selection
    return staff_id == selection


def _business_staff_id_condition(staff_id_column):
    staff_alias = aliased(Staff)
    staff_name_raw = func.trim(func.coalesce(staff_alias.name, ''))
    staff_name = func.lower(staff_name_raw)
    non_business_staff = exists(
        select(1).where(
            staff_alias.id == staff_id_column,
            or_(
                staff_name == WAITLIST_STAFF_NAME,
                staff_name_raw == 'Лист ожидания',
                staff_name.like(f'{ADMIN_PLACEHOLDER_STAFF_PREFIX}%'),
                staff_name_raw.like('Администратор%'),
            ),
        )
    )
    return or_(staff_id_column.is_(None), ~non_business_staff)


def business_appointment_condition():
    return _business_staff_id_condition(Appointment.staff_id)


def _financial_appointment_direct_condition():
    """Direct branch of financial_appointment_match_condition(): the payment's
    record_id is the appointment's own external (YClients) id.

    A plain equality on two columns each side, unlike the OR'd condition below, so
    PostgreSQL can hash- or merge-join on it instead of falling back to a nested loop.
    Split out so callers that need a hash-joinable UNION ALL of the two branches (see
    e.g. fetch_top_services) can reuse the exact same conditions the OR is built from,
    instead of re-deriving them and risking drift.
    """
    return and_(
        FinancialTransaction.company_id == Appointment.company_id,
        FinancialTransaction.record_id == Appointment.external_id,
    )


def _financial_appointment_fallback_condition():
    """Fallback branch of financial_appointment_match_condition(): record_id matches
    the appointment's internal id when the appointment has no external id and no other
    appointment in the company claims this record_id as its own external id.

    Mutually exclusive with the direct branch by construction: `external_id IS NULL`
    here rules out every row the direct branch could have matched (which requires
    `external_id` to equal a value `record_id` already holds). That is what makes it
    safe to UNION ALL the two branches — see financial_appointment_match_condition().
    """
    external_candidate = aliased(Appointment)
    has_external_match = exists(
        select(1)
        .where(
            external_candidate.company_id == FinancialTransaction.company_id,
            external_candidate.external_id == FinancialTransaction.record_id,
        )
        .correlate(FinancialTransaction)
    )
    return and_(
        FinancialTransaction.company_id == Appointment.company_id,
        Appointment.external_id.is_(None),
        FinancialTransaction.record_id == Appointment.id,
        ~has_external_match,
    )


def financial_appointment_match_condition():
    """A payment (FinancialTransaction) belongs to an Appointment.

    Two mutually exclusive branches (see _financial_appointment_fallback_condition()):
    matched directly via the appointment's external id, or — only when no appointment
    anywhere in the company claims this record_id as its external id — via the
    appointment's own internal id. The OR across those two different columns defeats
    PostgreSQL's hash/merge join for any caller that joins on this condition directly;
    callers on a hot path instead UNION ALL _financial_appointment_direct_condition()
    with _financial_appointment_fallback_condition(), which are hash-joinable on their
    own and — because the branches never overlap — reproduce exactly the same rows.
    """
    return or_(
        _financial_appointment_direct_condition(),
        _financial_appointment_fallback_condition(),
    )


def _financial_appointment_branches_union(build_select):
    """UNION ALL the two hash-joinable branches of financial_appointment_match_condition().

    `build_select(join_condition)` must return a plain (unaggregated) Select that joins
    Appointment to FinancialTransaction with the given condition and projects whatever
    raw columns the caller's aggregation needs. Called once per branch. Because the two
    branches never match the same (FinancialTransaction, Appointment) pair (see
    _financial_appointment_fallback_condition()), concatenating their rows reproduces
    exactly the row set `.join(Appointment, financial_appointment_match_condition())`
    would have produced — just via two independent hash joins instead of one nested
    loop with a BitmapOr probe per row.

    Only a drop-in for callers that aggregate (SUM/COUNT/MIN/MAX/GROUP BY) the unioned
    rows afterwards, not for callers that need a single joined row per input row (e.g.
    an ORDER BY ... LIMIT 1 pick), and not for OUTER joins (splitting those would
    duplicate the NULL-extended row for every branch that fails to match).

    Three eligible sites are deliberately still on the plain OR join:
    reports_finance.py's _year_over_year_activity_bounds, reports_operations.py's _staff_rows
    and reports_clients.py's _clients_rows.
    They qualify by the rule above, but they sit in report builders outside the set whose
    latency was actually measured, and each conversion carries the same risk as the
    conversions that were done. Converting them is a follow-up with its own before/after, not an
    oversight — tests/test_financial_join_equivalence.py pins the invariant either way.
    """
    return union_all(
        build_select(_financial_appointment_direct_condition()),
        build_select(_financial_appointment_fallback_condition()),
    ).subquery()


def financial_goods_transaction_match_condition():
    external_candidate = aliased(GoodTransaction)
    has_external_match = exists(
        select(1)
        .where(
            external_candidate.company_id == FinancialTransaction.company_id,
            external_candidate.external_id == FinancialTransaction.sold_item_id,
        )
        .correlate(FinancialTransaction)
    )
    return and_(
        FinancialTransaction.company_id == GoodTransaction.company_id,
        or_(
            FinancialTransaction.sold_item_id == GoodTransaction.external_id,
            and_(
                GoodTransaction.external_id.is_(None),
                FinancialTransaction.sold_item_id == GoodTransaction.id,
                ~has_external_match,
            ),
        ),
    )


def _goods_seller_staff_id():
    linked_seller_id = (
        select(GoodTransaction.master_id)
        .where(
            financial_goods_transaction_match_condition(),
            GoodTransaction.type_id == GOODS_SALE_TYPE_ID,
        )
        .correlate(FinancialTransaction)
        .order_by(GoodTransaction.id.asc())
        .limit(1)
        .scalar_subquery()
    )
    return func.coalesce(linked_seller_id, FinancialTransaction.master_id)


def _financial_attributed_staff_id():
    linked_staff_id = (
        select(Appointment.staff_id)
        .where(
            financial_appointment_match_condition(),
            business_appointment_condition(),
        )
        .correlate(FinancialTransaction)
        .order_by(Appointment.id.asc())
        .limit(1)
        .scalar_subquery()
    )
    appointment_staff_id = func.coalesce(FinancialTransaction.master_id, linked_staff_id)
    return case(
        (
            FinancialTransaction.sold_item_type == GOODS_SOLD_ITEM_TYPE,
            _goods_seller_staff_id(),
        ),
        else_=appointment_staff_id,
    )


def _business_financial_master_condition(factual_at: Optional[datetime] = None):
    linked_conditions = [
        financial_appointment_match_condition(),
        business_appointment_condition(),
    ]
    if factual_at is not None:
        linked_conditions.append(_appointment_factual_at_condition(factual_at))
    linked_business_appointment = exists(
        select(1).where(*linked_conditions)
    )
    fallback_condition = or_(
        and_(
            FinancialTransaction.master_id.is_not(None),
            _business_staff_id_condition(FinancialTransaction.master_id),
        ),
        and_(
            FinancialTransaction.master_id.is_(None),
            or_(FinancialTransaction.record_id.is_(None), linked_business_appointment),
        ),
    )
    goods_seller_id = _goods_seller_staff_id()
    return or_(
        and_(
            FinancialTransaction.sold_item_type == GOODS_SOLD_ITEM_TYPE,
            or_(
                and_(
                    goods_seller_id.is_not(None),
                    _business_staff_id_condition(goods_seller_id),
                ),
                and_(goods_seller_id.is_(None), fallback_condition),
            ),
        ),
        and_(
            func.coalesce(FinancialTransaction.sold_item_type, '') != GOODS_SOLD_ITEM_TYPE,
            fallback_condition,
        ),
    )


def _coerce_date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def _company_scope_clause(column, company_id: Optional[int], allowed_company_ids: Optional[list[int]]):
    """Branch filter: one branch and/or the allowed set (`None` — unrestricted, `[]` — nothing allowed).

    A branch outside a given allowed set matches nothing even though the routes already refuse it.
    """
    if company_id is not None and allowed_company_ids is not None:
        return and_(column == company_id, column.in_(allowed_company_ids))
    if company_id is not None:
        return column == company_id
    if allowed_company_ids is not None:
        return column.in_(allowed_company_ids)
    return None


def day_window(column, start: date, end: date):
    """Half-open range on the raw timestamp, replacing `date(column) BETWEEN start AND end`.

    Wrapping the column in `date()` makes the predicate unsargable: no index on that column
    can serve it, so the planner falls back to scanning the branch's whole history and
    discarding almost all of it. The columns this is used on are `timestamp without time
    zone`, so a half-open range selects exactly the same rows — verified across every row
    of the fact tables against 134 boundary dates.
    """
    return (column >= start, column < end + timedelta(days=1))


@dataclass(frozen=True)
class ReportingWindow:
    """Days a branch's facts belong to its tenant. Both bounds are inclusive, both optional.

    `start` trims records that predate the branch opening (test bookings, a previous
    location on the same YClients id). `end` trims a branch that left the tenant: the
    history stays readable, everything after the handover stops counting.
    """

    start: date | None = None
    end: date | None = None

    def covers(self, day: date) -> bool:
        return not (
            (self.start is not None and day < self.start)
            or (self.end is not None and day > self.end)
        )

    def intersect(self, start: date, end: date) -> tuple[date, date] | None:
        """The part of [start, end] this branch reports on, or None when they do not meet."""
        low = max(start, self.start) if self.start is not None else start
        high = min(end, self.end) if self.end is not None else end
        return (low, high) if low <= high else None


def _reporting_day(day_expr):
    """The calendar day of a fact, for comparing against an inclusive window bound.

    Half the call sites pass a `timestamp` column. The lower bound survives that by luck —
    an instant on the opening day is still not before midnight of that day — but the upper
    bound would drop the closing day whole: 31.08 14:30 is greater than 31.08. Normalising
    here rather than at every call site is what keeps a new query from forgetting it.
    """
    return func.date(day_expr) if isinstance(day_expr.type, SQLDateTime) else day_expr


def reporting_window_clause(company_column, day_expr):
    """Drop facts dated outside the branch's configured reporting window.

    Branches without a window keep their full upstream history. The window is per branch,
    so a multi-branch scope still cuts each branch at its own opening and its own departure
    instead of at one date for the whole scope. Both bounds are inclusive days.
    """
    branch = aliased(Company)
    day = _reporting_day(day_expr)
    # NOT EXISTS lets PostgreSQL plan an anti-join against the tiny companies table
    # instead of re-running a scalar subquery for every fact row. A missing bound and a
    # NULL fact date both make the comparison NULL, so the row is kept rather than silently
    # dropped. The IS NOT NULL test is redundant for correctness but is a filter on
    # `companies` alone, so the planner can drop branches without any cutoff before the
    # join and tenants that never configure one probe an empty anti-join.
    return ~exists(
        select(1)
        .select_from(branch)
        .where(
            branch.id == company_column,
            or_(
                branch.reporting_start_date.is_not(None),
                branch.reporting_end_date.is_not(None),
            ),
            or_(
                day < branch.reporting_start_date,
                day > branch.reporting_end_date,
            ),
        )
    )


async def branches_not_yet_left(
    db: AsyncSession,
    branches: list[dict[str, Any]],
    start: date,
) -> list[dict[str, Any]]:
    """Branches the tenant had not yet lost by the start of the period.

    Editors cut on the upper bound only. A month before a branch opened still belongs to
    the tenant, and a value typed there has to stay visible to be corrected — that is what
    the `counted` flag is for. A branch that left is a different case: those months are not
    the tenant's to edit at all, so the branch leaves the editor entirely.
    """
    windows = await fetch_reporting_windows(db, [int(branch['id']) for branch in branches])
    return [
        branch
        for branch in branches
        if (window := windows.get(int(branch['id']))) is None
        or window.end is None
        or window.end >= start
    ]


def branch_window_overlap_clause(company_column, start: date, end: date):
    """Keep rows whose branch belonged to the tenant at some point inside [start, end].

    `reporting_window_clause` asks the question of a fact — is this day inside the window.
    This asks it of the branch itself, which is what the listings need: the employee filter,
    the service catalogue and the plan editors are lists of branches, not of dated facts.
    Passing the same day twice answers "is the branch ours on that day", which is how a
    listing with no period of its own (a catalogue) decides.
    """
    branch = aliased(Company)
    return ~exists(
        select(1)
        .select_from(branch)
        .where(
            branch.id == company_column,
            or_(
                branch.reporting_start_date.is_not(None),
                branch.reporting_end_date.is_not(None),
            ),
            or_(
                branch.reporting_start_date > end,
                branch.reporting_end_date < start,
            ),
        )
    )


async def fetch_reporting_windows(
    db: AsyncSession,
    company_ids: list[int],
) -> dict[int, ReportingWindow]:
    """Configured reporting window per branch, omitting branches without one.

    Cached on the session, which lives for one request: plan/fact asks per branch and
    would otherwise pay a round trip each time for a table of a few rows.
    """
    if not company_ids:
        return {}
    cache: dict[int, ReportingWindow] = db.info.setdefault('reporting_windows', {})
    unknown = [int(company_id) for company_id in company_ids if int(company_id) not in cache]
    if unknown:
        rows = (
            await db.execute(
                select(Company.id, Company.reporting_start_date, Company.reporting_end_date)
                .where(Company.id.in_(unknown))
            )
        ).all()
        found = {
            int(row.id): ReportingWindow(
                start=_coerce_date(row.reporting_start_date) if row.reporting_start_date else None,
                end=_coerce_date(row.reporting_end_date) if row.reporting_end_date else None,
            )
            for row in rows
        }
        # Cache the misses too, so branches without a cutoff stop being re-queried.
        cache.update(
            {company_id: found.get(company_id, ReportingWindow()) for company_id in unknown}
        )
    return {
        int(company_id): cache[int(company_id)]
        for company_id in company_ids
        if cache[int(company_id)] != ReportingWindow()
    }


def factual_now() -> datetime:
    """Wall clock every dashboard surface treats as 'now'."""
    return utcnow()


def factual_branch_date(factual_at: Optional[datetime] = None) -> date:
    """Business day of a naive-UTC moment — branch time, not UTC.

    `factual_now()` is UTC, so taking `.date()` off it moves the business day three hours
    early for Moscow branches: between 00:00 and 03:00 local it still reads as yesterday.
    """
    moment = factual_at if factual_at is not None else factual_now()
    return moment.replace(tzinfo=UTC).astimezone(ZoneInfo(DEFAULT_BRANCH_TIMEZONE)).date()


def _appointment_factual_at_condition(factual_at: datetime):
    factual_date = factual_branch_date(factual_at)
    return or_(
        and_(
            Appointment.datetime.is_not(None),
            Appointment.datetime <= factual_at,
        ),
        and_(
            Appointment.datetime.is_(None),
            Appointment.date <= factual_date,
        ),
    )


def _coerce_time(value: Any) -> time | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.time()
    if isinstance(value, time):
        return value
    text = str(value)
    if 'T' in text:
        text = text.split('T', 1)[1]
    elif ' ' in text:
        text = text.split(' ', 1)[1]
    return time.fromisoformat(text[:8])


def _appt_revenue_filters(
    start: date,
    end: date,
    company_id: Optional[int],
    staff_id: Optional[StaffSelection] = None,
    allowed_company_ids: Optional[list[int]] = None,
    factual_at: Optional[datetime] = None,
):
    """Completed-visit filter; `staff_id` is a person or a group of people (`StaffSelection`)."""
    parts = [
        Appointment.attendance == COMPLETED_ATTENDANCE,
        Appointment.date >= start,
        Appointment.date <= end,
        business_appointment_condition(),
        reporting_window_clause(Appointment.company_id, Appointment.date),
    ]
    scope = _company_scope_clause(Appointment.company_id, company_id, allowed_company_ids)
    if scope is not None:
        parts.append(scope)
    if staff_id is not None:
        parts.append(_staff_match(Appointment.staff_id, staff_id))
    if factual_at is not None:
        parts.append(_appointment_factual_at_condition(factual_at))
    return and_(*parts)


def _goods_revenue_filters(
    start: date,
    end: date,
    company_id: Optional[int],
    staff_id: Optional[StaffSelection] = None,
    allowed_company_ids: Optional[list[int]] = None,
    factual_at: Optional[datetime] = None,
):
    """Goods-sale filter; `staff_id` is a person or a group of people (`StaffSelection`)."""
    parts = [
        GoodTransaction.type_id == GOODS_SALE_TYPE_ID,
        *day_window(GoodTransaction.date, start, end),
        _business_staff_id_condition(GoodTransaction.master_id),
        reporting_window_clause(GoodTransaction.company_id, GoodTransaction.date),
    ]
    scope = _company_scope_clause(GoodTransaction.company_id, company_id, allowed_company_ids)
    if scope is not None:
        parts.append(scope)
    if staff_id is not None:
        parts.append(_staff_match(GoodTransaction.master_id, staff_id))
    if factual_at is not None:
        parts.append(GoodTransaction.date <= factual_at)
    return and_(*parts)


class _TitleContains(FunctionElement):
    """`text` contains the lower-case `marker`, whatever the case of the Cyrillic letters.

    PostgreSQL gets `ILIKE`, but whether it folds Cyrillic depends on the database ctype (musl
    builds of the image may not), so the lower-case and Capitalized spellings the old `LIKE` pair
    matched stay as a floor: the result is never narrower than before. SQLite's `LIKE` only folds
    ASCII, so there the lower-case, Capitalized and UPPER spellings are spelled out. Compiled per
    dialect; the markers are module constants, which is why they are rendered into the SQL text.
    """

    type = Boolean()
    inherit_cache = True
    name = 'title_contains'
    _traverse_internals = FunctionElement._traverse_internals + [('marker', InternalTraversal.dp_string)]

    def __init__(self, text, marker: str):
        self.marker = marker
        super().__init__(text)


def _render_pattern(compiler, text: str) -> str:
    return compiler.render_literal_value(f'%{text}%', String())


@compiles(_TitleContains)
def _compile_title_contains(element, compiler, **kw):
    (text,) = element.clauses
    column = compiler.process(text, **kw)
    marker = element.marker
    return (
        f'({column} ILIKE {_render_pattern(compiler, marker)}'
        f' OR {column} LIKE {_render_pattern(compiler, marker)}'
        f' OR {column} LIKE {_render_pattern(compiler, marker.capitalize())})'
    )


@compiles(_TitleContains, 'sqlite')
def _compile_title_contains_sqlite(element, compiler, **kw):
    (text,) = element.clauses
    column = compiler.process(text, **kw)
    spellings = (element.marker, element.marker.capitalize(), element.marker.upper())
    return '(' + ' OR '.join(f'{column} LIKE {_render_pattern(compiler, spelling)}' for spelling in spellings) + ')'


def _title_contains_marker(column):
    return or_(*[_TitleContains(func.coalesce(column, ''), marker) for marker in NON_COSMETICS_GOODS_MARKERS])


def cosmetics_goods_clause():
    """Keep only cosmetics among goods sales.

    Certificates and passes are sold through the same stock movements as shampoo, so
    they inflate «Космо» while being neither cosmetics nor a barber's product sale.
    They stay in revenue and in the average check — only the cosmetics metrics drop them.
    The catalog carries them in a dedicated category, but it does not cover every sold
    item, so the transaction title is checked as well. Unknown goods count as cosmetics:
    an incomplete catalog must not silently erase a barber's sales.
    """
    non_cosmetics_category = (
        select(1)
        .select_from(GoodCatalog)
        .join(
            GoodCategoryCatalog,
            and_(
                GoodCategoryCatalog.company_id == GoodCatalog.company_id,
                GoodCategoryCatalog.category_id == GoodCatalog.category_id,
            ),
        )
        .where(
            GoodCatalog.company_id == GoodTransaction.company_id,
            GoodCatalog.good_id == GoodTransaction.good_id,
            _title_contains_marker(GoodCategoryCatalog.title),
        )
        .correlate(GoodTransaction)
        .exists()
    )
    return and_(
        ~_title_contains_marker(GoodTransaction.good_title),
        ~non_cosmetics_category,
    )


def _service_paid_filters(
    start: date,
    end: date,
    company_id: Optional[int],
    staff_id: Optional[StaffSelection] = None,
    allowed_company_ids: Optional[list[int]] = None,
    factual_at: Optional[datetime] = None,
):
    """Paid-service filter; `staff_id` is a person or a group of people (`StaffSelection`)."""
    parts = [
        FinancialTransaction.sold_item_type == SERVICE_SOLD_ITEM_TYPE,
        Appointment.attendance == COMPLETED_ATTENDANCE,
        FinancialTransaction.amount > 0,
        *day_window(FinancialTransaction.date, start, end),
        business_appointment_condition(),
        # A service fact belongs to the branch only if both its visit and its payment
        # fall on or after the opening. The visit clause keeps the average-check
        # numerator and denominator on the same side of the cutoff; the payment clause
        # keeps revenue — which is bucketed by payment date — out of years the branch
        # predates. Every path that sums service revenue must apply both.
        reporting_window_clause(Appointment.company_id, Appointment.date),
        reporting_window_clause(FinancialTransaction.company_id, FinancialTransaction.date),
    ]
    scope = _company_scope_clause(Appointment.company_id, company_id, allowed_company_ids)
    if scope is not None:
        parts.append(scope)
    if staff_id is not None:
        parts.append(_staff_match(Appointment.staff_id, staff_id))
    if factual_at is not None:
        parts.extend((
            FinancialTransaction.date <= factual_at,
            _appointment_factual_at_condition(factual_at),
        ))
    return and_(*parts)


def _goods_paid_filters(
    start: date,
    end: date,
    company_id: Optional[int],
    staff_id: Optional[StaffSelection] = None,
    allowed_company_ids: Optional[list[int]] = None,
    factual_at: Optional[datetime] = None,
):
    """Paid-goods filter; `staff_id` is a person or a group of people (`StaffSelection`)."""
    parts = [
        FinancialTransaction.sold_item_type == GOODS_SOLD_ITEM_TYPE,
        FinancialTransaction.amount > 0,
        *day_window(FinancialTransaction.date, start, end),
        _business_financial_master_condition(factual_at),
        reporting_window_clause(FinancialTransaction.company_id, FinancialTransaction.date),
    ]
    scope = _company_scope_clause(FinancialTransaction.company_id, company_id, allowed_company_ids)
    if scope is not None:
        parts.append(scope)
    if staff_id is not None:
        parts.append(_financial_staff_attribution_condition(staff_id))
    if factual_at is not None:
        parts.append(FinancialTransaction.date <= factual_at)
    return and_(*parts)


def _financial_staff_attribution_condition(staff_id: StaffSelection):
    """Use the same deterministic master for filtering and returned rows."""
    return _staff_match(_financial_attributed_staff_id(), staff_id)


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
            _goods_revenue_filters(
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


def _physical_account_condition():
    title = func.coalesce(AccountCatalog.title, '')
    return and_(*[~_TitleContains(title, marker) for marker in NON_CASH_ACCOUNT_MARKERS])


def _personal_account_condition():
    expense_title = func.coalesce(FinancialTransaction.expense_title, '')
    return or_(
        func.coalesce(FinancialTransaction.sold_item_type, '').in_(PERSONAL_ACCOUNT_TYPES),
        *[_TitleContains(expense_title, marker) for marker in PERSONAL_ACCOUNT_EXPENSE_MARKERS],
    )


async def _personal_account_coverage(
    db: AsyncSession, company_ids: list[int]
) -> dict[int, tuple[Optional[date], Optional[date]]]:
    """Synced top-up range per branch.

    Deliberately NOT cached like fetch_reporting_windows/_company_timezone_names: unlike
    those, sync_source_states can change between two calls on the same session (workers
    write it independently of a dashboard request, and tests exercise exactly that by
    mutating it mid-session), so a db.info cache would read a stale coverage verdict
    instead of the current one. A caller that asks for several periods of one request
    (`fetch_summary`) reads it once and passes it on as `covered_ranges`.
    """
    if not company_ids:
        return {}
    return {
        int(row.company_id): (_coerce_date(row.period_start), _coerce_date(row.period_end))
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


def _service_revenue_union(
    dr: DateRange,
    company_id: Optional[int],
    staff_id: Optional[StaffSelection],
    company_ids: Optional[list[int]],
    factual_at: Optional[datetime],
    extra_columns: tuple = (),
):
    """Paid service rows of completed visits, exactly the set the Overview's revenue sums.

    The rows are `_service_paid_filters(...)` + `_physical_account_condition()` — the filters
    fetch_top_services / fetch_revenue_daily / etc. share. `extra_columns` are labelled columns
    the caller wants to group by; they never change which rows are selected.
    """
    return _financial_appointment_branches_union(
        lambda join_condition: (
            select(FinancialTransaction.amount.label('amount'), *extra_columns)
            .select_from(FinancialTransaction)
            .join(Appointment, join_condition)
            .outerjoin(AccountCatalog, _financial_account_join())
            .where(
                _service_paid_filters(
                    dr.start,
                    dr.end,
                    company_id,
                    staff_id,
                    allowed_company_ids=company_ids,
                    factual_at=factual_at,
                ),
                _physical_account_condition(),
            )
        )
    )


def _direct_payment_filters(
    dr: DateRange,
    company_id: Optional[int],
    company_ids: Optional[list[int]],
    factual_at: Optional[datetime],
) -> list:
    """Row filter shared by goods, top-up and unclassified revenue (no Appointment join)."""
    filters = [
        FinancialTransaction.amount > 0,
        *day_window(FinancialTransaction.date, dr.start, dr.end),
        _physical_account_condition(),
        reporting_window_clause(FinancialTransaction.company_id, FinancialTransaction.date),
    ]
    if factual_at is not None:
        filters.append(FinancialTransaction.date <= factual_at)
    filters.append(_business_financial_master_condition(factual_at))
    scope = _company_scope_clause(FinancialTransaction.company_id, company_id, company_ids)
    if scope is not None:
        filters.append(scope)
    return filters


def _direct_revenue_classifiers(staff_id: Optional[StaffSelection] = None) -> tuple[Any, Any]:
    """Goods and top-up classifiers over the `_direct_payment_filters` rows, attributed to `staff_id` if given.

    Not asserted mutually exclusive: a row matching both is counted in both buckets everywhere.
    """
    goods = FinancialTransaction.sold_item_type == GOODS_SOLD_ITEM_TYPE
    topup = _personal_account_condition()
    if staff_id is not None:
        attributed = _financial_staff_attribution_condition(staff_id)
        goods, topup = and_(goods, attributed), and_(topup, attributed)
    return goods, topup


def _direct_revenue_stmt(
    filters: list,
    staff_id: Optional[StaffSelection] = None,
    *,
    columns: tuple = (),
    group_by: tuple = (),
    classified_only: bool = False,
):
    """`goods_revenue` / `topup_revenue` sums over the `_direct_payment_filters` rows, one row per `group_by` key.

    `classified_only` adds the goods-or-top-up WHERE: sums do not change, but a key with no classified row then
    yields no row instead of a zero row, which callers that enumerate the keys rely on.
    """
    goods_condition, topup_condition = _direct_revenue_classifiers(staff_id)
    stmt = (
        select(
            *columns,
            func.coalesce(func.sum(case((goods_condition, FinancialTransaction.amount), else_=0.0)), 0.0).label(
                'goods_revenue'
            ),
            func.coalesce(func.sum(case((topup_condition, FinancialTransaction.amount), else_=0.0)), 0.0).label(
                'topup_revenue'
            ),
        )
        .select_from(FinancialTransaction)
        .outerjoin(AccountCatalog, _financial_account_join())
        .where(*filters)
    )
    if classified_only:
        stmt = stmt.where(or_(goods_condition, topup_condition))
    return stmt.group_by(*group_by) if group_by else stmt


async def _completed_visit_counts(
    db: AsyncSession,
    dr: DateRange,
    company_id: Optional[int],
    staff_id: Optional[StaffSelection],
    company_ids: Optional[list[int]],
    factual_at: Optional[datetime],
) -> tuple[int, int]:
    """Completed visits and distinct clients of a period: the Overview's denominators."""
    row = (
        await db.execute(
            select(
                func.count(func.distinct(Appointment.id)).label('completed_appointments'),
                func.count(func.distinct(Appointment.client_id)).label('unique_clients'),
            ).where(
                _appt_revenue_filters(
                    dr.start,
                    dr.end,
                    company_id,
                    staff_id,
                    allowed_company_ids=company_ids,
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
    company_ids: Optional[list[int]] = None,
    factual_at: Optional[datetime] = None,
    covered_ranges: Optional[dict[int, tuple[Optional[date], Optional[date]]]] = None,
) -> dict[str, Any]:
    completed_appointments, unique_clients = await _completed_visit_counts(
        db, dr, company_id, staff_id, company_ids, factual_at
    )

    service_revenue_branches = _service_revenue_union(dr, company_id, staff_id, company_ids, factual_at)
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
            _direct_revenue_stmt(_direct_payment_filters(dr, company_id, company_ids, factual_at), staff_id)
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
        company_ids_override=company_ids,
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

    Built from the same row sets `_average_check_block` sums (`_service_revenue_union` plus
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

    service_union = _service_revenue_union(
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
    scope = _company_scope_clause(Appointment.company_id, company_id, allowed_company_ids)
    if scope is not None:
        filters.append(scope)
    if factual_at is not None:
        filters.append(_appointment_factual_at_condition(factual_at))
    return filters


def _first_visit_days(end: date, *conditions):
    """Each client's first visit day in a branch up to `end`: `(company_id, client_id, first_day)`.

    The one definition of a first visit — a visit on that day. Whole days, like the new-client
    count, so two visits on the first day are both first, and the visits that count reads
    (completed, business staff, reporting window), taken per branch and without `factual_at`:
    any earlier day is already in the past.
    OPZ events flag their anchors by it and the first-visit bases count by it. A grouped read:
    asked per visit as a NOT EXISTS, the same question cost 0.6 s for a month of a network.
    """
    return (
        select(
            Appointment.company_id,
            Appointment.client_id,
            func.min(Appointment.date).label('first_day'),
        )
        .where(
            Appointment.client_id.is_not(None),
            Appointment.date <= end,
            Appointment.attendance == COMPLETED_ATTENDANCE,
            business_appointment_condition(),
            reporting_window_clause(Appointment.company_id, Appointment.date),
            *conditions,
        )
        .group_by(Appointment.company_id, Appointment.client_id)
    )


def _first_visit_join(dr: DateRange, company_id: Optional[int], company_ids: Optional[list[int]]):
    """The first-visit days of a scope and the join that keeps only `Appointment` rows on them.

    The join is on the day itself, so a caller without the history filters (business staff,
    reporting window) still cannot count an earlier visit of a service row as a first one.

    Only clients with a completed visit in `dr` are grouped: the others cannot match, and the
    history of a whole network costs more than the period's visits.
    """
    scope = _company_scope_clause(Appointment.company_id, company_id, company_ids)
    period_visit = aliased(Appointment)
    period_scope = _company_scope_clause(period_visit.company_id, company_id, company_ids)
    period_clients = select(period_visit.company_id, period_visit.client_id).where(
        period_visit.attendance == COMPLETED_ATTENDANCE,
        period_visit.date >= dr.start,
        period_visit.date <= dr.end,
        *([period_scope] if period_scope is not None else []),
    )
    first_days = _first_visit_days(
        dr.end,
        tuple_(Appointment.company_id, Appointment.client_id).in_(period_clients),
        *([scope] if scope is not None else []),
    ).subquery()
    return first_days, and_(
        first_days.c.company_id == Appointment.company_id,
        first_days.c.client_id == Appointment.client_id,
        Appointment.date == first_days.c.first_day,
    )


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
        period_filters.append(_staff_match(Appointment.staff_id, staff_id))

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
        current_filters.append(_staff_match(Appointment.staff_id, staff_id))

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


def _title_matches(title: Optional[str], parts: tuple[str, ...]) -> bool:
    """Whether a service title belongs to a KPI group, by substring.

    The one definition of the rule. It runs in Python rather than SQL because the whole
    database holds under 200 distinct service titles: resolving the group once over that
    list and pushing the answer back as an equality beats re-testing a few dozen
    substrings on every fact row. It also settles the dialect split the SQL version had to
    work around by hand — PostgreSQL's lower() folds Cyrillic, SQLite's does not, while
    Python's str.lower() folds both.
    """
    haystack = (title or '').lower()
    return any(part.lower() in haystack for part in parts)


def _service_qty_sum(title_expr, titles: list[str]):
    """Sum of transaction amounts whose service title is one of `titles`."""
    return func.coalesce(
        func.sum(
            case(
                (title_expr.in_(titles), func.coalesce(Transaction.amount, 0)),
                else_=0,
            )
        ),
        0,
    )


# The KPI groups a service title can fall into, and the substrings that put it there.
SERVICE_GROUP_TITLE_PARTS = {
    'wax_qty': WAX_TITLE_PARTS,
    'camouflage_qty': CAMOUFLAGE_TITLE_PARTS,
    'face_care_qty': FACE_CARE_TITLE_PARTS,
    'head_care_qty': HEAD_CARE_TITLE_PARTS,
}


async def _service_group_titles(db: AsyncSession) -> dict[str, list[str]]:
    """Service titles of each KPI group, resolved once per session.

    Both sides of the coalesce the fact queries read (`_kpi_service_title`) are collected — the
    transaction's own copy of the title and the catalog's — so the answer can be compared against
    that raw expression, with no lower() for the two dialects to disagree on.
    """
    cached = db.info.get('service_group_titles')
    if cached is not None:
        return cached
    # Two DISTINCTs merged here rather than one SQL UNION: the union hashes both inputs
    # together in a single non-parallel pass, which measured 536ms against 51ms for the
    # separate scans, and this runs on every request including the ones showing a month.
    titles = set()
    for column in (Transaction.service_title, ServiceCatalog.title):
        rows = (await db.execute(select(column).where(column.is_not(None)).distinct())).all()
        titles.update(row[0] for row in rows)
    resolved = {
        code: sorted(title for title in titles if _title_matches(title, parts))
        for code, parts in SERVICE_GROUP_TITLE_PARTS.items()
    }
    db.info['service_group_titles'] = resolved
    return resolved


def _kpi_service_title():
    """The title a KPI group is matched against: the visit line's own, else the catalog's, never an empty string."""
    return func.coalesce(func.nullif(Transaction.service_title, ''), ServiceCatalog.title, '')


def _service_group_key(title_expr, service_id_expr):
    normalized_title = func.lower(func.replace(title_expr, 'ё', 'е'))
    return func.coalesce(func.nullif(normalized_title, ''), cast(service_id_expr, String))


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


def _transaction_service_label_join():
    return and_(
        ServiceLabel.service_id == Transaction.service_id,
        ServiceLabel.company_id == Appointment.company_id,
    )


def _financial_account_join():
    return and_(
        AccountCatalog.company_id == FinancialTransaction.company_id,
        AccountCatalog.account_id == FinancialTransaction.account_id,
    )


def _financial_service_label_join():
    return and_(
        ServiceLabel.service_id == FinancialTransaction.sold_item_id,
        ServiceLabel.company_id == Appointment.company_id,
    )


def _transaction_service_catalog_join():
    return and_(
        ServiceCatalog.service_id == Transaction.service_id,
        ServiceCatalog.company_id == Appointment.company_id,
    )


def _financial_service_catalog_join():
    return and_(
        ServiceCatalog.service_id == FinancialTransaction.sold_item_id,
        ServiceCatalog.company_id == Appointment.company_id,
    )


def _derive_metric_values(
    values: dict[str, float],
    *,
    include_zero_derived: bool,
    prefer_explicit: bool = True,
) -> dict[str, float]:
    out = {code: float(value) for code, value in values.items() if value is not None}

    clients = out.get('clients', 0.0)
    avg_check_denominator = out.get('avg_check_denominator', clients)
    if (not prefer_explicit or 'avg_check_total' not in out) and (
        include_zero_derived or {'revenue', 'clients'} <= out.keys()
    ):
        out['avg_check_total'] = (
            out.get('revenue', 0.0) / avg_check_denominator
            if avg_check_denominator
            else 0.0
        )

    if (not prefer_explicit or 'opz_pct' not in out) and (
        include_zero_derived or {'opz_qty', 'clients'} <= out.keys()
    ):
        out['opz_pct'] = 100.0 * out.get('opz_qty', 0.0) / clients if clients else 0.0

    if 'extra_services_qty' not in out and any(code in out for code in GOODS_KPI_CODES):
        out['extra_services_qty'] = sum(out.get(code, 0.0) for code in GOODS_KPI_CODES)

    if (not prefer_explicit or 'extra_services_pct' not in out) and (
        include_zero_derived
        or ('extra_services_qty' in out and 'clients' in out)
    ):
        denominator = out.get('extra_services_denominator', clients)
        out['extra_services_pct'] = (
            100.0 * out.get('extra_services_qty', 0.0) / denominator
            if denominator
            else 0.0
        )

    return out


def _sum_metric_components(component_rows: list[dict[str, float]]) -> dict[str, float]:
    summed: dict[str, float] = {}
    for values in component_rows:
        for code in RAW_PLAN_FACT_CODES:
            if code in values:
                summed[code] = summed.get(code, 0.0) + float(values[code] or 0.0)
    return _derive_metric_values(summed, include_zero_derived=False, prefer_explicit=False)


def _round_optional(value: Optional[float]) -> Optional[float]:
    if value is None:
        return None
    return round(float(value), 2)


def _round_half_up_int(value: float) -> float:
    """School-style rounding: 16.5 → 17, unlike Python's banker's round()."""
    if value >= 0:
        return float(math.floor(value + 0.5))
    return float(-math.floor(-value + 0.5))


def _round_metric_value(value: Optional[float], fmt: str) -> Optional[float]:
    """Round a plan/fact metric value to the precision its display format expects."""
    if value is None:
        return None
    v = float(value)
    if fmt == 'number':
        return _round_half_up_int(v)
    return round(v, 2)


def _iso_datetime(value: Any) -> str | None:
    return value.isoformat() if value is not None else None


def _service_display_category(category_title: Any, service_title: Any) -> str:
    existing = str(category_title or '').strip()
    if existing:
        return existing
    title = normalize_plan_text(service_title)
    if not title:
        return ''
    if any(part in title for part in ('лиц', 'mask', 'volcano', 'mr. q', 'волкано')):
        return 'УХОД ЗА ЛИЦОМ'
    if any(part in title for part in ('голов', 'волос', 'пилинг', 'мыть', 'мойка')):
        return 'УХОД ЗА ГОЛОВОЙ'
    if any(part in title for part in ('бород', 'усы', 'усов')):
        return 'БОРОДА'
    if any(part in title for part in ('брить', 'брит', 'шейвер', 'shaver')):
        return 'БРИТЬЕ'
    if 'стриж' in title or 'окантов' in title:
        return 'СТРИЖКА'
    if any(part in title for part in ('воск', 'камуфляж', 'spa', 'спа')):
        return 'Дополнительные услуги'
    return ''


def _completion_status(completion_pct: Optional[float]) -> str:
    if completion_pct is None:
        return 'no-plan'
    if completion_pct >= 100:
        return 'ok'
    if completion_pct >= 80:
        return 'warn'
    return 'bad'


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
    DISTINCTs over the same `_appt_revenue_filters` that block runs.
    """
    cond = _appt_revenue_filters(
        dr.start,
        dr.end,
        company_id,
        staff_id,
        allowed_company_ids=allowed_company_ids,
        factual_at=factual_at,
    )
    extra_condition = ServiceLabel.is_extra.is_(True)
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
        .outerjoin(ServiceLabel, _transaction_service_label_join())
        .where(cond)
    )
    # Only extra_amount is projected: the plain per-row amount would let us sum a
    # "service revenue" here too, but every caller already gets that number from
    # _average_check_block and discards this one (see the docstring above).
    extra_branches = _financial_appointment_branches_union(
        lambda join_condition: (
            select(
                case(
                    (extra_condition, FinancialTransaction.amount),
                    else_=0.0,
                ).label('extra_amount'),
            )
            .select_from(FinancialTransaction)
            .join(Appointment, join_condition)
            .outerjoin(ServiceLabel, _financial_service_label_join())
            .outerjoin(AccountCatalog, _financial_account_join())
            .where(
                _service_paid_filters(
                    dr.start,
                    dr.end,
                    company_id,
                    staff_id,
                    allowed_company_ids=allowed_company_ids,
                    factual_at=factual_at,
                ),
                _physical_account_condition(),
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
    company_ids: Optional[list[int]],
    factual_at: Optional[datetime],
) -> dict[str, Any]:
    """New and repeat client counts, shares and their change against the previous window."""
    cur, prev = [
        await _client_recency_block(
            db, period, company_id, staff_id, allowed_company_ids=company_ids, factual_at=factual_at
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
    cur_manual_opz = await _manual_opz_scope_total(
        db,
        start,
        end,
        appointment_company_ids,
        staff_id,
        factual_at,
    )
    prev_manual_opz = await _manual_opz_scope_total(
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
        company_ids=appointment_company_ids,
        factual_at=factual_at,
        covered_ranges=covered_ranges,
    )
    prev_average_check = await _average_check_block(
        db,
        prev_dr,
        company_id,
        staff_id,
        company_ids=appointment_company_ids,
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
    # Awaited inline, deliberately. This used to be an asyncio.create_task() launched ~150
    # lines above and joined here, so it ran while the revenue/average-check blocks were
    # awaiting on the SAME AsyncSession. One AsyncSession is one connection: two coroutines
    # using it at once raise
    #   InvalidRequestError: this session is provisioning a new connection;
    #   concurrent operations are not permitted
    # — reproduced against a copy of production, where HEAD raised and this inline form did
    # not. It bought nothing even when it did not raise: a single connection serialises the
    # work regardless, so the "concurrent" task only absorbed the other statement's wait
    # (measured 657ms attributed here vs 31ms run alone). The test suite runs on aiosqlite,
    # which serialises internally, so no Python test can catch a regression here.
    # Genuine overlap would need a second session/connection, not a task on this one.
    appointments_breakdown = await _fetch_appointments_breakdown(
        db,
        appointment_company_ids,
        start,
        end,
        staff_id,
        factual_at,
    )

    cur_rev = cur['revenue']
    prev_rev = prev['revenue']
    # Overview, plan/fact and reports must share one denominator. YClients
    # record_stats remains a reconciliation diagnostic, but it must not silently
    # replace the locally attributable completed visits used by all breakdowns.
    cur_appointments = float(cur_average_check['completed_appointments'])
    prev_appointments = float(prev_average_check['completed_appointments'])
    cur_avg_total = float(cur_average_check['total'])
    prev_avg_total = float(prev_average_check['total'])
    cur_avg_services = _safe_div(cur['service_revenue'], cur_appointments)
    prev_avg_services = _safe_div(prev['service_revenue'], prev_appointments)
    cur_avg_goods = _safe_div(cur['goods_revenue'], float(cur['goods_count'] or 0))
    prev_avg_goods = _safe_div(prev['goods_revenue'], float(prev['goods_count'] or 0))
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
    cur_opz_qty = cur_opz_calculated + cur_manual_opz
    prev_opz_qty = prev_opz_calculated + prev_manual_opz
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


async def fetch_year_over_year_facts(
    db: AsyncSession,
    start: date,
    end: date,
    company_id: Optional[int] = None,
    staff_id: Optional[StaffSelection] = None,
    allowed_company_ids: Optional[list[int]] = None,
    factual_at: Optional[datetime] = None,
) -> dict[str, Any]:
    """Batch annual/monthly facts using the Overview/plan-fact primitives."""

    def annual_bucket() -> dict[str, float | int]:
        return {
            'revenue': 0.0,
            'service_revenue': 0.0,
            'goods_revenue': 0.0,
            'topup_revenue': 0.0,
            'appointments': 0,
            'first_visits': 0,
            'unique_clients': 0,
            'extra_service_count': 0.0,
        }

    def monthly_bucket() -> dict[str, float | int]:
        return {
            'revenue': 0.0,
            'service_revenue': 0.0,
            'goods_revenue': 0.0,
            'topup_revenue': 0.0,
            'appointments': 0,
            'first_visits': 0,
        }

    annual: defaultdict[int, dict[str, float | int]] = defaultdict(annual_bucket)
    monthly: defaultdict[int, defaultdict[int, dict[str, float | int]]] = defaultdict(
        lambda: defaultdict(monthly_bucket)
    )

    appointment_year = extract('year', Appointment.date)
    appointment_month = extract('month', Appointment.date)
    appointment_filters = [
        _appt_revenue_filters(
            start,
            end,
            company_id,
            staff_id,
            allowed_company_ids=allowed_company_ids,
            factual_at=factual_at,
        )
    ]
    extra_amount = case(
        (ServiceLabel.is_extra.is_(True), func.coalesce(Transaction.amount, 0)),
        else_=0,
    )
    appointment_annual_rows = (
        await db.execute(
            select(
                appointment_year.label('year'),
                func.count(func.distinct(Appointment.id)).label('appointments'),
                func.count(func.distinct(Appointment.client_id)).label('unique_clients'),
                func.coalesce(func.sum(extra_amount), 0).label('extra_service_count'),
            )
            .select_from(Appointment)
            .outerjoin(Transaction, Transaction.appointment_id == Appointment.id)
            .outerjoin(ServiceLabel, _transaction_service_label_join())
            .where(*appointment_filters)
            .group_by(appointment_year)
        )
    ).all()
    for row in appointment_annual_rows:
        bucket = annual[int(row.year)]
        bucket['appointments'] = int(row.appointments or 0)
        bucket['unique_clients'] = int(row.unique_clients or 0)
        bucket['extra_service_count'] = float(row.extra_service_count or 0)

    appointment_month_rows = (
        await db.execute(
            select(
                appointment_year.label('year'),
                appointment_month.label('month'),
                func.count(func.distinct(Appointment.id)).label('appointments'),
            )
            .select_from(Appointment)
            .where(*appointment_filters)
            .group_by(appointment_year, appointment_month)
        )
    ).all()
    for row in appointment_month_rows:
        monthly[int(row.year)][int(row.month)]['appointments'] = int(row.appointments or 0)

    # The bases of OPZ after a first visit; the rest of the completed visits are the repeat base.
    first_days, on_first_day = _first_visit_join(DateRange(start, end), company_id, allowed_company_ids)
    first_visit_month_rows = (
        await db.execute(
            select(
                appointment_year.label('year'),
                appointment_month.label('month'),
                func.count(func.distinct(Appointment.id)).label('first_visits'),
            )
            .select_from(Appointment)
            .join(first_days, on_first_day)
            .where(*appointment_filters)
            .group_by(appointment_year, appointment_month)
        )
    ).all()
    for row in first_visit_month_rows:
        first_visits = int(row.first_visits or 0)
        annual[int(row.year)]['first_visits'] += first_visits
        monthly[int(row.year)][int(row.month)]['first_visits'] = first_visits

    payment_year = extract('year', FinancialTransaction.date)
    payment_month = extract('month', FinancialTransaction.date)
    service_filters = [
        _service_paid_filters(
            start,
            end,
            company_id,
            staff_id,
            allowed_company_ids=allowed_company_ids,
            factual_at=factual_at,
        ),
        _physical_account_condition(),
    ]
    service_branches = _financial_appointment_branches_union(
        lambda join_condition: (
            select(
                payment_year.label('year'),
                payment_month.label('month'),
                FinancialTransaction.amount.label('amount'),
            )
            .select_from(FinancialTransaction)
            .join(Appointment, join_condition)
            .outerjoin(AccountCatalog, _financial_account_join())
            .where(*service_filters)
        )
    )
    service_rows = (
        await db.execute(
            select(
                service_branches.c.year.label('year'),
                service_branches.c.month.label('month'),
                func.coalesce(func.sum(service_branches.c.amount), 0.0).label('service_revenue'),
            )
            .group_by(service_branches.c.year, service_branches.c.month)
        )
    ).all()
    for row in service_rows:
        year = int(row.year)
        month = int(row.month)
        service_revenue = float(row.service_revenue or 0)
        annual[year]['service_revenue'] += service_revenue
        monthly[year][month]['service_revenue'] = service_revenue

    direct_component = or_(*_direct_revenue_classifiers(staff_id))
    direct_rows = (
        await db.execute(
            _direct_revenue_stmt(
                _direct_payment_filters(DateRange(start, end), company_id, allowed_company_ids, factual_at),
                staff_id,
                columns=(payment_year.label('year'), payment_month.label('month')),
                group_by=(payment_year, payment_month),
                classified_only=True,
            )
        )
    ).all()
    for row in direct_rows:
        year = int(row.year)
        month = int(row.month)
        goods_revenue = float(row.goods_revenue or 0)
        topup_revenue = float(row.topup_revenue or 0)
        annual[year]['goods_revenue'] += goods_revenue
        annual[year]['topup_revenue'] += topup_revenue
        monthly[year][month]['goods_revenue'] = goods_revenue
        monthly[year][month]['topup_revenue'] = topup_revenue

    dependency_component = or_(
        and_(
            FinancialTransaction.sold_item_type == SERVICE_SOLD_ITEM_TYPE,
            Appointment.attendance == COMPLETED_ATTENDANCE,
            business_appointment_condition(),
        ),
        and_(
            FinancialTransaction.master_id.is_(None),
            direct_component,
            business_appointment_condition(),
        ),
    )
    dependency_filters = [
        FinancialTransaction.amount > 0,
        *day_window(FinancialTransaction.date, start, end),
        _physical_account_condition(),
        dependency_component,
        # Both anchors, matching _service_paid_filters. Without the visit anchor a
        # payment this report already excludes would still widen the appointment
        # coverage this year demands, blanking the branch's opening year.
        reporting_window_clause(FinancialTransaction.company_id, FinancialTransaction.date),
        reporting_window_clause(Appointment.company_id, Appointment.date),
    ]
    dependency_scope = _company_scope_clause(
        FinancialTransaction.company_id, company_id, allowed_company_ids
    )
    if dependency_scope is not None:
        dependency_filters.append(dependency_scope)
    if staff_id is not None:
        dependency_filters.append(or_(
            and_(
                FinancialTransaction.sold_item_type == SERVICE_SOLD_ITEM_TYPE,
                _staff_match(Appointment.staff_id, staff_id),
            ),
            and_(
                FinancialTransaction.master_id.is_(None),
                direct_component,
            ),
        ))
    if factual_at is not None:
        dependency_filters.extend((
            FinancialTransaction.date <= factual_at,
            _appointment_factual_at_condition(factual_at),
        ))
    dependency_branches = _financial_appointment_branches_union(
        lambda join_condition: (
            select(
                FinancialTransaction.company_id.label('company_id'),
                payment_year.label('year'),
                payment_month.label('month'),
                Appointment.date.label('appointment_date'),
            )
            .select_from(FinancialTransaction)
            .join(Appointment, join_condition)
            .outerjoin(AccountCatalog, _financial_account_join())
            .where(*dependency_filters)
        )
    )
    dependency_rows = (
        await db.execute(
            select(
                dependency_branches.c.company_id.label('company_id'),
                dependency_branches.c.year.label('year'),
                dependency_branches.c.month.label('month'),
                func.min(dependency_branches.c.appointment_date).label('appointment_start'),
                func.max(dependency_branches.c.appointment_date).label('appointment_end'),
            )
            .group_by(
                dependency_branches.c.company_id,
                dependency_branches.c.year,
                dependency_branches.c.month,
            )
        )
    ).all()
    annual_dependencies: defaultdict[int, dict[int, tuple[date, date]]] = defaultdict(dict)
    monthly_dependencies: defaultdict[
        int, defaultdict[int, dict[int, tuple[date, date]]]
    ] = defaultdict(lambda: defaultdict(dict))
    for row in dependency_rows:
        dependency_start = _coerce_date(row.appointment_start)
        dependency_end = _coerce_date(row.appointment_end)
        year = int(row.year)
        month = int(row.month)
        item_company_id = int(row.company_id)
        current = annual_dependencies[year].get(item_company_id)
        annual_dependencies[year][item_company_id] = (
            min(current[0], dependency_start) if current else dependency_start,
            max(current[1], dependency_end) if current else dependency_end,
        )
        monthly_dependencies[year][month][item_company_id] = (
            dependency_start,
            dependency_end,
        )

    for year, values in annual.items():
        values['revenue'] = (
            float(values['service_revenue'])
            + float(values['goods_revenue'])
            + float(values['topup_revenue'])
        )
    for year_months in monthly.values():
        for values in year_months.values():
            values['revenue'] = (
                float(values['service_revenue'])
                + float(values['goods_revenue'])
                + float(values['topup_revenue'])
            )
    return {
        'annual': {year: dict(values) for year, values in annual.items()},
        'monthly': {
            year: {month: dict(values) for month, values in months.items()}
            for year, months in monthly.items()
        },
        'appointment_dependencies': {
            'annual': {
                year: dict(values) for year, values in annual_dependencies.items()
            },
            'monthly': {
                year: {
                    month: dict(values) for month, values in months.items()
                }
                for year, months in monthly_dependencies.items()
            },
        },
    }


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
            _appt_revenue_filters(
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
        svc_branches = _service_revenue_union(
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
        for _, event in await _scope_opz_events(db, start, end, allowed_company_ids, staff_id, factual_at):
            opz_by_date[event.event_date] = opz_by_date.get(event.event_date, 0) + 1

    def _empty_day() -> dict[str, float | int]:
        return {'service_revenue': 0.0, 'goods_revenue': 0.0, 'topup_revenue': 0.0, 'appointments': 0, 'opz_qty': 0}

    by_date: dict[date, dict[str, float | int]] = defaultdict(_empty_day)
    for r in svc_rows:
        by_date[_coerce_date(r.d)]['service_revenue'] = float(r.revenue or 0)
    for r in appt_rows:
        by_date[_coerce_date(r.d)]['appointments'] = int(r.appointments or 0)
    if administrator_days is not None:
        for day in by_date:
            by_date[day]['appointments'] = 0
        for day, (_, visits) in administrator_days.items():
            by_date[day]['appointments'] = visits
    for r in direct_rows:
        by_date[_coerce_date(r.d)]['goods_revenue'] = float(r.goods_revenue or 0)
        by_date[_coerce_date(r.d)]['topup_revenue'] = float(r.topup_revenue or 0)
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


async def fetch_dashboard_services(
    db: AsyncSession,
    *,
    company_id: int | None = None,
    q: str | None = None,
    category: str | None = None,
    is_extra: bool | None = None,
    allowed_company_ids: list[int] | None = None,
) -> dict[str, Any]:
    label_join = and_(
        ServiceLabel.company_id == ServiceCatalog.company_id,
        ServiceLabel.service_id == ServiceCatalog.service_id,
    )
    stmt = (
        select(
            ServiceCatalog.company_id,
            Company.title.label('company_title'),
            ServiceCatalog.service_id,
            ServiceCatalog.title,
            ServiceCatalog.category_title,
            ServiceCatalog.updated_at,
            ServiceLabel.is_extra,
            ServiceLabel.updated_at.label('label_updated_at'),
        )
        .select_from(ServiceCatalog)
        .join(Company, Company.id == ServiceCatalog.company_id)
        .outerjoin(ServiceLabel, label_join)
    )
    # The catalogue is a setting, not a report, so there is no period to cut against: the
    # question is whether the branch is the tenant's today. A branch that has left keeps its
    # history in the reports, but its services stop being ours to edit.
    today = factual_branch_date()
    filters = [
        ServiceCatalog.is_active.is_(True),
        branch_window_overlap_clause(ServiceCatalog.company_id, today, today),
    ]
    if company_id is not None:
        filters.append(ServiceCatalog.company_id == company_id)
    elif allowed_company_ids is not None:
        filters.append(ServiceCatalog.company_id.in_(allowed_company_ids))
    if q:
        needle = f'%{q.strip().lower()}%'
        filters.append(
            or_(
                func.lower(ServiceCatalog.title).like(needle),
                cast(ServiceCatalog.service_id, String).like(f'%{q.strip()}%'),
            )
        )
    if is_extra is True:
        filters.append(ServiceLabel.is_extra.is_(True))
    elif is_extra is False:
        filters.append(or_(ServiceLabel.service_id.is_(None), ServiceLabel.is_extra.is_(False)))
    stmt = stmt.where(*filters)
    # company_id/service_id (the table's own primary key) as the final tiebreaker: two
    # services can otherwise share a company+category+title and swap places whenever the
    # query plan changes.
    stmt = stmt.order_by(
        *branch_order_by(),
        ServiceCatalog.category_title.asc(),
        ServiceCatalog.title.asc(),
        ServiceCatalog.company_id.asc(),
        ServiceCatalog.service_id.asc(),
    )
    rows = (await db.execute(stmt)).all()

    out_rows = [
        {
            'company_id': int(row.company_id),
            'company_title': row.company_title,
            'service_id': int(row.service_id),
            'title': row.title or '',
            'category_title': _service_display_category(row.category_title, row.title),
            'updated_at': _iso_datetime(row.updated_at),
            'is_extra': bool(row.is_extra) if row.is_extra is not None else False,
            'label_updated_at': _iso_datetime(row.label_updated_at),
        }
        for row in rows
    ]
    categories = sorted({row['category_title'] for row in out_rows if row['category_title']})
    if category:
        out_rows = [row for row in out_rows if row['category_title'] == category]

    return {'rows': out_rows, 'categories': categories}


async def _editable_service_catalog(
    db: AsyncSession,
    company_id: int,
    service_id: int,
    *,
    allowed_company_ids: list[int] | None,
) -> ServiceCatalog:
    if allowed_company_ids is not None and company_id not in set(allowed_company_ids):
        raise ValueError('company is not allowed')
    # The listing hides a branch that has left the tenant; a stale tab must not relabel its services,
    # which would rewrite the extra-service figures of history the reports still show.
    window = (await fetch_reporting_windows(db, [company_id])).get(company_id)
    if window is not None and window.end is not None and window.end < factual_branch_date():
        raise ValueError('company is not allowed')
    catalog = await db.get(ServiceCatalog, {'company_id': company_id, 'service_id': service_id})
    if catalog is None:
        raise ValueError('unknown service for company')
    return catalog


async def _apply_service_label(
    db: AsyncSession,
    catalog: ServiceCatalog,
    *,
    is_extra: bool,
    now: datetime,
) -> None:
    company_id = int(catalog.company_id)
    service_id = int(catalog.service_id)
    if is_extra:
        label = await db.get(ServiceLabel, {'company_id': company_id, 'service_id': service_id})
        if label is None:
            db.add(
                ServiceLabel(
                    company_id=company_id,
                    service_id=service_id,
                    is_extra=True,
                    source='dashboard',
                    updated_at=now,
                )
            )
        else:
            label.is_extra = True
            label.source = 'dashboard'
            label.updated_at = now
    else:
        await db.execute(
            delete(ServiceLabel).where(
                ServiceLabel.company_id == company_id,
                ServiceLabel.service_id == service_id,
            )
        )


async def _rows_by_service_key(db: AsyncSession, model, keys: list[tuple[int, int]]) -> dict[tuple[int, int], Any]:
    """Load company_id/service_id-keyed rows for the given keys in one query."""
    if not keys:
        return {}
    rows = await db.execute(
        select(model).where(tuple_(model.company_id, model.service_id).in_(keys))
    )
    return {(int(row.company_id), int(row.service_id)): row for row in rows.scalars()}


SERVICE_LABELS_CONFLICT_DETAIL = 'Service labels were changed by someone else; reload and try again'


class ServiceLabelsConflict(Exception):
    """A concurrent save created the same first label this one was about to insert."""


async def save_service_management(
    db: AsyncSession,
    *,
    row_changes: list[dict[str, Any]],
    allowed_company_ids: list[int] | None,
    actor_user_id: Optional[int],
    portal_account_id: Optional[int],
) -> dict[str, list[dict[str, Any]]]:
    """Validate and persist a service-label batch in one transaction, with one audit event."""
    if not row_changes:
        return {'rows': []}

    try:
        catalogs: dict[tuple[int, int], ServiceCatalog] = {}
        for change in row_changes:
            key = (int(change['company_id']), int(change['service_id']))
            catalogs[key] = await _editable_service_catalog(
                db,
                *key,
                allowed_company_ids=allowed_company_ids,
            )

        now = factual_now()
        for change in row_changes:
            key = (int(change['company_id']), int(change['service_id']))
            await _apply_service_label(db, catalogs[key], is_extra=bool(change['is_extra']), now=now)

        await db.flush()
        keys = list(catalogs)
        labels = await _rows_by_service_key(db, ServiceLabel, keys)
        normalized_rows = []
        for company_id, service_id in keys:
            label = labels.get((company_id, service_id))
            normalized_rows.append({
                'company_id': company_id,
                'service_id': service_id,
                'is_extra': bool(label.is_extra) if label is not None else False,
                'label_updated_at': _iso_datetime(label.updated_at) if label is not None else None,
                'mutation_updated_at': _iso_datetime(now),
            })

        await log_portal_audit(
            db,
            actor_user_id=actor_user_id,
            portal_account_id=portal_account_id,
            action='service_labels.updated',
            target_type='service_labels',
            metadata={
                'rows': [
                    {'company_id': row['company_id'], 'service_id': row['service_id'], 'is_extra': row['is_extra']}
                    for row in normalized_rows
                ],
            },
        )
        await db.commit()
        return {'rows': normalized_rows}
    except IntegrityError:
        # The rival's first label can surface at any autoflush of the batch, not only the explicit flush.
        await db.rollback()
        raise ServiceLabelsConflict(SERVICE_LABELS_CONFLICT_DETAIL) from None
    except Exception:
        await db.rollback()
        raise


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

    `only_extra` keeps the services labelled as extra (`ServiceLabel.is_extra`). Such a list is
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
    title_expr = func.trim(func.coalesce(func.nullif(Transaction.service_title, ''), ServiceCatalog.title, ''))
    group_key = _service_group_key(title_expr, Transaction.service_id)
    staff_group = (Appointment.staff_id,) if group_by_staff else ()
    extra_filter = [ServiceLabel.is_extra.is_(True)] if only_extra else []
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
        count_stmt = count_stmt.join(ServiceLabel, _transaction_service_label_join())
    count_stmt = (
        count_stmt.outerjoin(ServiceCatalog, _transaction_service_catalog_join())
        .where(
            _appt_revenue_filters(
                start,
                end,
                company_id,
                effective_staff_id,
                allowed_company_ids=allowed_company_ids,
                factual_at=factual_at,
            ),
            *([administrator_filter] if administrator_filter is not None else []),
            *extra_filter,
        )
        .group_by(*staff_group, group_key)
    )
    if group_by_staff:
        count_stmt = count_stmt.outerjoin(Staff, Staff.id == Appointment.staff_id).outerjoin(
            Company, Company.id == Appointment.company_id
        )
    tx_titles = _transaction_title_lookup()
    paid_title_expr = func.trim(
        func.coalesce(
            tx_titles.c.service_title,
            func.nullif(ServiceCatalog.title, ''),
            cast(FinancialTransaction.sold_item_id, String),
        )
    )
    paid_group_key = _service_group_key(paid_title_expr, FinancialTransaction.sold_item_id)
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
            branch = branch.join(ServiceLabel, _financial_service_label_join())
        branch = (
            branch.outerjoin(ServiceCatalog, _financial_service_catalog_join())
            .outerjoin(AccountCatalog, _financial_account_join())
            .where(
                _service_paid_filters(
                    start,
                    end,
                    company_id,
                    effective_staff_id,
                    allowed_company_ids=allowed_company_ids,
                    factual_at=factual_at,
                ),
                *([administrator_filter] if administrator_filter is not None else []),
                *extra_filter,
                _physical_account_condition(),
            )
        )
        if group_by_staff:
            branch = branch.outerjoin(Staff, Staff.id == Appointment.staff_id).outerjoin(
                Company, Company.id == Appointment.company_id
            )
        return branch

    paid_branches = _financial_appointment_branches_union(paid_branch)
    paid_revenue = func.coalesce(func.sum(paid_branches.c.amount), 0.0)
    paid_stmt = (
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
    count_rows = (await db.execute(count_stmt)).all()
    paid_rows = (await db.execute(paid_stmt)).all()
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
    # service_id as the final tiebreaker: two different groups can share a blank title
    # (the fallback in _service_group_key uses the id itself once title is empty), so
    # (revenue, sold, title) alone is not always total and ties would otherwise be
    # ordered by whatever order the query plan happened to produce.
    #
    # The numerics are negated instead of passing reverse=True, and that CHANGES the tie
    # order rather than only making it deterministic: reverse=True sorted the title
    # descending too, so tied services listed Я before А. Ascending title is the intended
    # reading. Because this ends in out[:limit], two services tied on both revenue and sold
    # now resolve the opposite way at the cut, so a different one can take the last slot.
    # Scope of that claim, precisely: the equivalent change on the goods reports WAS measured
    # across the payload matrix, and every swap there sat exactly on the boundary value with
    # the plotted numbers unchanged. This site was not re-measured after its own tiebreak
    # flipped. It holds structurally for the same reason — only rows tied on every preceding
    # key can move, and a tie means the numbers are equal — but treat it as reasoned, not
    # measured.
    #
    # The extra-only list always ranked by units first; it had no title tiebreaker before, so
    # its ties were arbitrary rather than reversed.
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


async def fetch_paid_goods_rows(
    db: AsyncSession,
    start: date,
    end: date,
    company_id: Optional[int] = None,
    staff_id: Optional[StaffSelection] = None,
    allowed_company_ids: Optional[list[int]] = None,
    factual_at: Optional[datetime] = None,
) -> list[dict[str, Any]]:
    """Paid goods operations using the Overview/plan-fact revenue formula."""
    factual_at = factual_at or factual_now()
    attributed_staff_id = _financial_attributed_staff_id()
    good_id = func.coalesce(GoodTransaction.good_id, FinancialTransaction.sold_item_id)
    stmt = (
        select(
            FinancialTransaction.id,
            FinancialTransaction.company_id,
            good_id.label('good_id'),
            FinancialTransaction.date,
            FinancialTransaction.amount,
            attributed_staff_id.label('master_id'),
            func.coalesce(GoodTransaction.good_title, GoodCatalog.title).label('good_title'),
            Staff.name.label('staff_name'),
        )
        .select_from(FinancialTransaction)
        .outerjoin(AccountCatalog, _financial_account_join())
        .outerjoin(
            GoodTransaction,
            financial_goods_transaction_match_condition(),
        )
        .outerjoin(
            GoodCatalog,
            and_(
                GoodCatalog.company_id == FinancialTransaction.company_id,
                GoodCatalog.good_id == GoodTransaction.good_id,
            ),
        )
        .outerjoin(Staff, Staff.id == attributed_staff_id)
        .where(
            _goods_paid_filters(
                start,
                end,
                company_id,
                staff_id,
                allowed_company_ids,
                factual_at,
            ),
            _physical_account_condition(),
        )
        .order_by(FinancialTransaction.date.asc(), FinancialTransaction.id.asc())
    )
    return [
        {
            'id': row.id,
            'company_id': row.company_id,
            'good_id': row.good_id,
            'good_title': row.good_title,
            'date': row.date,
            'amount': float(row.amount or 0),
            'master_id': row.master_id,
            'staff_name': row.staff_name,
        }
        for row in (await db.execute(stmt)).all()
    ]


async def _service_group_counts(
    db: AsyncSession,
    start: date,
    end: date,
    company_id: int,
    factual_at: Optional[datetime] = None,
) -> dict[str, float]:
    group_titles = await _service_group_titles(db)
    title_expr = _kpi_service_title()
    stmt = (
        select(
            _service_qty_sum(title_expr, group_titles['wax_qty']).label('wax_qty'),
            _service_qty_sum(title_expr, group_titles['camouflage_qty']).label('camouflage_qty'),
            _service_qty_sum(title_expr, group_titles['face_care_qty']).label('face_care_qty'),
            _service_qty_sum(title_expr, group_titles['head_care_qty']).label('head_care_qty'),
            func.coalesce(
                func.sum(
                    case(
                        (ServiceLabel.is_extra.is_(True), func.coalesce(Transaction.amount, 0)),
                        else_=0,
                    )
                ),
                0,
            ).label('extra_services_qty'),
        )
        .select_from(Transaction)
        .join(Appointment, Appointment.id == Transaction.appointment_id)
        .outerjoin(ServiceCatalog, _transaction_service_catalog_join())
        .outerjoin(ServiceLabel, _transaction_service_label_join())
        .where(
            _appt_revenue_filters(start, end, company_id, factual_at=factual_at)
        )
    )
    row = (await db.execute(stmt)).one()
    return {
        'wax_qty': float(row.wax_qty or 0),
        'camouflage_qty': float(row.camouflage_qty or 0),
        'face_care_qty': float(row.face_care_qty or 0),
        'head_care_qty': float(row.head_care_qty or 0),
        'extra_services_qty': float(row.extra_services_qty or 0),
    }


async def _extra_service_revenue_by_staff(
    db: AsyncSession,
    start: date,
    end: date,
    company_ids: list[int] | None,
    factual_at: Optional[datetime] = None,
) -> dict[int, float] | None:
    """Paid revenue of dashboard-labeled extra services, per visit master.

    Grouped by ``Appointment.staff_id`` to match how the plan/fact quantities are attributed.
    """
    if company_ids is not None and not company_ids:
        return {}
    branches = _financial_appointment_branches_union(
        lambda join_condition: (
            select(
                Appointment.staff_id.label('staff_id'),
                FinancialTransaction.amount.label('amount'),
            )
            .select_from(FinancialTransaction)
            .join(Appointment, join_condition)
            .join(ServiceLabel, _financial_service_label_join())
            .outerjoin(AccountCatalog, _financial_account_join())
            .where(
                _service_paid_filters(
                    start,
                    end,
                    None,
                    None,
                    allowed_company_ids=company_ids,
                    factual_at=factual_at,
                ),
                _physical_account_condition(),
                ServiceLabel.is_extra.is_(True),
                Appointment.staff_id.is_not(None),
            )
        )
    )
    stmt = (
        select(
            branches.c.staff_id.label('staff_id'),
            func.coalesce(func.sum(branches.c.amount), 0.0).label('revenue'),
        )
        .group_by(branches.c.staff_id)
    )
    try:
        # A savepoint keeps the rollback local: the session is the request's, and a plain
        # rollback would expire its ORM objects and drop whatever the caller had pending.
        async with db.begin_nested():
            rows = (await db.execute(stmt)).all()
    except SQLAlchemyError as error:
        # The other ranking variants are still usable, but a missing aggregate must
        # not be represented as a real zero.
        logger.warning('extra-service revenue aggregation failed: %s', error)
        return None
    return {int(row.staff_id): float(row.revenue or 0.0) for row in rows}


async def _goods_sales_metrics(
    db: AsyncSession,
    start: date,
    end: date,
    company_id: int,
    factual_at: Optional[datetime] = None,
) -> dict[str, float]:
    # YClients stores goods sales as negative stock movements.
    sold_qty = func.sum(-func.coalesce(GoodTransaction.amount, 0.0))
    sold_sum = func.sum(func.coalesce(GoodTransaction.cost, 0.0))
    stmt = (
        select(
            func.coalesce(sold_qty, 0.0).label('qty'),
            func.coalesce(sold_sum, 0.0).label('revenue'),
        )
        .where(
            _goods_revenue_filters(start, end, company_id, factual_at=factual_at),
            cosmetics_goods_clause(),
        )
    )
    row = (await db.execute(stmt)).one()
    return {
        'cosmo_qty': float(row.qty or 0),
        'cosmo_sum': float(row.revenue or 0),
    }


class _DayShift(FunctionElement):
    """`expr` as a calendar day, moved by a constant number of days.

    PostgreSQL (`date + n`) and SQLite (`date(x, '+n days')`) spell this differently, so it is
    compiled per dialect and the query stays one query.
    """

    type = SQLDate()
    inherit_cache = True
    name = 'day_shift'
    # `days` is rendered into the SQL text, so it must be part of the statement cache key;
    # otherwise two shifts would share one compiled string.
    _traverse_internals = FunctionElement._traverse_internals + [('days', InternalTraversal.dp_plain_obj)]

    def __init__(self, expr, days: int):
        self.days = int(days)
        super().__init__(expr)


@compiles(_DayShift)
def _compile_day_shift(element, compiler, **kw):
    (expr,) = element.clauses
    sign = '+' if element.days >= 0 else '-'
    return f'(CAST({compiler.process(expr, **kw)} AS DATE) {sign} {abs(element.days)})'


@compiles(_DayShift, 'sqlite')
def _compile_day_shift_sqlite(element, compiler, **kw):
    (expr,) = element.clauses
    return f"date({compiler.process(expr, **kw)}, '{element.days:+d} days')"


def _booked_within_anchor_reach(visit, booking_create_date):
    """Whether `visit` is where a booking created at `booking_create_date` could be anchored.

    The anchor is on the booking's local day or the day before, and the local day is the UTC day
    +-1 for any timezone, so [UTC day - 2, UTC day + 1] cannot miss it. The exact local-day test
    stays in Python, where the timezone lives; SQL only discards what cannot qualify.
    """
    return and_(
        visit.date >= _DayShift(booking_create_date, -2),
        visit.date <= _DayShift(booking_create_date, 1),
    )


def _visit_order_key(visit: Any) -> tuple[date, datetime, int]:
    """Which of a client's visits is the later one. Same order the OPZ anchor is picked by."""
    visit_date = _coerce_date(visit.date)
    return (
        visit_date,
        visit.datetime or datetime.combine(visit_date, time.min),
        int(visit.id or 0),
    )


async def _opz_events(
    db: AsyncSession,
    start: date,
    end: date,
    company_id: int,
    *,
    factual_at: Optional[datetime] = None,
) -> list[OpzEvent]:
    """Rebooking events made in [start, end], one per anchor visit.

    The unit is the visit, like the completed visits OPZ % divides by: a client rebooked after
    each of two visits is two events, and a visit rebooked twice is one, its first booking. So
    the count of a window is the sum of the counts of its parts.
    """
    timezone = _branch_timezone((await _company_timezone_names(db, [company_id])).get(company_id))
    # One summary asks for the same branch and period from a dozen places — per metric, per
    # branch row, and again for the baseline. Measured on the full history, 66 calls covered
    # 12 distinct scopes. Callers only read the list or filter it into a new one, and OpzEvent
    # is frozen, so the same list is safe to hand out.
    cache: dict[tuple[Any, ...], list[OpzEvent]] = db.info.setdefault('opz_events', {})
    cache_key = (
        int(company_id),
        start,
        end,
        factual_at,
        timezone.key,
    )
    cached = cache.get(cache_key)
    if cached is not None:
        return cached
    # Bookings of the day before the period are read only to learn which anchors they already
    # rebooked: an anchor is on the booking's day or the day before, so one day is enough, and
    # without it a visit on the eve of the period would count once in each of two adjacent periods.
    # Not at the very start of the calendar, where the day before (and its zone shift) would overflow.
    reach_start = start - timedelta(days=1) if start > date.min + timedelta(days=3) else start
    create_start = (
        datetime.combine(reach_start, time.min, tzinfo=timezone)
        .astimezone(UTC)
        .replace(tzinfo=None)
    )
    create_end = (
        datetime.combine(end + timedelta(days=1), time.min, tzinfo=timezone)
        .astimezone(UTC)
        .replace(tzinfo=None)
    )
    candidate_filters = [
        Appointment.company_id == company_id,
        Appointment.client_id.is_not(None),
        Appointment.date.is_not(None),
        Appointment.create_date.is_not(None),
        Appointment.create_date >= create_start,
        Appointment.create_date < create_end,
    ]
    if factual_at is not None:
        candidate_filters.append(Appointment.create_date <= factual_at)
    # Almost every appointment is a candidate, but only a few percent have a completed visit of
    # the same client shortly before them, and without one there is no anchor. The probe must
    # stay a superset of the exact rule: it asks for a visit dated before the booking's own
    # `date`, which the exact rule demands of the anchor too, and leaves out the reporting
    # window and factual_at, which the visits read applies in full.
    prior_visit = aliased(Appointment)
    has_prior_visit = exists(
        select(1).where(
            prior_visit.company_id == Appointment.company_id,
            prior_visit.client_id == Appointment.client_id,
            prior_visit.attendance == COMPLETED_ATTENDANCE,
            prior_visit.date < Appointment.date,
            prior_visit.date >= reach_start - timedelta(days=1),
            prior_visit.date <= end,
            _booked_within_anchor_reach(prior_visit, Appointment.create_date),
        )
    )
    candidates_stmt = (
        select(
            Appointment.id,
            Appointment.company_id,
            Appointment.client_id,
            Appointment.date,
            Appointment.create_date,
            Appointment.created_user_id,
        )
        .where(*candidate_filters, has_prior_visit)
        .order_by(Appointment.create_date.asc(), Appointment.id.asc())
    )
    candidates = (await db.execute(candidates_stmt)).all()
    if not candidates:
        cache[cache_key] = []
        return []

    visit_filters = [
        Appointment.company_id == company_id,
        Appointment.attendance == COMPLETED_ATTENDANCE,
        Appointment.date.is_not(None),
        Appointment.date <= end,
        # An event is only counted when the booking was made on the anchor visit's day or
        # the morning after, and a booking's local day is inside the read window — so an anchor
        # is never older than the day before it starts. Earlier visits can only be rejected
        # further down, and dropping them here keeps a month from reading a client's whole
        # history. They cannot change which visit anchors either: they are all older than
        # every visit that survives, so they only ever win when nothing else is left, and
        # that case is rejected by the same day rule.
        Appointment.date >= reach_start - timedelta(days=1),
        # Anchoring a rebooking on a visit the branch does not report would count an
        # OPZ event whose denominator visit is excluded, inflating opz_pct. Cutting the
        # anchor is enough: a rebooking made before the reporting start can only anchor
        # on an earlier visit, which this same clause already removes.
        reporting_window_clause(Appointment.company_id, Appointment.date),
    ]
    if len(candidates) <= OPZ_SURVIVOR_ID_LIMIT:
        # Reading the survivors' whole history cost more than finding them, so only visits within
        # reach of a surviving candidate are read. The ids are bound one parameter each (asyncpg
        # allows 32767; the largest branch has ~3k over its full history), and past the limit
        # the narrowing is skipped: the Python rule rejects the extra visits anyway.
        survivor = aliased(Appointment)
        visit_filters.append(
            exists(
                select(1).where(
                    survivor.id.in_([candidate.id for candidate in candidates]),
                    survivor.client_id == Appointment.client_id,
                    _booked_within_anchor_reach(Appointment, survivor.create_date),
                )
            )
        )
    if factual_at is not None:
        visit_filters.append(_appointment_factual_at_condition(factual_at))
    visits_stmt = (
        select(
            Appointment.company_id,
            Appointment.client_id,
            Appointment.staff_id,
            Appointment.date,
            Appointment.datetime,
            Appointment.id,
        )
        .where(*visit_filters)
    )
    visits = (await db.execute(visits_stmt)).all()
    visits_by_client: dict[tuple[int, int], list[Any]] = {}
    for visit in visits:
        visits_by_client.setdefault((visit.company_id, visit.client_id), []).append(visit)
    # Each client's visits, ordered once by the very key the search below wants its maximum
    # on, with the dates alongside for the bisect. Scanning and re-maximising the list per
    # booking cost 1.6M comparisons over the full history; the order makes the answer the
    # entry just before the first visit later than the booking day.
    visit_index: dict[tuple[int, int], tuple[list[date], list[Any]]] = {}
    for client_key, client_visits in visits_by_client.items():
        client_visits.sort(key=_visit_order_key)
        visit_index[client_key] = (
            [_coerce_date(visit.date) for visit in client_visits],
            client_visits,
        )

    events: list[OpzEvent] = []
    rebooked_visit_ids: set[int] = set()
    for candidate in candidates:
        local_create_moment = _local_event_moment(candidate.create_date, timezone)
        if local_create_moment is None:
            continue
        create_day = local_create_moment.date()
        visit_dates, ordered_visits = visit_index.get(
            (candidate.company_id, candidate.client_id),
            ([], []),
        )
        position = bisect_right(visit_dates, create_day)
        if not position:
            continue
        last_visit = ordered_visits[position - 1]
        last_visit_date = visit_dates[position - 1]
        if candidate.date <= last_visit_date:
            continue
        if create_day not in {last_visit_date, last_visit_date + timedelta(days=1)}:
            continue
        if last_visit.id in rebooked_visit_ids:
            continue
        rebooked_visit_ids.add(last_visit.id)
        if create_day < start:
            continue
        events.append(
            OpzEvent(
                event_id=int(candidate.id),
                company_id=int(candidate.company_id),
                client_id=int(candidate.client_id),
                create_date=candidate.create_date,
                event_date=create_day,
                appointment_date=_coerce_date(candidate.date),
                last_visit_date=last_visit_date,
                barber_staff_id=int(last_visit.staff_id) if last_visit.staff_id is not None else None,
                created_user_id=(
                    int(candidate.created_user_id)
                    if candidate.created_user_id is not None
                    else None
                ),
                first_visit=False,  # set below, once the events' clients are known
            )
        )

    if events:
        # Only the events' own clients: most candidates never qualify.
        history_filters = [Appointment.company_id == company_id]
        if len(events) <= OPZ_SURVIVOR_ID_LIMIT:
            history_filters.append(Appointment.client_id.in_({event.client_id for event in events}))
        first_visit_days: dict[int, date] = {
            int(row.client_id): _coerce_date(row.first_day)
            for row in await db.execute(_first_visit_days(end, *history_filters))
        }
        events = [
            replace(event, first_visit=event.last_visit_date <= first_visit_days.get(event.client_id, date.max))
            for event in events
        ]
    cache[cache_key] = events
    return events


async def _company_timezone_names(
    db: AsyncSession,
    company_ids: list[int],
) -> dict[int, str | None]:
    cache: dict[int, str | None] = db.info.setdefault('company_timezone_names', {})
    missing = sorted({int(company_id) for company_id in company_ids} - cache.keys())
    if missing:
        rows = (
            await db.execute(
                select(Company.id, Company.timezone).where(Company.id.in_(missing))
            )
        ).all()
        loaded = {int(row.id): row.timezone for row in rows}
        cache.update({company_id: loaded.get(company_id) for company_id in missing})
    return {int(company_id): cache.get(int(company_id)) for company_id in company_ids}


async def _scope_opz_events(
    db: AsyncSession,
    start: date,
    end: date,
    company_ids: list[int],
    staff_id: Optional[StaffSelection],
    factual_at: Optional[datetime],
) -> list[tuple[int, OpzEvent]]:
    """`(company_id, event)` of the scope's calculated OPZ; a staff selection keeps events of its barbers' visits."""
    # One query for the whole scope: `_opz_events` would otherwise look the zone up per branch.
    await _company_timezone_names(db, company_ids)
    scoped: list[tuple[int, OpzEvent]] = []
    for item_company_id in company_ids:
        for event in await _opz_events(db, start, end, item_company_id, factual_at=factual_at):
            if staff_id is None or _staff_in(staff_id, event.barber_staff_id):
                scoped.append((item_company_id, event))
    return scoped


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
    for _, event in await _scope_opz_events(db, start, end, company_ids, staff_id, factual_at):
        if event.first_visit:
            first += 1.0
        else:
            repeat += 1.0
    return first, repeat


async def _first_visit_count(
    db: AsyncSession,
    dr: DateRange,
    company_id: Optional[int],
    staff_id: Optional[StaffSelection],
    company_ids: Optional[list[int]],
    factual_at: Optional[datetime],
) -> int:
    """Completed visits of the period that were their client's first in the branch.

    A subset of `_completed_visit_counts`, so the rest of those visits are repeat ones.
    """
    first_days, on_first_day = _first_visit_join(dr, company_id, company_ids)
    count = (
        await db.execute(
            select(func.count(func.distinct(Appointment.id)))
            .select_from(Appointment)
            .join(first_days, on_first_day)
            .where(
                _appt_revenue_filters(
                    dr.start,
                    dr.end,
                    company_id,
                    staff_id,
                    allowed_company_ids=company_ids,
                    factual_at=factual_at,
                )
            )
        )
    ).scalar_one()
    return int(count or 0)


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
            first_visits = await _first_visit_count(db, dr, company_id, staff_id, company_ids, factual_at)
        else:
            # `administrator_company_id` is set only for an administrator, i.e. `staff_id` is an int.
            plan_start, plan_end = await _resolve_plan_period(db, dr.start, dr.end, [administrator_company_id])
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


def _widen_dependency(
    dependencies: dict[int, tuple[date, date]],
    company_id: int,
    event: OpzEvent,
) -> None:
    """Grow the company's span of visits the event rests on to include this event's."""
    dependency_start = min(event.last_visit_date, event.appointment_date)
    dependency_end = max(event.last_visit_date, event.appointment_date)
    current = dependencies.get(company_id)
    dependencies[company_id] = (
        min(current[0], dependency_start) if current else dependency_start,
        max(current[1], dependency_end) if current else dependency_end,
    )


async def fetch_opz_year_facts(
    db: AsyncSession,
    start: date,
    end: date,
    company_id: Optional[int],
    staff_id: Optional[StaffSelection],
    allowed_company_ids: Optional[list[int]] = None,
    factual_at: Optional[datetime] = None,
) -> dict[str, Any]:
    """Load OPZ once per branch, returning annual and monthly counts.

    Events are counted per anchor visit, so the months of a year sum to the year. `counts` and
    `monthly_counts` carry the manual top-up; `monthly_first_visit_counts` and
    `monthly_repeat_visit_counts` split the calculated events by the anchor visit and carry no
    top-up. `appointment_dependencies` is the span of visits the year's events rest on;
    `monthly_appointment_dependencies` is the same per event month, as
    `{year: {month: {company_id: (first, last)}}}`.
    """
    company_ids = await _appointment_company_ids(
        db, company_id, staff_id, allowed_company_ids
    )
    counts: dict[int, float] = defaultdict(float)
    monthly_counts: defaultdict[int, dict[int, float]] = defaultdict(lambda: defaultdict(float))
    monthly_first_visit_counts: defaultdict[int, dict[int, float]] = defaultdict(lambda: defaultdict(float))
    monthly_repeat_visit_counts: defaultdict[int, dict[int, float]] = defaultdict(lambda: defaultdict(float))
    appointment_dependencies: defaultdict[
        int, dict[int, tuple[date, date]]
    ] = defaultdict(dict)
    monthly_dependencies: defaultdict[
        int, defaultdict[int, dict[int, tuple[date, date]]]
    ] = defaultdict(lambda: defaultdict(dict))
    for item_company_id, event in await _scope_opz_events(db, start, end, company_ids, staff_id, factual_at):
        event_year = event.event_date.year
        event_month = event.event_date.month
        counts[event_year] += 1.0
        monthly_counts[event_year][event_month] += 1.0
        split_counts = monthly_first_visit_counts if event.first_visit else monthly_repeat_visit_counts
        split_counts[event_year][event_month] += 1.0
        _widen_dependency(appointment_dependencies[event_year], item_company_id, event)
        _widen_dependency(monthly_dependencies[event_year][event_month], item_company_id, event)
    # A staff filter counts events by one attribution, the barber of the visit, and a top-up
    # owned by an administrator would not reconcile with it. The branch and network scopes carry it.
    if staff_id is None:
        manual_months = await _manual_opz_by_month(db, start, end, company_ids, factual_at)
        for month_start, manual_value in manual_months.items():
            counts[month_start.year] += manual_value
            monthly_counts[month_start.year][month_start.month] += manual_value
    return {
        'counts': dict(counts),
        'monthly_counts': {year: dict(months) for year, months in monthly_counts.items()},
        'monthly_first_visit_counts': {year: dict(months) for year, months in monthly_first_visit_counts.items()},
        'monthly_repeat_visit_counts': {year: dict(months) for year, months in monthly_repeat_visit_counts.items()},
        'appointment_dependencies': {
            year: dict(values)
            for year, values in appointment_dependencies.items()
        },
        'monthly_appointment_dependencies': {
            year: {month: dict(values) for month, values in months.items()}
            for year, months in monthly_dependencies.items()
        },
    }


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
    read-only contract as _opz_events, stated because a dict of lists cannot enforce it.

    _admin_assigned_records and _admin_opz_events_by_created_appointments both
    call _admin_event_assignments for the same (company, staff segment, period) but with
    different event lists — this is the part of that call that does not depend on which
    events are being assigned, so it is fetched once per request instead of twice.
    Cached on the staff-id SET, not just company_id: a different admin roster (a
    different role segment in the same company/period) needs its own schedule rows.
    """
    cache: dict[tuple[Any, ...], tuple[ZoneInfo, dict[date, list[Any]]]] = db.info.setdefault(
        'admin_event_context', {}
    )
    cache_key = (company_id, tuple(ordered_staff_ids), start, end)
    cached = cache.get(cache_key)
    if cached is not None:
        return cached
    timezone_name = (await _company_timezone_names(db, [company_id])).get(company_id)
    timezone = _branch_timezone(timezone_name)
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
        schedules_by_date.setdefault(_coerce_date(row.date), []).append(row)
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
        local_moment = _local_event_moment(event.event_moment, timezone)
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
            or _schedule_slot_covers_local_moment(
                _coerce_date(schedule.date),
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


def _branch_timezone(value: str | None) -> ZoneInfo:
    try:
        return ZoneInfo(value or DEFAULT_BRANCH_TIMEZONE)
    except ZoneInfoNotFoundError:
        return ZoneInfo(DEFAULT_BRANCH_TIMEZONE)


def _local_event_moment(value: Optional[datetime], timezone: ZoneInfo) -> datetime | None:
    if value is None:
        return None
    source = value.replace(tzinfo=UTC) if value.tzinfo is None else value
    return source.astimezone(timezone).replace(tzinfo=None)


def _schedule_slot_covers_local_moment(
    schedule_date: date,
    slot_from: Any,
    slot_to: Any,
    local_moment: datetime,
) -> bool:
    start_time = _coerce_time(slot_from)
    end_time = _coerce_time(slot_to)
    if start_time is None or end_time is None:
        return False
    start_moment = datetime.combine(schedule_date, start_time)
    end_day = schedule_date + timedelta(days=1) if end_time <= start_time else schedule_date
    end_moment = datetime.combine(end_day, end_time)
    return start_moment <= local_moment < end_moment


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
            _coerce_date(row.date),
            _coerce_time(row.slot_from),
            _coerce_time(row.slot_to),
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
        local_moment = _local_event_moment(appointment.datetime, timezone)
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
            if _schedule_slot_covers_local_moment(
                schedule_date,
                slot_from,
                slot_to,
                local_moment,
            )
        }
        if covered_staff_ids:
            result[int(appointment.id)] = covered_staff_ids
    return result


def _month_slices(start: date, end: date) -> list[tuple[date, date]]:
    slices = []
    cursor = date(start.year, start.month, 1)
    while cursor <= end:
        month_end = date(cursor.year, cursor.month, monthrange(cursor.year, cursor.month)[1])
        slices.append((max(start, cursor), min(end, month_end)))
        cursor = month_end + timedelta(days=1)
    return slices


def _date_period_condition(column: Any, periods: list[tuple[date, date]]) -> Any:
    return or_(*[
        and_(column >= period_start, column <= period_end)
        for period_start, period_end in periods
    ])


def _staff_role_segments(
    start: date,
    end: date,
    role_periods_by_staff: dict[
        int,
        tuple[list[tuple[date, date]], list[tuple[date, date]]],
    ],
) -> list[tuple[date, date, dict[int, str]]]:
    """Merge adjacent months whose complete staff-role map is identical."""
    segments: list[tuple[date, date, dict[int, str]]] = []
    for slice_start, slice_end in _month_slices(start, end):
        categories = {
            staff_id: (
                'administrator'
                if any(
                    period_start <= slice_end and period_end >= slice_start
                    for period_start, period_end in periods[0]
                )
                else 'barber'
            )
            for staff_id, periods in role_periods_by_staff.items()
        }
        if segments and segments[-1][2] == categories:
            segments[-1] = (segments[-1][0], slice_end, categories)
        else:
            segments.append((slice_start, slice_end, categories))
    return segments


def _merge_date_periods(periods: list[tuple[date, date]]) -> list[tuple[date, date]]:
    merged: list[tuple[date, date]] = []
    for period_start, period_end in sorted(periods):
        if merged and period_start <= merged[-1][1] + timedelta(days=1):
            merged[-1] = (merged[-1][0], max(merged[-1][1], period_end))
        else:
            merged.append((period_start, period_end))
    return merged


async def _administrator_role_periods_by_company(
    db: AsyncSession,
    start: date,
    end: date,
    company_ids: list[int],
) -> dict[int, dict[int, list[tuple[date, date]]]]:
    # One request asks for the same window several times (overview, branch fact, network
    # fact), and every miss costs a Staff query plus the role-period queries. Safe while nothing writes the
    # tables the roles come from (`PlanMetric`, `PlanStaffInput`, `Staff`) and then re-reads
    # roles in the same session — a save that starts doing so must drop this entry.
    cache: dict[Any, Any] = db.info.setdefault('administrator_role_periods', {})
    cache_key = (start, end, tuple(sorted(int(company_id) for company_id in company_ids)))
    cached = cache.get(cache_key)
    if cached is not None:
        return cached
    plan_start, plan_end = _month_window(start, end)
    staff_rows = (
        await db.execute(
            select(Staff.id, Staff.name, Staff.position, Staff.company_id).where(
                Staff.company_id.in_(company_ids),
                _period_relevant_staff_clause(
                    start,
                    end,
                    plan_start,
                    plan_end,
                ),
            )
        )
    ).all()
    rows_by_company: dict[int, list[Any]] = defaultdict(list)
    for row in staff_rows:
        if is_service_staff_name(row.name):
            continue
        rows_by_company[int(row.company_id)].append(row)

    role_periods_by_company = await _staff_role_periods_by_company(
        db,
        start,
        end,
        {
            int(company_id): {
                int(row.id): row.position for row in rows_by_company.get(int(company_id), [])
            }
            for company_id in company_ids
        },
    )
    result: dict[int, dict[int, list[tuple[date, date]]]] = {
        company_id: {
            staff_id: admin_periods
            for staff_id, (admin_periods, _) in role_periods.items()
            if admin_periods
        }
        for company_id, role_periods in role_periods_by_company.items()
    }
    cache[cache_key] = result
    return result


RolePeriods = tuple[list[tuple[date, date]], list[tuple[date, date]]]


def _drop_role_period_caches(db: AsyncSession) -> None:
    db.info.pop('administrator_role_periods', None)
    db.info.pop('staff_role_periods', None)
    db.info.pop('staff_opz_segments', None)
    db.info.pop('current_month_administrator_keys', None)


async def _staff_role_periods_by_company(
    db: AsyncSession,
    start: date,
    end: date,
    positions_by_company: dict[int, dict[int, Optional[str]]],
) -> dict[int, dict[int, RolePeriods]]:
    """Resolve monthly administrator/master periods for staff of several branches in two queries.

    A member's periods depend only on their own plan rows and position, so each answer is kept in
    `db.info` per `(start, end, company, staff, position)` and a request that asks again — the
    network, branch and row views of Plan/fact all do — reads no tables. Safe while nothing
    writes `PlanMetric`/`PlanStaffInput` and then re-reads roles in the same session: a save that
    does so must drop `staff_role_periods`, as `save_plan_settings` does.
    """
    cache: dict[Any, RolePeriods] = db.info.setdefault('staff_role_periods', {})
    requested = {
        int(company_id): {int(staff_id): position for staff_id, position in current_positions.items()}
        for company_id, current_positions in positions_by_company.items()
    }
    unresolved = {
        company_id: {
            staff_id: position
            for staff_id, position in current_positions.items()
            if (start, end, company_id, staff_id, position) not in cache
        }
        for company_id, current_positions in requested.items()
    }
    unresolved = {company_id: staff for company_id, staff in unresolved.items() if staff}
    if unresolved:
        resolved = await _resolve_staff_role_periods(db, start, end, unresolved)
        for company_id, current_positions in unresolved.items():
            for staff_id, position in current_positions.items():
                cache[(start, end, company_id, staff_id, position)] = resolved[(company_id, staff_id)]
    # Copies: callers own what they get back, the cache keeps its own lists.
    return {
        company_id: {
            staff_id: tuple(list(periods) for periods in cache[(start, end, company_id, staff_id, position)])
            for staff_id, position in current_positions.items()
        }
        for company_id, current_positions in requested.items()
    }


async def _staff_role_periods_by_staff(
    db: AsyncSession,
    start: date,
    end: date,
    company_id: int,
    current_positions: dict[int, Optional[str]],
) -> dict[int, RolePeriods]:
    """`_staff_role_periods_by_company` for one branch."""
    resolved = await _staff_role_periods_by_company(
        db, start, end, {int(company_id): current_positions}
    )
    return resolved[int(company_id)]


async def _fired_staff_active_months(
    db: AsyncSession,
    months: list[tuple[date, date]],
    company_ids: list[int],
    staff_ids: list[int],
) -> dict[tuple[int, int], set[int]]:
    """Month indexes in which each fired employee of the request still belongs to the period.

    Same rule as everywhere (`_period_relevant_staff_clause`), asked per month; a fired employee is absent from
    the roles of the months after he left (or before he came) instead of taking a share of them. Employees who
    are not fired are not in the result: they keep a role in every month.
    """
    fired_rows = (
        await db.execute(
            select(Staff.company_id, Staff.id).where(
                Staff.id.in_(staff_ids), Staff.company_id.in_(company_ids), Staff.fired != 0
            )
        )
    ).all()
    if not fired_rows:
        return {}
    # No id list inside the branches: it would be bound once per month, and a window of the whole history
    # against a few hundred fired employees would run into the driver's limit on query parameters.
    active: dict[tuple[int, int], set[int]] = {(int(row.company_id), int(row.id)): set() for row in fired_rows}
    indexed_months = list(enumerate(months))
    for offset in range(0, len(indexed_months), FIRED_STAFF_MONTHS_PER_QUERY):
        traced = union_all(*[
            select(Staff.company_id, Staff.id, literal(index).label('month_index')).where(
                Staff.fired != 0,
                Staff.company_id.in_(company_ids),
                _period_relevant_staff_clause(month_start, month_end, *_month_window(month_start, month_end)),
            )
            for index, (month_start, month_end) in indexed_months[offset:offset + FIRED_STAFF_MONTHS_PER_QUERY]
        ])
        for row in (await db.execute(traced)).all():
            key = (int(row.company_id), int(row.id))
            if key in active:
                active[key].add(int(row.month_index))
    return active


async def _resolve_staff_role_periods(
    db: AsyncSession,
    start: date,
    end: date,
    positions_by_company: dict[int, dict[int, Optional[str]]],
) -> dict[tuple[int, int], RolePeriods]:
    plan_start, plan_end = _month_window(start, end)
    company_ids = sorted(positions_by_company)
    staff_ids = sorted({staff_id for positions in positions_by_company.values() for staff_id in positions})
    input_rows = (
        await db.execute(
            select(
                PlanStaffInput.company_id,
                PlanStaffInput.staff_id,
                PlanStaffInput.period_start,
                PlanStaffInput.period_end,
                PlanStaffInput.staff_category,
                PlanStaffInput.updated_at,
            ).where(
                PlanStaffInput.staff_id.in_(staff_ids),
                PlanStaffInput.company_id.in_(company_ids),
                PlanStaffInput.period_start <= plan_end,
                PlanStaffInput.period_end >= plan_start,
            )
        )
    ).all()
    metric_rows = (
        await db.execute(
            select(
                PlanMetric.company_id,
                PlanMetric.staff_id,
                PlanMetric.period_start,
                PlanMetric.period_end,
                PlanMetric.staff_category,
                PlanMetric.updated_at,
            ).where(
                PlanMetric.staff_id.in_(staff_ids),
                PlanMetric.company_id.in_(company_ids),
                PlanMetric.period_start <= plan_end,
                PlanMetric.period_end >= plan_start,
                PlanMetric.staff_category.in_(STAFF_CATEGORY_METRIC_CODES),
            )
        )
    ).all()
    # Keyed by branch too: a plan row filed under another branch than the one the staff row
    # belongs to must not count for it.
    input_by_staff: dict[tuple[int, int], list[Any]] = defaultdict(list)
    metric_by_staff: dict[tuple[int, int], list[Any]] = defaultdict(list)
    for row in input_rows:
        input_by_staff[(int(row.company_id), int(row.staff_id))].append(row)
    for row in metric_rows:
        metric_by_staff[(int(row.company_id), int(row.staff_id))].append(row)

    months = _month_slices(start, end)
    active_months = await _fired_staff_active_months(db, months, company_ids, staff_ids)

    resolved: dict[tuple[int, int], RolePeriods] = {}
    for company_id, current_positions in positions_by_company.items():
        for staff_id, position in current_positions.items():
            fallback = normalize_staff_category(position) or 'barber'
            categorized: list[tuple[date, date, str]] = []
            traced_months = active_months.get((company_id, staff_id))
            for month_index, (slice_start, slice_end) in enumerate(months):
                if traced_months is not None and month_index not in traced_months:
                    continue
                input_candidates = [
                    row for row in input_by_staff.get((company_id, staff_id), [])
                    if row.period_start <= slice_end and row.period_end >= slice_start
                    and row.staff_category in STAFF_CATEGORY_METRIC_CODES
                ]
                metric_candidates = [
                    row for row in metric_by_staff.get((company_id, staff_id), [])
                    if row.period_start <= slice_end and row.period_end >= slice_start
                ]
                candidates = metric_candidates or input_candidates
                selected = max(
                    candidates,
                    key=lambda row: row.updated_at,
                    default=None,
                )
                category = selected.staff_category if selected is not None else fallback
                if (
                    categorized
                    and categorized[-1][2] == category
                    # A month the fired employee sat out is a gap, not part of the run.
                    and categorized[-1][1] + timedelta(days=1) == slice_start
                ):
                    categorized[-1] = (categorized[-1][0], slice_end, category)
                else:
                    categorized.append((slice_start, slice_end, category))
            resolved[(company_id, staff_id)] = (
                [
                    (period_start, period_end)
                    for period_start, period_end, category in categorized
                    if category == 'administrator'
                ],
                [
                    (period_start, period_end)
                    for period_start, period_end, category in categorized
                    if category != 'administrator'
                ],
            )
    return resolved


def _local_moment(appointment_datetime: Any, timezone_name: str) -> Any:
    """The visit's wall-clock moment in the branch's own timezone."""
    return func.timezone(timezone_name, func.timezone('UTC', appointment_datetime))


def _postgres_administrator_schedule_condition(staff_id: int, timezone_name: str) -> Any:
    """Whether the administrator's shift covers the visit (an EXISTS over `StaffSchedule`). PostgreSQL only.

    SQL mirror of `_schedule_slot_covers_local_moment`; change both together. An overnight shift is matched by the
    morning it runs into, so the shift's day is pinned up front with `IN (day, day - 1)`: leaving the date inside
    the `OR` of the match made the predicate unusable for the planner.
    """
    schedule = StaffSchedule
    local_moment = _local_moment(Appointment.datetime, timezone_name)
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
    cache: dict[tuple[Any, ...], AdministratorServiceScope] = db.info.setdefault(
        'administrator_service_scopes',
        {},
    )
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
        await _staff_role_periods_by_staff(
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
        await _company_timezone_names(db, [company_id])
    ).get(company_id) or DEFAULT_BRANCH_TIMEZONE
    base_filters = _appt_revenue_filters(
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
            _branch_timezone(timezone_name).key,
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
        _branch_timezone(timezone_name),
        start,
        end,
    )

    def _inside(value: date, periods: list[tuple[date, date]]) -> bool:
        return any(period_start <= value <= period_end for period_start, period_end in periods)

    appointment_ids = frozenset(
        int(row.id)
        for row in appointment_rows
        if (
            _inside(_coerce_date(row.date), admin_periods)
            and int(staff_id) in scheduled.get(int(row.id), set())
        ) or (
            _inside(_coerce_date(row.date), master_periods)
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
    cache: dict[tuple, dict[str, Any]] = db.info.setdefault('staff_schedule_coverage', {})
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
    first_reportable_date = max(start, _coerce_date(reporting_start))
    # A branch that left the tenant stops being synced, so schedule coverage must not be
    # demanded past its last day — it would never arrive and the period would read partial.
    last_reportable_date = (
        min(end, _coerce_date(reporting_end)) if reporting_end is not None else end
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
                            _appt_revenue_filters(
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
        and _coerce_date(state.period_start) <= required_start
        and _coerce_date(state.period_end) >= last_reportable_date
    )) and not invalid_event_timestamps
    missing_sources = []
    if invalid_event_timestamps:
        missing_sources.append('appointments_detail')
    if not no_reportable_period and (
        state is None
        or _coerce_date(state.period_start) > required_start
        or _coerce_date(state.period_end) < last_reportable_date
    ):
        missing_sources.append(STAFF_SCHEDULE_SOURCE)
    return {
        'ready': covered,
        'required_start': required_start,
        'required_end': last_reportable_date,
        'covered_start': _coerce_date(state.period_start) if state is not None else None,
        'covered_end': _coerce_date(state.period_end) if state is not None else None,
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
                .join(ServiceLabel, _transaction_service_label_join())
                .where(
                    _appt_revenue_filters(start, end, company_id, factual_at=factual_at),
                    ServiceLabel.is_extra.is_(True),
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
    cache: dict[tuple[Any, ...], tuple[bool, dict[int, tuple[Any, ...]]]] = db.info.setdefault(
        'admin_assigned_records', {}
    )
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
    appointment_filters = [_appt_revenue_filters(start, end, company_id, factual_at=factual_at)]
    if barber_staff_ids:
        appointment_filters.append(Appointment.staff_id.in_(barber_staff_ids))

    columns = [Appointment.id, Appointment.date, Appointment.datetime, Appointment.created_user_id]
    stmt = select(*columns)
    if with_first_visits:
        first_days, on_first_day = _first_visit_join(DateRange(start, end), company_id, [company_id])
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
            event_date=_coerce_date(appointment.date),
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
    return _derive_metric_values(values, include_zero_derived=True, prefer_explicit=False)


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
                _appt_revenue_filters(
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

    service_branches = _service_revenue_union(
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

    sold_qty = func.sum(-func.coalesce(GoodTransaction.amount, 0.0))
    sold_sum = func.sum(func.coalesce(GoodTransaction.cost, 0.0))
    goods_rows = (
        await db.execute(
            select(
                GoodTransaction.master_id,
                func.coalesce(sold_qty, 0.0).label('qty'),
                func.coalesce(sold_sum, 0.0).label('revenue'),
            )
            .where(
                _goods_revenue_filters(
                    start, end, company_id, factual_at=factual_at
                ),
                cosmetics_goods_clause(),
            )
            .group_by(GoodTransaction.master_id)
        )
    ).all()
    goods_metrics_by_staff = {
        int(row.master_id): {
            'cosmo_qty': float(row.qty or 0.0),
            'cosmo_sum': float(row.revenue or 0.0),
        }
        for row in goods_rows
        if row.master_id is not None
    }

    group_titles = await _service_group_titles(db)
    title_expr = _kpi_service_title()
    service_group_rows = (
        await db.execute(
            select(
                Appointment.staff_id,
                _service_qty_sum(title_expr, group_titles['wax_qty']).label('wax_qty'),
                _service_qty_sum(title_expr, group_titles['camouflage_qty']).label('camouflage_qty'),
                _service_qty_sum(title_expr, group_titles['face_care_qty']).label('face_care_qty'),
                _service_qty_sum(title_expr, group_titles['head_care_qty']).label('head_care_qty'),
                func.coalesce(
                    func.sum(
                        case(
                            (ServiceLabel.is_extra.is_(True), func.coalesce(Transaction.amount, 0)),
                            else_=0,
                        )
                    ),
                    0,
                ).label('extra_services_qty'),
            )
            .select_from(Transaction)
            .join(Appointment, Appointment.id == Transaction.appointment_id)
            .outerjoin(ServiceCatalog, _transaction_service_catalog_join())
            .outerjoin(ServiceLabel, _transaction_service_label_join())
            .where(
                _appt_revenue_filters(
                    start, end, company_id, factual_at=factual_at
                )
            )
            .group_by(Appointment.staff_id)
        )
    ).all()
    service_groups_by_staff = {
        int(row.staff_id): {
            'wax_qty': float(row.wax_qty or 0.0),
            'camouflage_qty': float(row.camouflage_qty or 0.0),
            'face_care_qty': float(row.face_care_qty or 0.0),
            'head_care_qty': float(row.head_care_qty or 0.0),
            'extra_services_qty': float(row.extra_services_qty or 0.0),
        }
        for row in service_group_rows
        if row.staff_id is not None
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
            values.update(service_groups_by_staff.get(staff_id, {}))
        values.update(goods_metrics_by_staff.get(staff_id, {}))
        facts_by_staff[staff_id] = _derive_metric_values(
            values,
            include_zero_derived=True,
            prefer_explicit=False,
        )
    return facts_by_staff


async def _plan_metric_components_by_company(
    db: AsyncSession,
    start: date,
    end: date,
    company_ids: list[int],
) -> dict[int, dict[str, float]]:
    if not company_ids:
        return {}
    metric_codes = {metric['code'] for metric in PLAN_FACT_METRICS}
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
        company_id: _derive_metric_values(values, include_zero_derived=False)
        for company_id, values in out.items()
    }


async def _plan_rules_for_branch(
    db: AsyncSession,
    start: date,
    end: date,
    company_id: int,
) -> dict[str, float] | None:
    """Percent rules the branch plan was generated from, keyed by the metric code each one produces."""
    setting = await db.scalar(
        select(PlanBranchSetting).where(
            PlanBranchSetting.period_start == start,
            PlanBranchSetting.period_end == end,
            PlanBranchSetting.company_id == company_id,
        )
    )
    window = (await fetch_reporting_windows(db, [company_id])).get(company_id)
    if setting is None or (window is not None and not window.covers(end)):
        return None
    rules = {
        code: value
        for field, code in PLAN_RULE_METRIC_CODES.items()
        if (value := _setting_display_value(setting, field)) is not None
    }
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
    metric_codes = {metric['code'] for metric in PLAN_FACT_METRICS}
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
    branch_setting = await db.scalar(
        select(PlanBranchSetting).where(
            PlanBranchSetting.period_start == start,
            PlanBranchSetting.period_end == end,
            PlanBranchSetting.company_id == company_id,
        )
    )
    branch_values = {
        field: getattr(branch_setting, field, None)
        for field in BRANCH_SETTING_FIELDS
    }
    # The PlanMetric query above is cut by the window; input-derived values must follow it,
    # or a month the tenant does not own would keep its staff plans against a trimmed fact.
    window = (await fetch_reporting_windows(db, [company_id])).get(company_id)
    if window is None or window.covers(end):
        for row in input_rows:
            staff_id = int(row.staff_id)
            out.setdefault(staff_id, {}).update(
                _staff_metric_values_from_input(
                    {
                        'staff_category': row.staff_category,
                        **{
                            field: getattr(row, field, None)
                            for field in STAFF_INPUT_FIELDS
                        },
                    },
                    branch_values,
                )
            )
    categories: dict[int, str] = {
        int(row.staff_id): row.staff_category
        for row in input_rows
        if row.staff_category in STAFF_CATEGORY_METRIC_CODES
    }
    for row in rows:
        if row.staff_id is None:
            continue
        staff_id = int(row.staff_id)
        out.setdefault(staff_id, {})[row.metric_code] = float(row.value or 0)
        if row.staff_category in STAFF_CATEGORY_METRIC_CODES:
            categories[staff_id] = row.staff_category
    return {
        staff_id: _derive_metric_values(values, include_zero_derived=False)
        for staff_id, values in out.items()
    }, categories


def _countable_manual_months(
    start: date,
    end: date,
    factual_at: Optional[datetime] = None,
) -> set[date]:
    """Legacy month rows the period is allowed to count, keyed by the month's 1st day.

    Daily rows need no such set (see `_manual_row_counts`). A whole-month value cannot be split,
    so it counts only where a whole month is the honest answer: the period covers the
    month, or it reaches today while starting no later than the 1st of that month — the
    month-to-date view the dashboard opens with. A past week would otherwise import a whole
    month of top-ups into seven days; early in a month, month-to-date is genuinely a few days long.
    """
    today = factual_branch_date(factual_at)
    countable: set[date] = set()
    for month_start, month_end in _month_slices(
        date(start.year, start.month, 1),
        date(end.year, end.month, monthrange(end.year, end.month)[1]),
    ):
        covers_month = start <= month_start and end >= month_end
        month_to_date = (
            start <= month_start
            and month_start <= today <= month_end
            and end >= today
        )
        if covers_month or month_to_date:
            countable.add(month_start)
    return countable


def _manual_row_counts_clause(start: date, end: date, legacy_months: set[date]) -> Any:
    """SQL form of `_manual_row_counts`."""
    daily = and_(
        ManualFactMetric.period_start == ManualFactMetric.period_end,
        ManualFactMetric.period_start >= start,
        ManualFactMetric.period_start <= end,
    )
    if not legacy_months:
        return daily
    return or_(
        daily,
        and_(
            ManualFactMetric.period_start != ManualFactMetric.period_end,
            ManualFactMetric.period_start.in_(sorted(legacy_months)),
        ),
    )


def _manual_row_counts(row: Any, start: date, end: date, legacy_months: set[date]) -> bool:
    """Whether a stored manual value counts for the window [start, end].

    Editors write one row per day, so a daily row counts when its day lies in the window. Rows
    entered before that are whole months (`period_start != period_end`) and are indivisible, so
    they count only for the months in `legacy_months` (`_countable_manual_months`). The rule is
    the same for `reviews_qty` and `opz_qty`; the SQL twin is `_manual_row_counts_clause`.
    """
    period_start = _coerce_date(row.period_start)
    if period_start == _coerce_date(row.period_end):
        return start <= period_start <= end
    return period_start in legacy_months


async def _manual_fact_values_by_staff(
    db: AsyncSession,
    start: date,
    end: date,
    company_id: int,
    staff_ids: list[int],
    metric_code: str,
    legacy_months: set[date],
) -> dict[int, float]:
    """Manual facts of one branch's staff that count for the window (`_manual_row_counts`).

    `legacy_months` is decided once for the whole period, while the window here is a role segment
    of it. Segments are whole month slices, so keeping only the legacy months inside the segment
    lands each month in exactly one segment instead of in every segment its staff appears in.
    """
    if not staff_ids:
        return {}
    window_start, window_end = _month_window(start, end)
    segment_legacy = {month for month in legacy_months if window_start <= month <= window_end}
    stmt = (
        select(
            ManualFactMetric.staff_id,
            func.coalesce(func.sum(ManualFactMetric.value), 0.0).label('value'),
        )
        .where(
            _manual_row_counts_clause(start, end, segment_legacy),
            tuple_(ManualFactMetric.company_id, ManualFactMetric.staff_id).in_(
                [(company_id, staff_id) for staff_id in staff_ids]
            ),
            ManualFactMetric.metric_code == metric_code,
            reporting_window_clause(ManualFactMetric.company_id, ManualFactMetric.period_end),
        )
        .group_by(ManualFactMetric.company_id, ManualFactMetric.staff_id)
    )
    return {int(row.staff_id): float(row.value or 0.0) for row in (await db.execute(stmt)).all()}


async def _manual_fact_rows_for_role_periods(
    db: AsyncSession,
    role_periods_by_company: dict[int, dict[int, list[tuple[date, date]]]],
    metric_code: str,
    start: date,
    end: date,
    legacy_months: set[date],
) -> list[Any]:
    """Stored rows that count for the window, in periods in which the staff member was an administrator.

    Every surface that shows a manual fact reads it through this filter, so a value left
    behind by someone who stopped being an administrator cannot count on one screen and
    be missing on another.
    """
    pairs = [
        (company_id, staff_id)
        for company_id, staff_periods in role_periods_by_company.items()
        for staff_id in staff_periods
    ]
    if not pairs:
        return []
    rows = (
        await db.execute(
            select(
                ManualFactMetric.company_id,
                ManualFactMetric.staff_id,
                ManualFactMetric.period_start,
                ManualFactMetric.period_end,
                ManualFactMetric.value,
            ).where(
                _manual_row_counts_clause(start, end, legacy_months),
                tuple_(ManualFactMetric.company_id, ManualFactMetric.staff_id).in_(pairs),
                ManualFactMetric.metric_code == metric_code,
                reporting_window_clause(
                    ManualFactMetric.company_id,
                    ManualFactMetric.period_end,
                ),
            )
        )
    ).all()
    return [
        row for row in rows
        if _manual_row_counts(row, start, end, legacy_months)
        and any(
            role_start <= row.period_end and role_end >= row.period_start
            for role_start, role_end in role_periods_by_company
            .get(int(row.company_id), {})
            .get(int(row.staff_id), [])
        )
    ]


async def _manual_fact_values_for_role_periods(
    db: AsyncSession,
    role_periods_by_company: dict[int, dict[int, list[tuple[date, date]]]],
    metric_code: str,
    start: date,
    end: date,
    legacy_months: set[date],
) -> dict[int, float]:
    """Sum counting manual facts per branch over the administrator months only."""
    totals = {company_id: 0.0 for company_id in role_periods_by_company}
    for row in await _manual_fact_rows_for_role_periods(
        db, role_periods_by_company, metric_code, start, end, legacy_months
    ):
        totals[int(row.company_id)] = totals.get(int(row.company_id), 0.0) + float(row.value or 0.0)
    return totals


async def _manual_opz_scope_keys(
    db: AsyncSession,
    start: date,
    end: date,
    company_ids: list[int],
    legacy_months: set[date],
) -> list[tuple[int, int]]:
    """(branch, staff) pairs that carry a counting top-up in the window.

    Resolving administrator role periods costs queries per branch, so the dashboard first
    asks who has anything at all — an empty top-up then stays a single query, and a filled
    one only resolves the branches that actually hold a value.
    """
    if not company_ids:
        return []
    rows = (
        await db.execute(
            select(ManualFactMetric.company_id, ManualFactMetric.staff_id)
            .where(
                _manual_row_counts_clause(start, end, legacy_months),
                ManualFactMetric.company_id.in_(company_ids),
                ManualFactMetric.metric_code == OPZ_QTY_CODE,
                # A stored zero adds nothing, and the editor keeps writing them: counting it as a
                # value would make every branch resolve role periods to add 0.0.
                ManualFactMetric.value != 0,
            )
            .distinct()
        )
    ).all()
    return [(int(row.company_id), int(row.staff_id)) for row in rows]


async def _administrator_role_periods_for_keys(
    db: AsyncSession,
    start: date,
    end: date,
    keys: list[tuple[int, int]],
) -> dict[int, dict[int, list[tuple[date, date]]]]:
    """Administrator months of exactly the (branch, staff) pairs that hold a stored value."""
    selected_by_company: dict[int, set[int]] = {}
    for company_id, staff_id in keys:
        selected_by_company.setdefault(int(company_id), set()).add(int(staff_id))
    role_periods = await _administrator_role_periods_by_company(
        db, start, end, sorted(selected_by_company)
    )
    return {
        company_id: {
            sid: periods
            for sid, periods in staff_periods.items()
            if sid in selected_by_company.get(company_id, set())
        }
        for company_id, staff_periods in role_periods.items()
    }


async def _manual_opz_by_month(
    db: AsyncSession,
    start: date,
    end: date,
    company_ids: list[int],
    factual_at: Optional[datetime] = None,
) -> dict[date, float]:
    """Counting manual OPZ of the window, keyed by the 1st day of the month each row belongs to."""
    if not company_ids:
        return {}
    legacy_months = _countable_manual_months(start, end, factual_at)
    keys = await _manual_opz_scope_keys(db, start, end, company_ids, legacy_months)
    if not keys:
        return {}
    role_periods = await _administrator_role_periods_for_keys(db, start, end, keys)
    totals: dict[date, float] = {}
    for row in await _manual_fact_rows_for_role_periods(
        db, role_periods, OPZ_QTY_CODE, start, end, legacy_months
    ):
        month_start = _coerce_date(row.period_start).replace(day=1)
        totals[month_start] = totals.get(month_start, 0.0) + float(row.value or 0.0)
    return totals


async def _manual_opz_scope_total(
    db: AsyncSession,
    start: date,
    end: date,
    company_ids: list[int],
    staff_id: Optional[StaffSelection] = None,
    factual_at: Optional[datetime] = None,
) -> float:
    """Manual OPZ of a window, counted the way Plan/fact counts it for a branch.

    Administrator roles are resolved over the same window Plan/fact uses: the staff set depends
    on the window, and two windows would let the same row admit different administrators on the
    two screens. The Overview's baseline calls this with its previous window.

    A staff filter is left out on purpose: the calculated half of a filtered overview is
    attributed to the barber of the visit, so adding the administrator's top-up would
    produce a number that reconciles with neither their Plan/fact row nor the branch.
    """
    if staff_id is not None or not company_ids:
        return 0.0
    legacy_months = _countable_manual_months(start, end, factual_at)
    keys = await _manual_opz_scope_keys(db, start, end, company_ids, legacy_months)
    if not keys:
        return 0.0
    totals = await _manual_fact_values_for_role_periods(
        db,
        await _administrator_role_periods_for_keys(db, start, end, keys),
        OPZ_QTY_CODE,
        start,
        end,
        legacy_months,
    )
    return float(sum(totals.values()))


def _apply_manual_opz(fact: dict[str, float], manual_value: float) -> None:
    """Add the manual OPZ top-up to a fact block and re-derive its percentage.

    `_fact_metric_components()` derives `opz_pct` before the manual part is known, so the
    percentage has to follow the summed numerator — otherwise the branch shows a grown
    quantity next to the old share.
    """
    if not manual_value:
        return
    fact['opz_qty'] = float(fact.get('opz_qty') or 0.0) + float(manual_value)
    clients = float(fact.get('clients') or 0.0)
    fact['opz_pct'] = 100.0 * fact['opz_qty'] / clients if clients else 0.0


async def _resolve_plan_period(
    db: AsyncSession,
    start: date,
    end: date,
    company_ids: list[int],
) -> tuple[date, date]:
    if not company_ids:
        return start, end

    if start.year == end.year and start.month == end.month:
        month_start = date(start.year, start.month, 1)
        month_end = date(start.year, start.month, monthrange(start.year, start.month)[1])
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


def _metric_cells(
    plan_values: dict[str, float],
    fact_values: dict[str, float],
    metrics: tuple[dict[str, str], ...] = PLAN_FACT_METRICS,
) -> list[dict[str, Any]]:
    cells = []
    for metric in metrics:
        code = metric['code']
        fmt = metric['format']
        plan = _round_metric_value(plan_values.get(code), fmt)
        fact = _round_metric_value(fact_values.get(code, 0.0), fmt)
        remaining = None if plan is None else _round_metric_value(
            (plan or 0.0) - (fact or 0.0), fmt
        )
        if plan is None:
            completion_pct = None
        elif plan == 0:
            completion_pct = 100.0 if (fact or 0) >= 0 else None
        else:
            completion_pct = 100.0 * (fact or 0.0) / plan
        cells.append({
            'code': code,
            'plan': plan,
            'fact': fact,
            'remaining': remaining,
            'completion_pct': _round_metric_value(completion_pct, 'percent'),
            'status': _completion_status(completion_pct),
        })
    return cells


def _has_fact_values(fact_values: dict[str, float]) -> bool:
    return any(float(value or 0.0) != 0.0 for value in fact_values.values())


def _is_visible_staff_row(
    plan_values: dict[str, float],
    fact_values: dict[str, float],
    category: str,
) -> bool:
    """Show everyone who worked, plus everyone who was planned.

    A month without plans is not a month without employees: hiding staff whose plan is
    missing turned an unfilled plan into vanished barbers. A plan with zero clients is
    the explicit «does not work here this month» switch and still hides the row.
    Administrators stay listed regardless — they are the anchors event attribution
    distributes across, so an empty period must not drop them from the table.
    """
    return is_visible_staff_plan(plan_values) and (
        bool(plan_values)
        or _has_fact_values(fact_values)
        or category == 'administrator'
    )


def _metric_sets_payload() -> dict[str, list[dict[str, str]]]:
    return {
        'branch': list(PLAN_FACT_METRICS),
        **{
            category: list(metrics_for_category(category))
            for category in STAFF_CATEGORY_METRIC_CODES
        },
    }


def _metric_fact_value(group: dict[str, Any], code: str) -> float:
    for cell in group.get('metrics') or []:
        if cell.get('code') == code:
            return float(cell.get('fact') or 0.0)
    return 0.0


def _metric_fact_optional(group: dict[str, Any], code: str) -> float | None:
    for cell in group.get('metrics') or []:
        if cell.get('code') != code:
            continue
        value = cell.get('fact')
        return None if value is None else float(value or 0.0)
    return None


def _metric_plan_value(group: dict[str, Any], code: str) -> float | None:
    for cell in group.get('metrics') or []:
        if cell.get('code') == code:
            value = cell.get('plan')
            return None if value is None else float(value or 0.0)
    return None


STAFF_LEADERBOARD_LIMIT = 5


def _staff_leaderboards_payload(
    groups: list[dict[str, Any]],
    extra_revenue_by_staff: dict[int, float] | None = None,
    extra_revenue_available: bool = True,
    branch_groups: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Top-N staff leaderboards per metric, used by the ratings report."""
    extra_revenue_by_staff = extra_revenue_by_staff or {}
    branch_groups = branch_groups or []
    staff = [group for group in groups if group.get('staff_id') is not None]
    barbers = [group for group in staff if (group.get('category') or 'unknown') == 'barber']
    admins = [group for group in staff if (group.get('category') or 'unknown') == 'administrator']

    def share(value: float, total: float) -> Optional[float]:
        return _round_metric_value(100.0 * value / total, 'percent') if total else None

    def average(total: Optional[float], qty: Optional[float]) -> Optional[float]:
        if total is None or qty is None or qty <= 0:
            return None
        return _round_metric_value(total / qty, 'money')

    def identity(group: dict[str, Any]) -> dict[str, Any]:
        return {
            'staff': group.get('title'),
            'staff_id': group.get('staff_id'),
            'company_id': group.get('company_id'),
            'company_title': group.get('company_title'),
        }

    def top_rows(
        rows: list[dict[str, Any]],
        metric: str,
        *,
        eligibility=None,
    ) -> list[dict[str, Any]]:
        eligible = [
            row for row in rows
            if (
                eligibility(row)
                if eligibility is not None
                else row.get(metric) is not None and float(row.get(metric) or 0.0) > 0
            )
        ]
        eligible.sort(key=lambda row: (
            -float(row.get(metric) or 0.0),
            str(row.get('staff') or ''),
            str(row.get('company_title') or ''),
            int(row.get('company_id') or 0),
            int(row.get('staff_id') or 0),
        ))
        return eligible[:STAFF_LEADERBOARD_LIMIT]

    def extra_rows(
        source: list[dict[str, Any]],
        *,
        include_revenue: bool,
    ) -> list[dict[str, Any]]:
        total = sum(_metric_fact_value(group, 'extra_services_qty') for group in source)
        rows = []
        for group in source:
            qty = _metric_fact_optional(group, 'extra_services_qty')
            row = identity(group)
            row.update({
                'qty': _round_metric_value(qty, 'number'),
                'pct': _round_metric_value(
                    _metric_fact_optional(group, 'extra_services_pct'),
                    'percent',
                ),
            })
            if include_revenue:
                amount = (
                    _round_metric_value(extra_revenue_by_staff.get(group.get('staff_id'), 0.0), 'money')
                    if extra_revenue_available else None
                )
                row.update({
                    'sum': amount,
                    'avg': average(amount, qty),
                    'share_pct': share(qty or 0.0, total),
                })
            rows.append(row)
        return rows

    def cosmo_rows(source: list[dict[str, Any]]) -> list[dict[str, Any]]:
        total = sum(_metric_fact_value(group, 'cosmo_sum') for group in source)
        rows = []
        for group in source:
            amount = _metric_fact_value(group, 'cosmo_sum')
            revenue = _metric_fact_value(group, 'revenue')
            qty = _metric_fact_value(group, 'cosmo_qty')
            row = identity(group)
            row.update({
                'qty': _round_metric_value(qty, 'number'),
                'sum': _round_metric_value(amount, 'money'),
                'avg': average(amount, qty),
                'pct': share(amount, revenue),
                'share_pct': share(amount, total),
            })
            rows.append(row)
        return rows

    def opz_rows(source: list[dict[str, Any]]) -> list[dict[str, Any]]:
        rows = []
        for group in source:
            row = identity(group)
            row.update({
                'qty': _round_metric_value(_metric_fact_value(group, 'opz_qty'), 'number'),
                'pct': _round_metric_value(_metric_fact_value(group, 'opz_pct'), 'percent'),
            })
            rows.append(row)
        return rows

    def value_rows(source: list[dict[str, Any]], code: str, fmt: str) -> list[dict[str, Any]]:
        rows = []
        for group in source:
            row = identity(group)
            row['value'] = _round_metric_value(_metric_fact_value(group, code), fmt)
            rows.append(row)
        return rows

    def avg_check_rows(source: list[dict[str, Any]]) -> list[dict[str, Any]]:
        rows = []
        for group in source:
            row = identity(group)
            row.update({
                'value': _metric_fact_optional(group, 'avg_check_total'),
                'visits': _round_metric_value(_metric_fact_value(group, 'clients'), 'number'),
            })
            rows.append(row)
        return top_rows(
            rows,
            'value',
            eligibility=lambda row: float(row.get('visits') or 0.0) > 0 and row.get('value') is not None,
        )

    def avg_check_plan_rows(source: list[dict[str, Any]]) -> list[dict[str, Any]]:
        rows = []
        for group in source:
            plan = _metric_plan_value(group, 'avg_check_total')
            if plan is None or plan <= 0:
                continue
            fact = _metric_fact_value(group, 'avg_check_total')
            row = identity(group)
            row.update({
                'plan': _round_metric_value(plan, 'money'),
                'fact': _round_metric_value(fact, 'money'),
                'pct': _round_metric_value(100.0 * fact / plan, 'percent'),
            })
            rows.append(row)
        return top_rows(rows, 'pct', eligibility=lambda row: float(row.get('plan') or 0.0) > 0)

    extra_barber_rows = extra_rows(barbers, include_revenue=True)
    extra_admin_rows = extra_rows(admins, include_revenue=False)
    extra_barber_rankings = {
        metric: top_rows(extra_barber_rows, metric)
        for metric in ('qty', 'sum', 'pct', 'avg')
    }
    extra_admin_rankings = {
        metric: top_rows(extra_admin_rows, metric)
        for metric in ('qty', 'pct')
    }
    cosmo_barber_rows = cosmo_rows(barbers)
    cosmo_admin_rows = cosmo_rows(admins)
    cosmo_barber_rankings = {
        metric: top_rows(cosmo_barber_rows, metric) for metric in ('qty', 'sum', 'pct', 'avg')
    }
    # No 'pct' for administrators: it is a share of personal revenue, and they have no revenue metric.
    cosmo_admin_rankings = {
        metric: top_rows(cosmo_admin_rows, metric) for metric in ('qty', 'sum', 'avg')
    }
    opz_barber_rows = opz_rows(barbers)
    opz_admin_rows = opz_rows(admins)
    opz_barber_rankings = {metric: top_rows(opz_barber_rows, metric) for metric in ('qty', 'pct')}
    opz_admin_rankings = {metric: top_rows(opz_admin_rows, metric) for metric in ('qty', 'pct')}
    revenue_barber = top_rows(value_rows(barbers, 'revenue', 'money'), 'value')
    reviews_admin = top_rows(value_rows(admins, REVIEWS_QTY_CODE, 'number'), 'value')
    payload = {
        'extra_services_barber_rankings': extra_barber_rankings,
        'extra_services_admin': extra_admin_rankings['qty'],
        'extra_services_admin_rankings': extra_admin_rankings,
        'cosmo_barber_rankings': cosmo_barber_rankings,
        'cosmo_admin_rankings': cosmo_admin_rankings,
        'opz_barber_rankings': opz_barber_rankings,
        'opz_admin': opz_admin_rankings['qty'],
        'opz_admin_rankings': opz_admin_rankings,
        'reviews_admin': reviews_admin,
        'revenue_barber': revenue_barber,
        'avg_check_barber': avg_check_rows(barbers),
        'avg_check_plan_branch': avg_check_plan_rows(branch_groups),
        'avg_check_plan_staff': avg_check_plan_rows(barbers),
    }
    if not extra_revenue_available:
        payload['_partial_reasons'] = ['extra_service_revenue']
    return payload


def _goods_kpi_execution_payload(groups: list[dict[str, Any]]) -> list[dict[str, Any]]:
    metric_by_code = {metric['code']: metric for metric in PLAN_FACT_METRICS}
    out = []
    for code in GOODS_KPI_CODES:
        metric = metric_by_code[code]
        plan_values = [
            plan
            for plan in (_metric_plan_value(group, code) for group in groups)
            if plan is not None
        ]
        plan_raw = sum(plan_values) if plan_values else None
        fact_raw = sum(_metric_fact_value(group, code) for group in groups)
        cell = _metric_cells({code: plan_raw}, {code: fact_raw}, (metric,))[0]
        out.append({
            'code': code,
            'label': metric['label'],
            'format': metric['format'],
            **{key: value for key, value in cell.items() if key != 'code'},
        })
    return out


def _selected_staff_plan_payload(
    selected_staff: dict[str, Any] | None,
    groups: list[dict[str, Any]],
) -> dict[str, Any] | None:
    if not selected_staff:
        return None
    staff_id = int(selected_staff['id'])
    group = next((item for item in groups if item.get('staff_id') == staff_id), None)
    if group is None:
        return None
    cells_by_code = {cell['code']: cell for cell in group.get('metrics') or []}
    metrics = []
    for metric in metrics_for_category(group.get('category')):
        cell = cells_by_code.get(metric['code'], {})
        metrics.append({
            'code': metric['code'],
            'label': metric['label'],
            'format': metric['format'],
            'plan': cell.get('plan'),
            'fact': cell.get('fact'),
            'remaining': cell.get('remaining'),
            'completion_pct': cell.get('completion_pct'),
            'status': cell.get('status'),
            'calculation_scope': metric_scope_for_category(
                group.get('category'),
                metric['code'],
            ),
        })
    return {
        'company_id': group.get('company_id'),
        'staff_id': staff_id,
        'title': group.get('title') or selected_staff.get('name'),
        'position': group.get('position') or selected_staff.get('position'),
        'category': group.get('category'),
        'category_label': group.get('category_label'),
        'metrics': metrics,
    }


def _client_fact_diagnostics(branch_id: int, groups: list[dict[str, Any]]) -> list[dict[str, Any]]:
    barber_groups = [group for group in groups if group.get('category') == 'barber']
    admin_groups = [group for group in groups if group.get('category') == 'administrator']
    if not barber_groups or not admin_groups:
        return []

    barber_clients = sum(_metric_fact_value(group, 'clients') for group in barber_groups)
    admin_clients = sum(_metric_fact_value(group, 'clients') for group in admin_groups)
    if abs(barber_clients - admin_clients) <= 0.01:
        return []

    return [{
        'code': 'admin_barber_clients_mismatch',
        'severity': 'warning',
        'message': (
            'Сумма завершённых визитов в факте у администраторов не равна '
            'сумме завершённых визитов в факте у барберов'
        ),
        'company_id': branch_id,
        'barber_clients_fact': _round_half_up_int(barber_clients or 0.0),
        'administrator_clients_fact': _round_half_up_int(admin_clients or 0.0),
    }]


def _staff_category(staff_row: Any, plan_category: str | None, plan_values: dict[str, float] | None = None) -> str:
    if plan_category in STAFF_CATEGORY_METRIC_CODES:
        return plan_category
    category = normalize_staff_category(getattr(staff_row, 'position', None))
    if category in STAFF_CATEGORY_METRIC_CODES:
        return category
    return 'barber' if plan_values else 'unknown'


async def _admin_staff_ids_by_company(
    db: AsyncSession,
    plan_start: date,
    plan_end: date,
    company_ids: list[int],
) -> dict[int, list[int]]:
    """Administrators as Plan/fact sees them — the plan category wins over the position.

    This set drives the manual-fact editors and validates what they write. The reported
    numbers go through the monthly roles instead (`_administrator_role_periods_by_company`),
    which is what keeps a value out of the reports once its owner stops being an
    administrator; while plans are monthly the two agree.
    """
    if not company_ids:
        return {}
    staff_rows = (
        await db.execute(
            select(Staff.id, Staff.name, Staff.position, Staff.company_id)
            .where(
                Staff.company_id.in_(company_ids),
                _period_relevant_staff_clause(
                    plan_start,
                    plan_end,
                    plan_start,
                    plan_end,
                ),
            )
        )
    ).all()
    plan_rows = (
        await db.execute(
            select(PlanMetric.staff_id, PlanMetric.staff_category)
            .where(
                PlanMetric.period_start == plan_start,
                PlanMetric.period_end == plan_end,
                PlanMetric.company_id.in_(company_ids),
                PlanMetric.staff_id.is_not(None),
                PlanMetric.metric_code.in_({metric['code'] for metric in PLAN_FACT_METRICS}),
            )
            .distinct()
        )
    ).all()
    input_rows = (
        await db.execute(
            select(PlanStaffInput.staff_id, PlanStaffInput.staff_category).where(
                PlanStaffInput.period_start == plan_start,
                PlanStaffInput.period_end == plan_end,
                PlanStaffInput.company_id.in_(company_ids),
                PlanStaffInput.staff_id.is_not(None),
            )
        )
    ).all()
    plan_category_by_staff = {
        int(row.staff_id): row.staff_category
        for row in input_rows
        if row.staff_category in STAFF_CATEGORY_METRIC_CODES
    }
    plan_category_by_staff.update({
        int(row.staff_id): row.staff_category
        for row in plan_rows
        if row.staff_category in STAFF_CATEGORY_METRIC_CODES
    })

    out: dict[int, list[int]] = {int(company_id): [] for company_id in company_ids}
    for row in staff_rows:
        if is_service_staff_name(row.name):
            continue
        if _staff_category(row, plan_category_by_staff.get(int(row.id))) != 'administrator':
            continue
        out.setdefault(int(row.company_id), []).append(int(row.id))
    return {company_id: sorted(staff_ids) for company_id, staff_ids in out.items()}


def _counts_as_staff():
    """SQL for a `Staff` row that is a person of the branch, not a portal account's mirror.

    Portal owners, branch admins and managers get a synthetic `staff` row per branch
    (`portal_staff_sync`); it is an account, not a chair or a stand. Rows of `admin` and `barber`
    accounts stay staff by design.
    """
    return or_(Staff.position.is_(None), Staff.position.notin_(sorted(PORTAL_MIRROR_POSITIONS)))


def _period_relevant_staff_clause(
    start: date,
    end: date,
    plan_start: date,
    plan_end: date,
):
    """Staff the plan, the roles and the editors enumerate for a period: mirror rows never qualify.

    The one definition of «belongs to the period». `staff.fired` is the current flag, not history, so a fired
    employee belongs to every period he still left traces in (shift, plan, plan input, a completed visit or a non-zero
    manual fact)
    and to none after. A booking that never took place does not count:
    leftover future records of a fired employee must not keep him listed.
    """
    has_visit_in_period = exists(
        select(1).where(
            Appointment.staff_id == Staff.id,
            Appointment.company_id == Staff.company_id,
            Appointment.attendance == COMPLETED_ATTENDANCE,
            Appointment.date >= start,
            Appointment.date <= end,
            # Leftover test records and a later owner's visits are not this tenant's result.
            reporting_window_clause(Appointment.company_id, Appointment.date),
        )
    )
    has_schedule_in_period = exists(
        select(1).where(
            StaffSchedule.staff_id == Staff.id,
            StaffSchedule.company_id == Staff.company_id,
            StaffSchedule.date <= end,
            # The day before the period counts only for a shift running over midnight into it.
            or_(
                StaffSchedule.date >= start,
                and_(StaffSchedule.date == start - timedelta(days=1), StaffSchedule.slot_to <= StaffSchedule.slot_from),
            ),
        )
    )
    has_plan_in_period = exists(
        select(1).where(
            PlanMetric.staff_id == Staff.id,
            PlanMetric.company_id == Staff.company_id,
            PlanMetric.period_start <= plan_end,
            PlanMetric.period_end >= plan_start,
        )
    )
    has_plan_input_in_period = exists(
        select(1).where(
            PlanStaffInput.staff_id == Staff.id,
            PlanStaffInput.company_id == Staff.company_id,
            PlanStaffInput.period_start <= plan_end,
            PlanStaffInput.period_end >= plan_start,
        )
    )
    # An entered value is the employee's result and a trace of work in itself; whether it is counted is still
    # decided by the reporting window and the manual-fact counting rule, not here.
    has_manual_fact_in_period = exists(
        select(1).where(
            ManualFactMetric.staff_id == Staff.id,
            ManualFactMetric.company_id == Staff.company_id,
            ManualFactMetric.value != 0,
            # A daily row by its day; a whole-month row only when the period covers the month, as it is
            # counted (`_countable_manual_months`): a week of the month would otherwise keep him for it.
            ManualFactMetric.period_end >= start,
            ManualFactMetric.period_start <= end,
            or_(
                ManualFactMetric.period_start == ManualFactMetric.period_end,
                and_(ManualFactMetric.period_start >= start, ManualFactMetric.period_end <= end),
            ),
            reporting_window_clause(ManualFactMetric.company_id, ManualFactMetric.period_end),
        )
    )
    return and_(
        _counts_as_staff(),
        or_(
            Staff.fired == 0,
            has_visit_in_period,
            has_manual_fact_in_period,
            has_schedule_in_period,
            has_plan_in_period,
            has_plan_input_in_period,
        ),
    )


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
            _period_relevant_staff_clause(start, end, plan_start, plan_end),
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
) -> tuple[list[Any], dict[int, dict[str, float]], dict[int, str], dict[int, Any]]:
    """Staff, plan categories and monthly role periods of one branch.

    Plan/fact rows and the additional-OPZ editor must spread the same events over the
    same people, so both read the branch staff through this one helper.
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
        categories_by_staff_id[sid] = _staff_category(staff, categories_by_staff.get(sid), plan_values)

    role_periods_by_staff = await _staff_role_periods_by_staff(
        db,
        start,
        end,
        branch_id,
        {
            int(staff.id): getattr(staff, 'position', None)
            for staff in staff_rows
        },
    )
    return staff_rows, plans_by_staff, categories_by_staff_id, role_periods_by_staff


def _segment_staff_by_category(
    staff_ids: list[int],
    segment_categories: dict[int, str],
) -> tuple[list[int], list[int]]:
    """Split one role segment's staff into administrators and barbers."""
    admin_staff_ids = [sid for sid in staff_ids if segment_categories.get(sid) == 'administrator']
    barber_staff_ids = [sid for sid in staff_ids if segment_categories.get(sid) == 'barber']
    return admin_staff_ids, barber_staff_ids


async def _admin_opz_by_staff_for_period(
    db: AsyncSession,
    start: date,
    end: date,
    plan_start: date,
    plan_end: date,
    branch_id: int,
    factual_at: Optional[datetime] = None,
) -> dict[int, float]:
    """Calculated OPZ per administrator, exactly as the Plan/fact staff rows count it.

    The barber filter and the role segments are part of the result: an event anchored on
    a barber the branch no longer lists never reaches an administrator row, so a column
    that skipped them would offer a larger baseline than the fact it is added to.
    """
    factual_at = factual_at or factual_now()
    staff_rows, _, _, role_periods_by_staff = await _branch_staff_role_context(
        db, start, end, plan_start, plan_end, branch_id
    )
    staff_ids = [int(row.id) for row in staff_rows]
    if not staff_ids:
        return {}
    user_id_by_staff: dict[int, Optional[int]] = {
        int(staff.id): getattr(staff, 'user_id', None) for staff in staff_rows
    }
    opz_events = await _opz_events(db, start, end, branch_id, factual_at=factual_at)
    totals: dict[int, float] = {}
    for segment_start, segment_end, segment_categories in _staff_role_segments(
        start,
        end,
        role_periods_by_staff,
    ):
        admin_staff_ids, barber_staff_ids = _segment_staff_by_category(staff_ids, segment_categories)
        if not admin_staff_ids:
            continue
        segment_events = [event for event in opz_events if segment_start <= event.event_date <= segment_end]
        counts = await _admin_opz_by_created_appointments(
            db,
            segment_start,
            segment_end,
            branch_id,
            admin_staff_ids,
            user_id_by_staff,
            barber_staff_ids or None,
            opz_events=segment_events,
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
    cache: dict[tuple[Any, ...], tuple[_StaffOpzSegment, ...]] = db.info.setdefault('staff_opz_segments', {})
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
    staff_rows, _, _, role_periods_by_staff = await _branch_staff_role_context(
        db, start, end, plan_start, plan_end, branch_id
    )
    staff_ids = [int(row.id) for row in staff_rows]
    if staff_id not in staff_ids:
        return ()
    user_id_by_staff: dict[int, Optional[int]] = {
        int(staff.id): getattr(staff, 'user_id', None) for staff in staff_rows
    }
    opz_events = await _opz_events(db, start, end, branch_id, factual_at=factual_at)
    segments = []
    for segment_start, segment_end, segment_categories in _staff_role_segments(start, end, role_periods_by_staff):
        segment_events = [event for event in opz_events if segment_start <= event.event_date <= segment_end]
        if segment_categories.get(staff_id) != 'administrator':
            segments.append(_StaffOpzSegment(
                segment_start,
                segment_end,
                tuple(event for event in segment_events if event.barber_staff_id == staff_id),
                None,
            ))
            continue
        admin_staff_ids, barber_staff_ids = _segment_staff_by_category(staff_ids, segment_categories)
        events_by_admin = await _admin_opz_events_by_created_appointments(
            db,
            segment_start,
            segment_end,
            branch_id,
            admin_staff_ids,
            user_id_by_staff,
            barber_staff_ids or None,
            opz_events=segment_events,
        )
        records = await _admin_assigned_records(
            db,
            segment_start,
            segment_end,
            branch_id,
            admin_staff_ids,
            user_id_by_staff,
            barber_staff_ids or None,
            factual_at,
            with_first_visits=True,
        )
        segments.append(
            _StaffOpzSegment(segment_start, segment_end, tuple(events_by_admin[staff_id]), records[staff_id])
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
        first_visits += await _first_visit_count(db, segment_range, branch_id, staff_id, [branch_id], factual_at)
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
        plan_start, plan_end = await _resolve_plan_period(db, window.start, window.end, [branch_id])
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
    plan_start, plan_end = await _resolve_plan_period(db, start, end, [branch_id])
    days: defaultdict[date, list[int]] = defaultdict(lambda: [0, 0])
    for segment in await _staff_opz_segments(db, start, end, plan_start, plan_end, branch_id, staff_id, factual_at):
        for event in segment.events:
            days[event.event_date][0] += 1
        if segment.records is not None:
            for record in segment.records:
                days[_coerce_date(record.date)][1] += 1
            continue
        rows = await db.execute(
            select(Appointment.date, func.count(func.distinct(Appointment.id)))
            .where(_appt_revenue_filters(segment.start, segment.end, branch_id, staff_id, factual_at=factual_at))
            .group_by(Appointment.date)
        )
        for day, visits in rows.all():
            days[_coerce_date(day)][1] += int(visits or 0)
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
    staff_rows, plans_by_staff, categories_by_staff_id, role_periods_by_staff = (
        await _branch_staff_role_context(db, start, end, plan_start, plan_end, branch_id)
    )
    staff_ids = [int(row.id) for row in staff_rows]

    user_id_by_staff: dict[int, Optional[int]] = {
        int(staff.id): getattr(staff, 'user_id', None) for staff in staff_rows
    }
    if opz_events is None:
        opz_events = await _opz_events(
            db, start, end, branch_id, factual_at=factual_at
        )
    # The legacy month set is decided once for the whole period: a role segment is a slice of it,
    # and deciding per slice would let a partial period claim a whole month after all.
    legacy_manual_months = _countable_manual_months(start, end, factual_at)
    fact_components_by_staff: dict[int, list[dict[str, float]]] = {
        sid: [] for sid in staff_ids
    }
    for segment_start, segment_end, segment_categories in _staff_role_segments(
        start,
        end,
        role_periods_by_staff,
    ):
        admin_staff_ids, barber_staff_ids = _segment_staff_by_category(staff_ids, segment_categories)
        admin_clients_by_staff = await _admin_clients_by_finished_appointments(
            db,
            segment_start,
            segment_end,
            branch_id,
            admin_staff_ids,
            user_id_by_staff,
            barber_staff_ids or None,
            factual_at=factual_at,
        )
        segment_opz_events = [event for event in opz_events if segment_start <= event.event_date <= segment_end]
        admin_opz_by_staff = await _admin_opz_by_created_appointments(
            db,
            segment_start,
            segment_end,
            branch_id,
            admin_staff_ids,
            user_id_by_staff,
            barber_staff_ids or None,
            opz_events=segment_opz_events,
        )
        admin_extra_metrics_by_staff = await _admin_extra_services_by_staff(
            db,
            segment_start,
            segment_end,
            branch_id,
            admin_staff_ids,
            user_id_by_staff,
            barber_staff_ids or None,
            factual_at=factual_at,
        )
        admin_review_facts_by_staff = await _manual_fact_values_by_staff(
            db,
            segment_start,
            segment_end,
            branch_id,
            admin_staff_ids,
            REVIEWS_QTY_CODE,
            legacy_manual_months,
        )
        admin_manual_opz_by_staff = await _manual_fact_values_by_staff(
            db,
            segment_start,
            segment_end,
            branch_id,
            admin_staff_ids,
            OPZ_QTY_CODE,
            legacy_manual_months,
        )
        segment_facts = await _staff_fact_components_by_branch(
            db,
            segment_start,
            segment_end,
            branch_id,
            staff_ids,
            segment_categories,
            admin_clients_by_staff,
            admin_opz_by_staff,
            admin_extra_metrics_by_staff,
            admin_review_facts_by_staff,
            admin_manual_opz_by_staff,
            segment_opz_events,
            factual_at,
        )
        for sid, values in segment_facts.items():
            fact_components_by_staff.setdefault(sid, []).append(values)
    facts_by_staff = {
        sid: _sum_metric_components(component_rows)
        for sid, component_rows in fact_components_by_staff.items()
    }

    if not include_all_staff:
        staff_rows = [
            staff for staff in staff_rows
            if _is_visible_staff_row(
                plans_by_staff.get(int(staff.id), {}),
                facts_by_staff.get(int(staff.id), {}),
                categories_by_staff_id[int(staff.id)],
            )
        ]

    groups: list[dict[str, Any]] = []
    for staff in staff_rows:
        sid = int(staff.id)
        plan_values = plans_by_staff.get(sid, {})
        category = categories_by_staff_id[sid]
        metrics = metrics_for_category(category)
        metric_cells = _metric_cells(
            plan_values,
            facts_by_staff.get(sid, {}),
            metrics,
        )
        for cell in metric_cells:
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
            'scope': 'staff',
            'category': category,
            'category_label': STAFF_CATEGORY_LABELS.get(category, STAFF_CATEGORY_LABELS['unknown']),
            'metrics': metric_cells,
        })
    if staff_id is not None:
        return [group for group in groups if group.get('staff_id') == staff_id]
    return groups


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
    cache: dict[tuple[date, int], tuple[Optional[int], Optional[str]]] = db.info.setdefault('staff_positions', {})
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
    allowed = await _resolve_allowed_company_ids(db, allowed_company_ids, force_allowed)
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
            _counts_as_staff(),
            or_(
                _period_relevant_staff_clause(start, end, *_month_window(start, end))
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
        stmt = stmt.where(_staff_match(Staff.id, staff_id))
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
        # A level needs both its id (the filter) and its title (the label), and the title must read as a barber: the
        # same rule `staff_ids_for_levels` applies, so an option never stands for people the Overview group omits.
        # A mixed person who ends the period as an administrator has none: «Администратор» is not a barber level.
        has_level = (
            category in ('barber', 'mixed')
            and position_id is not None
            and level_key(position_title)
            and normalize_staff_category(position_title) == 'barber'
        )
        items.append({
            'id': row.id,
            'name': row.name,
            'position': row.position,
            'position_id': position_id,
            'level': {'key': level_key(position_title), 'title': position_title} if has_level else None,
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
    """The barbers an Overview level filter stands for, and the titles of the levels that matched.

    Members are the staff of the request's branch scope (`company_id` / `allowed_company_ids`, resolved like the
    Overview's own) that are people, not portal mirror rows, waitlist or administrator placeholders, whose position
    id as of the period `end` (`_staff_positions_for_period`) is in `position_ids` and whose position title reads as
    a barber, never an administrator. Fired people are members too, when they resolve into the set: their visits
    in the period are real. A person without a monthly snapshot falls back to the current `staff.position_id`.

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
            select(Staff.id, Staff.name).where(Staff.company_id.in_(scope_ids), _counts_as_staff()).order_by(Staff.id)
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
        if position_id not in position_ids or normalize_staff_category(title) != 'barber':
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

    A fired member without a completed visit (the Overview's own definition, `_appt_revenue_filters`) contributes
    nothing to the figures, so he is not counted. One query for the whole group.
    """
    if not members:
        return 0
    completed_visit = exists().where(
        Appointment.staff_id == Staff.id,
        _appt_revenue_filters(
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
    (`_staff_role_periods_by_company`), in one batched call; without a period it is the position alone.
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
    resolved = await _staff_role_periods_by_company(db, start, end, positions)
    return {
        (company_id, staff_id): (
            'mixed' if admin_periods and master_periods else 'administrator' if admin_periods else 'barber'
        )
        for company_id, by_staff in resolved.items()
        for staff_id, (admin_periods, master_periods) in by_staff.items()
    }


def _plan_month_range(month: str) -> tuple[date, date]:
    raw = str(month or '').strip()
    try:
        parsed = datetime.strptime(raw, '%Y-%m')
    except ValueError:
        raise ValueError('month must be in YYYY-MM format') from None
    start = date(parsed.year, parsed.month, 1)
    return start, date(parsed.year, parsed.month, monthrange(parsed.year, parsed.month)[1])


def _month_value(period_start: date) -> str:
    return f'{period_start.year:04d}-{period_start.month:02d}'


def _month_window(start: date, end: date) -> tuple[date, date]:
    """Widen a period to the full months it touches."""
    return (
        date(start.year, start.month, 1),
        date(end.year, end.month, monthrange(end.year, end.month)[1]),
    )


def _parse_setting_number(value: Any, field: str, *, percent: bool = False) -> float | None:
    if value is None or value == '':
        return None
    if isinstance(value, str):
        normalized = value.strip().replace('\xa0', '').replace(' ', '').replace('%', '')
        if not normalized:
            return None
        normalized = normalized.replace(',', '.')
        try:
            number = float(normalized)
        except ValueError:
            raise ValueError(f'{field} must be a number') from None
    else:
        try:
            number = float(value)
        except (TypeError, ValueError):
            raise ValueError(f'{field} must be a number') from None
    if not math.isfinite(number):
        raise ValueError(f'{field} must be a finite number')
    if percent:
        if number < 1 or number > 100:
            raise ValueError(f'{field} must be between 1 and 100')
        return number / 100.0
    if number < 0:
        raise ValueError(f'{field} cannot be negative')
    if number > MAX_INPUT_VALUE:
        raise ValueError(f'{field} cannot exceed {MAX_INPUT_VALUE:.0f}')
    return number


def _plan_staff_category(position: Any, fallback: Any = None) -> str:
    category = normalize_staff_category(fallback) or normalize_staff_category(position)
    return category if category == 'administrator' else 'barber'


def _setting_has_values(values: dict[str, float | None], fields: tuple[str, ...]) -> bool:
    return any(values.get(field) is not None for field in fields)


def _setting_display_value(setting: PlanBranchSetting | None, field: str) -> float | None:
    """A stored branch setting as the editor shows it: percent fields as percents, not fractions."""
    if setting is None:
        return None
    value = getattr(setting, field, None)
    if field in PERCENT_SETTING_FIELDS and value is not None:
        value = float(value) * 100.0
    return _round_optional(value)


def _payload_branch_setting(branch: dict[str, Any], setting: PlanBranchSetting | None) -> dict[str, Any]:
    values = {field: _setting_display_value(setting, field) for field in BRANCH_SETTING_FIELDS}
    return {
        'company_id': int(branch['id']),
        'company_title': branch['title'],
        **values,
        'updated_at': setting.updated_at.isoformat() if setting is not None else None,
    }


def _payload_staff_input(staff: dict[str, Any], item: PlanStaffInput | None) -> dict[str, Any]:
    category = (
        item.staff_category
        if item is not None and item.staff_category in STAFF_CATEGORY_METRIC_CODES
        else _plan_staff_category(staff.get('position'))
    )
    return {
        'company_id': int(staff['company_id']),
        'company_title': staff.get('company_title'),
        'staff_id': int(staff['id']),
        'staff_name': staff.get('name'),
        'position': staff.get('position'),
        'user_id': staff.get('user_id'),
        'is_active': staff.get('is_active', True),
        'staff_category': category if category in STAFF_CATEGORY_METRIC_CODES else 'barber',
        'clients': _round_metric_value(item.clients, 'number') if item is not None else None,
        'avg_check_total': _round_optional(item.avg_check_total) if item is not None else None,
        'reviews_qty': _round_metric_value(item.reviews_qty, 'number') if item is not None else None,
        'cosmo_qty': _round_metric_value(item.cosmo_qty, 'number') if item is not None else None,
        'extra_services_qty': (
            _round_metric_value(item.extra_services_qty, 'number') if item is not None else None
        ),
        'extra_services_pct': _round_optional(item.extra_services_pct) if item is not None else None,
        'updated_at': item.updated_at.isoformat() if item is not None else None,
    }


async def _plan_settings_snapshot(
    db: AsyncSession,
    period_start: date,
    period_end: date,
    company_ids: Optional[list[int]] = None,
) -> tuple[dict[int, PlanBranchSetting], dict[int, PlanStaffInput]]:
    branch_conditions = [
        PlanBranchSetting.period_start == period_start,
        PlanBranchSetting.period_end == period_end,
    ]
    staff_conditions = [
        PlanStaffInput.period_start == period_start,
        PlanStaffInput.period_end == period_end,
    ]
    legacy_conditions = [
        PlanMetric.period_start == period_start,
        PlanMetric.period_end == period_end,
        PlanMetric.staff_id.is_not(None),
        PlanMetric.metric_code.in_(STAFF_INPUT_FIELDS),
    ]
    if company_ids is not None:
        branch_conditions.append(PlanBranchSetting.company_id.in_(company_ids))
        staff_conditions.append(PlanStaffInput.company_id.in_(company_ids))
        legacy_conditions.append(PlanMetric.company_id.in_(company_ids))
    branch_rows = (
        await db.execute(
            select(PlanBranchSetting).where(*branch_conditions)
        )
    ).scalars().all()
    staff_rows = (
        await db.execute(
            select(PlanStaffInput).where(*staff_conditions)
        )
    ).scalars().all()
    staff_by_id = {int(row.staff_id): row for row in staff_rows}
    legacy_metric_rows = (
        await db.execute(
            select(PlanMetric).where(*legacy_conditions)
        )
    ).scalars().all()
    legacy_values: dict[int, dict[str, float]] = {}
    legacy_meta: dict[int, PlanMetric] = {}
    for row in legacy_metric_rows:
        staff_id = int(row.staff_id)
        if staff_id in staff_by_id:
            continue
        legacy_values.setdefault(staff_id, {})[row.metric_code] = float(row.value)
        current = legacy_meta.get(staff_id)
        if current is None or row.updated_at > current.updated_at:
            legacy_meta[staff_id] = row
    position_by_staff = {
        int(row.id): row.position
        for row in (
            await db.execute(
                select(Staff.id, Staff.position).where(Staff.id.in_(list(legacy_values)))
            )
        ).all()
    }
    for staff_id, values in legacy_values.items():
        meta = legacy_meta[staff_id]
        staff_by_id[staff_id] = PlanStaffInput(
            period_start=period_start,
            period_end=period_end,
            company_id=int(meta.company_id),
            staff_id=staff_id,
            staff_category=(
                meta.staff_category
                if meta.staff_category in STAFF_CATEGORY_METRIC_CODES
                else _plan_staff_category(position_by_staff.get(staff_id))
            ),
            updated_at=meta.updated_at,
            **values,
        )
    return (
        {int(row.company_id): row for row in branch_rows},
        staff_by_id,
    )


def _staff_metric_values_from_input(
    staff_input: dict[str, Any],
    branch_setting: dict[str, float | None],
) -> dict[str, float]:
    category = staff_input.get('staff_category')
    clients = float(staff_input.get('clients') or 0.0)
    avg_check = float(staff_input.get('avg_check_total') or 0.0)
    reviews_qty = float(staff_input.get('reviews_qty') or 0.0)
    cosmo_qty_input = float(staff_input.get('cosmo_qty') or 0.0)
    extra_services_qty = staff_input.get('extra_services_qty')
    extra_services_pct = staff_input.get('extra_services_pct')
    cosmo_price = float(branch_setting.get('cosmo_price') or 0.0)

    if category == 'administrator':
        values: dict[str, float] = {}
        if clients > 0:
            values['clients'] = _round_half_up_int(clients)
        if reviews_qty > 0:
            values[REVIEWS_QTY_CODE] = _round_half_up_int(reviews_qty)
        if cosmo_qty_input > 0:
            rounded_cosmo = _round_half_up_int(cosmo_qty_input)
            values['cosmo_qty'] = rounded_cosmo
            values['cosmo_sum'] = rounded_cosmo * cosmo_price
        if clients > 0 and branch_setting.get('opz_pct') is not None:
            values['opz_qty'] = _round_half_up_int(clients * float(branch_setting['opz_pct']))
        if extra_services_qty is not None:
            values['extra_services_qty'] = _round_half_up_int(float(extra_services_qty))
        if extra_services_pct is not None:
            values['extra_services_pct'] = float(extra_services_pct)
        return values

    if clients <= 0 or avg_check <= 0:
        return {}

    wax_qty = _round_half_up_int(clients * float(branch_setting.get('wax_pct') or 0.0))
    head_care_qty = _round_half_up_int(clients * float(branch_setting.get('head_care_pct') or 0.0))
    face_care_qty = _round_half_up_int(clients * float(branch_setting.get('face_care_pct') or 0.0))
    camouflage_qty = _round_half_up_int(clients * float(branch_setting.get('camouflage_pct') or 0.0))
    cosmo_qty = _round_half_up_int(clients * float(branch_setting.get('cosmo_pct') or 0.0))
    opz_qty = _round_half_up_int(clients * float(branch_setting.get('opz_pct') or 0.0))
    return {
        'revenue': clients * avg_check,
        'avg_check_total': avg_check,
        'clients': _round_half_up_int(clients),
        'wax_qty': wax_qty,
        'head_care_qty': head_care_qty,
        'face_care_qty': face_care_qty,
        'camouflage_qty': camouflage_qty,
        'cosmo_qty': cosmo_qty,
        'cosmo_sum': cosmo_qty * cosmo_price,
        'opz_qty': opz_qty,
        'extra_services_qty': wax_qty + head_care_qty + face_care_qty + camouflage_qty,
    }


def _branch_metric_values_from_staff(
    staff_metric_rows: list[tuple[str, dict[str, float]]],
) -> dict[str, float]:
    values: dict[str, float] = {}
    for category, metrics in staff_metric_rows:
        if category == 'barber':
            for code in (
                'revenue',
                'clients',
                'wax_qty',
                'head_care_qty',
                'face_care_qty',
                'camouflage_qty',
                'cosmo_qty',
                'cosmo_sum',
                'opz_qty',
                'extra_services_qty',
            ):
                if code in metrics:
                    values[code] = values.get(code, 0.0) + float(metrics[code] or 0.0)
        elif category == 'administrator' and REVIEWS_QTY_CODE in metrics:
            values[REVIEWS_QTY_CODE] = values.get(REVIEWS_QTY_CODE, 0.0) + float(metrics[REVIEWS_QTY_CODE] or 0.0)
    return _derive_metric_values(values, include_zero_derived=False, prefer_explicit=False)


def _metric_preview(metrics: dict[str, float]) -> list[dict[str, Any]]:
    cells = []
    for metric in PLAN_FACT_METRICS:
        value = metrics.get(metric['code'])
        if value is None:
            continue
        cells.append({
            'code': metric['code'],
            'label': metric['label'],
            'format': metric['format'],
            'value': _round_metric_value(value, metric['format']),
        })
    return cells


def _calculate_plan_settings_metrics(
    branches: list[dict[str, Any]],
    staff_inputs: list[dict[str, Any]],
) -> tuple[dict[int, dict[str, float]], dict[int, dict[str, float]]]:
    branch_settings = {int(branch['company_id']): branch for branch in branches}
    staff_metrics: dict[int, dict[str, float]] = {}
    staff_rows_by_company: dict[int, list[tuple[str, dict[str, float]]]] = {}
    for item in staff_inputs:
        company_id = int(item['company_id'])
        staff_id = int(item['staff_id'])
        values = _staff_metric_values_from_input(item, branch_settings.get(company_id, {}))
        if not values:
            continue
        category = item.get('staff_category') if item.get('staff_category') in STAFF_CATEGORY_METRIC_CODES else 'barber'
        staff_metrics[staff_id] = _derive_metric_values(values, include_zero_derived=False)
        staff_rows_by_company.setdefault(company_id, []).append((category, values))

    branch_metrics = {
        int(branch['company_id']): _branch_metric_values_from_staff(
            staff_rows_by_company.get(int(branch['company_id']), [])
        )
        for branch in branches
    }
    return branch_metrics, staff_metrics


async def fetch_plan_settings(
    db: AsyncSession,
    month: str,
    copy_from: Optional[str] = None,
    allowed_company_ids: Optional[list[int]] = None,
    force_allowed: bool = False,
) -> dict[str, Any]:
    period_start, period_end = _plan_month_range(month)
    source_start, source_end = _plan_month_range(copy_from) if copy_from else (period_start, period_end)
    branches = await fetch_branches(db, allowed_company_ids, force_allowed=force_allowed)
    # A branch that left the tenant has no plan to set for the months after it went; a month
    # before it opened stays editable, like any value the `counted` flag marks as ignored.
    branches = await branches_not_yet_left(db, branches, period_start)
    company_ids = [int(branch['id']) for branch in branches]
    branch_settings, staff_inputs = await _plan_settings_snapshot(
        db,
        source_start,
        source_end,
        company_ids,
    )
    # No period here: the payload below already keeps only staff of the branches that
    # survived the cut above, and a period would disagree with it on months before opening.
    staff_rows = await fetch_staff(
        db,
        allowed_company_ids=allowed_company_ids,
        force_allowed=force_allowed,
        include_staff_ids=list(staff_inputs),
    )

    payload_branches = [_payload_branch_setting(branch, branch_settings.get(int(branch['id']))) for branch in branches]
    payload_staff = [
        _payload_staff_input(staff, staff_inputs.get(int(staff['id'])))
        for staff in staff_rows
        if (
            any(int(branch['id']) == int(staff['company_id']) for branch in branches)
            and (copy_from is None or staff.get('is_active', True))
        )
    ]
    calculation_branches = [
        {
            **branch,
            **{
                field: (
                    float(branch[field]) / 100.0
                    if branch.get(field) is not None
                    else None
                )
                for field in PERCENT_SETTING_FIELDS
            },
        }
        for branch in payload_branches
    ]
    branch_metrics, staff_metrics = _calculate_plan_settings_metrics(
        calculation_branches,
        payload_staff,
    )
    saved_at_candidates = [
        value
        for row in [*branch_settings.values(), *staff_inputs.values()]
        if (value := getattr(row, 'updated_at', None)) is not None
    ]
    last_saved_at = max(saved_at_candidates).isoformat() if saved_at_candidates and not copy_from else None

    return {
        'month': _month_value(period_start),
        'period': {'start': period_start.isoformat(), 'end': period_end.isoformat()},
        'copy_from': _month_value(source_start) if copy_from else None,
        'last_saved_at': last_saved_at,
        'branches': [
            {
                **branch,
                'preview': _metric_preview(branch_metrics.get(int(branch['company_id']), {})),
            }
            for branch in payload_branches
        ],
        'staff': [
            {
                **staff,
                'preview': _metric_preview(staff_metrics.get(int(staff['staff_id']), {})),
            }
            for staff in payload_staff
        ],
    }


def _normalize_plan_settings_payload(
    month: str,
    branches: list[dict[str, Any]],
    staff: list[dict[str, Any]],
) -> tuple[date, date, list[dict[str, Any]], list[dict[str, Any]]]:
    period_start, period_end = _plan_month_range(month)
    normalized_branches: list[dict[str, Any]] = []
    seen_branches: set[int] = set()
    for row in branches:
        try:
            company_id = int(row.get('company_id'))
        except (TypeError, ValueError):
            raise ValueError('company_id is required for every branch setting') from None
        if company_id in seen_branches:
            raise ValueError(f'duplicate branch setting for company {company_id}')
        seen_branches.add(company_id)
        values = {
            field: _parse_setting_number(row.get(field), field, percent=field in PERCENT_SETTING_FIELDS)
            for field in BRANCH_SETTING_FIELDS
        }
        normalized_branches.append({'company_id': company_id, **values})

    normalized_staff: list[dict[str, Any]] = []
    seen_staff: set[tuple[int, int]] = set()
    for row in staff:
        try:
            company_id = int(row.get('company_id'))
            staff_id = int(row.get('staff_id'))
        except (TypeError, ValueError):
            raise ValueError('company_id and staff_id are required for every staff input') from None
        if (company_id, staff_id) in seen_staff:
            raise ValueError(f'duplicate staff input for staff {staff_id}')
        seen_staff.add((company_id, staff_id))
        category = str(row.get('staff_category') or '').strip()
        if category not in STAFF_CATEGORY_METRIC_CODES:
            raise ValueError(f'invalid staff category for staff {staff_id}')
        values = {
            field: _parse_setting_number(row.get(field), field)
            for field in STAFF_INPUT_FIELDS
        }
        if values.get('extra_services_pct') is not None and values['extra_services_pct'] > 100:
            raise ValueError(f'extra_services_pct must be between 0 and 100 for staff {staff_id}')
        if category == 'barber' and values.get('clients') and not values.get('avg_check_total'):
            raise ValueError(f'avg_check_total is required for barber {staff_id} when clients is greater than zero')
        normalized_staff.append({
            'company_id': company_id,
            'staff_id': staff_id,
            'staff_category': category,
            **values,
        })
    return period_start, period_end, normalized_branches, normalized_staff


PLAN_SETTINGS_CONFLICT_DETAIL = 'Plan was changed by someone else; reload and try again'
# First key of the two-int advisory lock form, a key space of its own next to the sync's single bigint lock.
PLAN_SETTINGS_LOCK_NAMESPACE = 7301


class PlanSettingsConflict(Exception):
    """A concurrent save of the same month wrote rows this one was about to insert."""


async def save_plan_settings(
    db: AsyncSession,
    month: str,
    branches: list[dict[str, Any]],
    staff: list[dict[str, Any]],
    allowed_company_ids: Optional[list[int]] = None,
    force_allowed: bool = False,
    replace_existing_plan: bool = False,
    *,
    actor_user_id: Optional[int],
    portal_account_id: Optional[int],
) -> dict[str, Any]:
    period_start, period_end, normalized_branches, normalized_staff = _normalize_plan_settings_payload(
        month, branches, staff
    )
    # Staff categories come from the plan, so anything cached from before this write is stale.
    _drop_role_period_caches(db)
    branch_ids = sorted({int(row['company_id']) for row in normalized_branches})
    if not branch_ids:
        raise ValueError('at least one branch setting is required')
    staff_company_ids = sorted({int(row['company_id']) for row in normalized_staff})
    unlisted_staff_company_ids = sorted(set(staff_company_ids) - set(branch_ids))
    if unlisted_staff_company_ids:
        raise ValueError(f'staff company is not included in branches: {unlisted_staff_company_ids[0]}')

    allowed = await _resolve_allowed_company_ids(db, allowed_company_ids, force_allowed)
    if allowed is not None:
        invalid = sorted(set(branch_ids) - set(allowed))
        if invalid:
            raise ValueError(f'company is not allowed: {invalid[0]}')

    company_rows = (
        await db.execute(select(Company.id).where(Company.id.in_(branch_ids)))
    ).all()
    existing_company_ids = {int(row.id) for row in company_rows}
    missing_company_ids = sorted(set(branch_ids) - existing_company_ids)
    if missing_company_ids:
        raise ValueError(f'company does not exist: {missing_company_ids[0]}')
    # Same upper cut as the editor's own listing (`branches_not_yet_left`): a plan for months after the
    # branch left the tenant could never be shown again.
    windows = await fetch_reporting_windows(db, branch_ids)
    for branch_id in branch_ids:
        window = windows.get(branch_id)
        if window is not None and window.end is not None and window.end < period_start:
            raise ValueError(f'company {branch_id} left the tenant before {period_start:%Y-%m}')

    # Saving is delete-all + insert, so two saves of one month must queue up: the second would
    # otherwise delete nothing and collide with the first one's rows on the unique indexes.
    # Taken before the snapshot is read, so the second save plans on what the first one wrote.
    if db.get_bind().dialect.name == 'postgresql':
        month_key = period_start.year * 12 + period_start.month
        await db.execute(select(func.pg_advisory_xact_lock(PLAN_SETTINGS_LOCK_NAMESPACE, month_key)))

    saved_branch_settings, saved_staff_inputs = await _plan_settings_snapshot(
        db,
        period_start,
        period_end,
        branch_ids,
    )
    saved_staff_rows = (
        await db.execute(
            select(Staff.id, Staff.fired, Staff.position).where(Staff.id.in_(list(saved_staff_inputs)))
        )
    ).all()
    # A fired mirror row is carried over like any fired employee below, but it is not staff and would be refused.
    fired_by_staff = {
        int(row.id): bool(row.fired) and row.position not in PORTAL_MIRROR_POSITIONS for row in saved_staff_rows
    }
    existing_category_by_staff = {
        int(item.staff_id): item.staff_category
        for item in saved_staff_inputs.values()
    }
    submitted_keys = {
        (int(row['company_id']), int(row['staff_id']))
        for row in normalized_staff
    }
    edited_staff_keys = {
        (int(row['company_id']), int(row['staff_id']))
        for row in normalized_staff
        if (
            (saved := saved_staff_inputs.get(int(row['staff_id']))) is None
            and _setting_has_values(row, STAFF_INPUT_FIELDS)
        ) or (
            saved is not None
            and (
                row['staff_category'] != saved.staff_category
                or any(
                    row.get(field) != getattr(saved, field, None)
                    for field in STAFF_INPUT_FIELDS
                )
            )
        )
    }
    if replace_existing_plan:
        edited_staff_keys.update(submitted_keys)
    edited_branch_ids = {
        int(row['company_id'])
        for row in normalized_branches
        if (
            (saved := saved_branch_settings.get(int(row['company_id']))) is None
            and _setting_has_values(row, BRANCH_SETTING_FIELDS)
        ) or (
            saved is not None
            and any(
                row.get(field) != getattr(saved, field, None)
                for field in BRANCH_SETTING_FIELDS
            )
        )
    }
    edited_branch_ids.update(company for company, _ in edited_staff_keys)
    if replace_existing_plan:
        edited_branch_ids.update(branch_ids)
    else:
        for item in saved_staff_inputs.values():
            key = (int(item.company_id), int(item.staff_id))
            if not fired_by_staff.get(int(item.staff_id), False) or key in submitted_keys:
                continue
            normalized_staff.append({
                'company_id': int(item.company_id),
                'staff_id': int(item.staff_id),
                'staff_category': item.staff_category,
                **{
                    field: getattr(item, field)
                    for field in STAFF_INPUT_FIELDS
                },
            })

    staff_ids = sorted({int(row['staff_id']) for row in normalized_staff})
    if staff_ids:
        staff_rows = (
            await db.execute(
                select(Staff.id, Staff.company_id, Staff.name, Staff.position, Staff.fired)
                .where(
                    Staff.id.in_(staff_ids),
                    _period_relevant_staff_clause(
                        period_start,
                        period_end,
                        period_start,
                        period_end,
                    ),
                )
            )
        ).all()
        valid_staff: dict[int, Any] = {int(row.id): row for row in staff_rows}
        for row in normalized_staff:
            staff_row = valid_staff.get(int(row['staff_id']))
            if staff_row is None:
                raise ValueError(f'staff does not exist or is unrelated to this period: {row["staff_id"]}')
            if int(staff_row.company_id) != int(row['company_id']):
                raise ValueError(f'staff {row["staff_id"]} does not belong to company {row["company_id"]}')
            expected_category = _plan_staff_category(
                staff_row.position,
                existing_category_by_staff.get(int(row['staff_id'])),
            )
            if row['staff_category'] != expected_category:
                raise ValueError(f'staff {row["staff_id"]} category must be {expected_category}')

    legacy_plan_values = [
        {
            'company_id': int(row.company_id),
            'staff_id': int(row.staff_id) if row.staff_id is not None else None,
            'staff_category': row.staff_category,
            'metric_code': row.metric_code,
            'value': float(row.value),
            'source': row.source,
            'updated_at': row.updated_at,
        }
        for row in (
            await db.execute(
                select(PlanMetric).where(
                    PlanMetric.period_start == period_start,
                    PlanMetric.period_end == period_end,
                    PlanMetric.company_id.in_(branch_ids),
                    or_(
                        PlanMetric.source.is_(None),
                        PlanMetric.source != PLAN_SETTINGS_SOURCE,
                    ),
                )
            )
        ).scalars().all()
    ]
    legacy_metric_keys = {
        (row['company_id'], row['staff_id'], row['metric_code'])
        for row in legacy_plan_values
    }
    # factual_now(), not datetime.now(): updated_at feeds the newest-wins tie-break that
    # decides a staff member's category (admin vs barber), and must use the same clock
    # as the rest of the dashboard rather than the host's local time.
    now = factual_now()
    await db.execute(
        delete(PlanBranchSetting).where(
            PlanBranchSetting.period_start == period_start,
            PlanBranchSetting.period_end == period_end,
            PlanBranchSetting.company_id.in_(branch_ids),
        )
    )
    await db.execute(
        delete(PlanStaffInput).where(
            PlanStaffInput.period_start == period_start,
            PlanStaffInput.period_end == period_end,
            PlanStaffInput.company_id.in_(branch_ids),
        )
    )
    await db.execute(
        delete(PlanMetric).where(
            PlanMetric.period_start == period_start,
            PlanMetric.period_end == period_end,
            PlanMetric.company_id.in_(branch_ids),
        )
    )

    for row in normalized_branches:
        if not _setting_has_values(row, BRANCH_SETTING_FIELDS):
            continue
        db.add(
            PlanBranchSetting(
                period_start=period_start,
                period_end=period_end,
                company_id=row['company_id'],
                wax_pct=row.get('wax_pct'),
                head_care_pct=row.get('head_care_pct'),
                face_care_pct=row.get('face_care_pct'),
                camouflage_pct=row.get('camouflage_pct'),
                cosmo_pct=row.get('cosmo_pct'),
                opz_pct=row.get('opz_pct'),
                cosmo_price=row.get('cosmo_price'),
                updated_at=now,
            )
        )

    for row in normalized_staff:
        db.add(
            PlanStaffInput(
                period_start=period_start,
                period_end=period_end,
                company_id=row['company_id'],
                staff_id=row['staff_id'],
                staff_category=row['staff_category'],
                clients=row.get('clients'),
                avg_check_total=row.get('avg_check_total'),
                reviews_qty=row.get('reviews_qty'),
                cosmo_qty=row.get('cosmo_qty'),
                extra_services_qty=row.get('extra_services_qty'),
                extra_services_pct=row.get('extra_services_pct'),
                updated_at=now,
            )
        )

    branch_metric_values, staff_metric_values = _calculate_plan_settings_metrics(normalized_branches, normalized_staff)
    staff_categories = {int(row['staff_id']): row['staff_category'] for row in normalized_staff}

    generated_metric_keys: set[tuple[int, int | None, str]] = set()
    for company_id, values in branch_metric_values.items():
        for metric_code, value in values.items():
            key = (company_id, None, metric_code)
            if key in legacy_metric_keys and company_id not in edited_branch_ids:
                continue
            generated_metric_keys.add(key)
            db.add(
                PlanMetric(
                    period_start=period_start,
                    period_end=period_end,
                    company_id=company_id,
                    staff_id=None,
                    staff_category=None,
                    metric_code=metric_code,
                    value=value,
                    source=PLAN_SETTINGS_SOURCE,
                    updated_at=now,
                )
            )

    staff_company = {int(row['staff_id']): int(row['company_id']) for row in normalized_staff}
    for staff_id, values in staff_metric_values.items():
        for metric_code, value in values.items():
            key = (staff_company[staff_id], staff_id, metric_code)
            staff_key = (staff_company[staff_id], staff_id)
            if key in legacy_metric_keys and staff_key not in edited_staff_keys:
                continue
            generated_metric_keys.add(key)
            db.add(
                PlanMetric(
                    period_start=period_start,
                    period_end=period_end,
                    company_id=staff_company[staff_id],
                    staff_id=staff_id,
                    staff_category=staff_categories[staff_id],
                    metric_code=metric_code,
                    value=value,
                    source=PLAN_SETTINGS_SOURCE,
                    updated_at=now,
                )
            )

    for row in legacy_plan_values:
        if replace_existing_plan:
            continue
        key = (row['company_id'], row['staff_id'], row['metric_code'])
        if key in generated_metric_keys:
            continue
        if row['staff_id'] is None and row['company_id'] in edited_branch_ids:
            continue
        if row['staff_id'] is not None and (
            row['company_id'], row['staff_id']
        ) in edited_staff_keys:
            continue
        db.add(
            PlanMetric(
                period_start=period_start,
                period_end=period_end,
                **row,
            )
        )

    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        raise PlanSettingsConflict(PLAN_SETTINGS_CONFLICT_DETAIL) from None

    await log_portal_audit(
        db,
        actor_user_id=actor_user_id,
        portal_account_id=portal_account_id,
        action='plan_settings.updated',
        target_type='plan_settings',
        target_id=_month_value(period_start),
        metadata={
            'company_ids': branch_ids,
            'edited_company_ids': sorted(edited_branch_ids),
            'edited_staff': [[company, staff_id] for company, staff_id in sorted(edited_staff_keys)],
            'replaced_existing_plan': replace_existing_plan,
        },
    )
    await db.commit()
    # Anything the save itself resolved between the first drop and the write is stale too.
    _drop_role_period_caches(db)
    return await fetch_plan_settings(
        db,
        _month_value(period_start),
        allowed_company_ids=allowed_company_ids,
        force_allowed=force_allowed,
    )


MANUAL_DAY_FORMAT = re.compile(r'^\d{4}-\d{2}-\d{2}$')


def _parse_manual_day(raw: Any) -> date:
    """The editors' day: strictly `YYYY-MM-DD`, and never later than the branch's today.

    `strptime` alone also takes `2026-1-5`, and the SPA sends one canonical form.
    """
    text = str(raw or '').strip()
    try:
        if not MANUAL_DAY_FORMAT.match(text):
            raise ValueError
        day = datetime.strptime(text, '%Y-%m-%d').date()
    except ValueError:
        raise ValueError('day must be in YYYY-MM-DD format') from None
    if day > factual_branch_date():
        raise ValueError('day is in the future')
    if day < MIN_REPORT_DATE:
        raise ValueError(f'day is before {MIN_REPORT_DATE}')
    return day


def _manual_month_bounds(day: date) -> tuple[date, date]:
    return date(day.year, day.month, 1), date(day.year, day.month, monthrange(day.year, day.month)[1])


def _not_mirror_row_clause(staff_column: Any = ManualFactMetric.staff_id) -> Any:
    return ~exists(select(1).where(Staff.id == staff_column, ~_counts_as_staff()))


async def _stored_manual_facts(
    db: AsyncSession,
    day: date,
    company_ids: list[int],
    metric_code: str,
) -> dict[tuple[int, int], list[ManualFactMetric]]:
    """Rows stored for exactly this day, without the reporting-start cut.

    The editor shows everything that is stored, including values the dashboard refuses to
    count: a value nobody can see is also a value nobody can correct. The one exception is a value
    left on a portal account's mirror row: those rows are not staff, so they are neither shown nor
    writable (the reports ignore them too). Other days and legacy whole-month rows are not
    returned: a save replaces what this returns, and must never touch them.
    """
    if not company_ids:
        return {}
    rows = (
        await db.execute(
            select(ManualFactMetric).where(
                ManualFactMetric.period_start == day,
                ManualFactMetric.period_end == day,
                ManualFactMetric.company_id.in_(company_ids),
                ManualFactMetric.metric_code == metric_code,
                _not_mirror_row_clause(),
            )
        )
    ).scalars().all()
    out: dict[tuple[int, int], list[ManualFactMetric]] = {}
    for item in rows:
        out.setdefault((int(item.company_id), int(item.staff_id)), []).append(item)
    return out


async def _manual_month_values(
    db: AsyncSession,
    day: date,
    company_ids: list[int],
    metric_code: str,
) -> tuple[dict[tuple[int, int], float], dict[tuple[int, int], float]]:
    """Per (branch, staff): the sum of daily rows over the month of `day`, and the legacy whole-month value.

    Legacy rows are those of the month that span more than one day. A legacy zero adds nothing and cannot
    double count a daily value, so it is treated as absent: a key without a non-zero one is not in the second dict.
    """
    if not company_ids:
        return {}, {}
    month_start, month_end = _manual_month_bounds(day)
    rows = (
        await db.execute(
            select(
                ManualFactMetric.company_id,
                ManualFactMetric.staff_id,
                ManualFactMetric.period_start,
                ManualFactMetric.period_end,
                ManualFactMetric.value,
            ).where(
                ManualFactMetric.period_start >= month_start,
                ManualFactMetric.period_end <= month_end,
                ManualFactMetric.company_id.in_(company_ids),
                ManualFactMetric.metric_code == metric_code,
                _not_mirror_row_clause(),
            )
        )
    ).all()
    daily: dict[tuple[int, int], float] = {}
    legacy: dict[tuple[int, int], float] = {}
    for row in rows:
        key = (int(row.company_id), int(row.staff_id))
        is_daily = _coerce_date(row.period_start) == _coerce_date(row.period_end)
        if not is_daily and not row.value:
            continue
        target = daily if is_daily else legacy
        target[key] = target.get(key, 0.0) + float(row.value or 0.0)
    return daily, legacy


async def current_month_administrator_keys(
    db: AsyncSession,
    staff_keys: Collection[tuple[int, int]],
) -> frozenset[tuple[int, int]]:
    """Of these `(company, staff)` rows, the ones that are administrators in the current month.

    `/auth/me` asks it for both the manual-fact tabs and the by-day Yandex Pay tab on every focus: one answer per
    request (the roles do not change under a read-only session).
    """
    owned = frozenset(staff_keys)
    month_start, month_end = _plan_month_range(_month_value(factual_branch_date()))
    cache: dict[Any, Any] = db.info.setdefault('current_month_administrator_keys', {})
    cached = cache.get((month_start, owned))
    if cached is not None:
        return cached
    admin_ids_by_company = await _admin_staff_ids_by_company(
        db, month_start, month_end, sorted({company_id for company_id, _ in owned})
    )
    keys = frozenset(
        key
        for company_id, staff_ids in admin_ids_by_company.items()
        for staff_id in staff_ids
        if (key := (company_id, staff_id)) in owned
    )
    cache[(month_start, owned)] = keys
    return keys


async def manual_fact_entry_keys(
    db: AsyncSession,
    staff_keys: Collection[tuple[int, int]],
) -> frozenset[tuple[int, int]]:
    """Own rows the manual-fact editors would show for the current month.

    Answers the single question the portal asks before drawing the tabs: has this staff
    member anything to enter at all. A barber has not — both manual metrics are
    administrator ones.
    """
    if not staff_keys:
        return frozenset()
    # One answer for both editors: a leftover value of either metric keeps the tabs open,
    # and the tab that has nothing to show renders its own empty state.
    owned = frozenset(staff_keys)
    editable = set(await current_month_administrator_keys(db, owned))
    # A value left behind by someone who stopped being an administrator keeps their tabs open.
    # Deliberately unbounded by month and metric, unlike the `stored` lookup in
    # `_write_manual_facts`: this one only answers whether there is anything to enter at all, and
    # the widest answer can still only open a tab — which rows a month shows is decided again.
    stored = (
        await db.execute(
            select(ManualFactMetric.company_id, ManualFactMetric.staff_id)
            .where(
                tuple_(ManualFactMetric.company_id, ManualFactMetric.staff_id).in_(sorted(owned)),
                _not_mirror_row_clause(),
            )
            .distinct()
        )
    ).all()
    editable |= {(int(row.company_id), int(row.staff_id)) for row in stored}
    return owned & editable


async def _attach_manual_fact_authors(
    db: AsyncSession,
    rows: list[dict[str, Any]],
    portal_account_id: Optional[int],
) -> None:
    """Fill `updated_by_name` so the editor shows who entered the value last.

    Names are read with their own SELECT instead of a join: manual facts live in the
    tenant schema and portal users in `system`. `updated_by_user_id` is a bare integer with
    no FK, so the tenant filter is what keeps a stale id from rendering a foreign name — hence
    `portal_account_id` has no default anywhere on the way in: omitting it is a TypeError, not a
    silently unscoped lookup. `None` is the API-key principal, which has no tenant to scope to.
    """
    user_ids = {int(row['updated_by']) for row in rows if row.get('updated_by') is not None}
    names: dict[int, str] = {}
    if user_ids:
        stmt = select(PortalUser.id, PortalUser.full_name).where(PortalUser.id.in_(sorted(user_ids)))
        if portal_account_id is not None:
            # A platform admin editing a tenant holds no tenant of their own
            # (`ck_portal_users_platform_admin_no_tenant`), so the filter has to admit them
            # explicitly or their own save comes back unsigned.
            stmt = stmt.where(
                or_(
                    PortalUser.portal_account_id == portal_account_id,
                    and_(
                        PortalUser.portal_account_id.is_(None),
                        PortalUser.role == PLATFORM_ADMIN_ROLE,
                    ),
                )
            )
        names = {
            int(user.id): (user.full_name or '').strip()
            for user in (await db.execute(stmt)).all()
        }
    for row in rows:
        author_id = row.get('updated_by')
        # No email fallback: the editors are open to rank-and-file staff now.
        row['updated_by_name'] = (names.get(int(author_id)) or None) if author_id is not None else None


async def _fetch_manual_facts(
    db: AsyncSession,
    day: str,
    metric_code: str,
    company_id: Optional[int] = None,
    staff_id: Optional[StaffSelection] = None,
    allowed_company_ids: Optional[list[int]] = None,
    force_allowed: bool = False,
    allowed_staff_keys: Optional[frozenset[tuple[int, int]]] = None,
    *,
    portal_account_id: Optional[int],
) -> dict[str, Any]:
    """Editor rows for one day; the month of that day supplies the roster and the month totals.

    Plans are monthly, so who is an administrator is answered for the calendar month, not for
    the day. `value` is the day's own stored value; `month_value` sums the daily rows of the
    whole month; `legacy_month_value` is a whole-month row from before daily entry, and a row
    that has one cannot be entered by day (`editable: false`).
    """
    target = _parse_manual_day(day)
    month_start, month_end = _manual_month_bounds(target)
    branches = await fetch_branches(db, allowed_company_ids, force_allowed=force_allowed)
    # A branch that left the tenant is not ours to enter facts for; a day before it opened
    # still is, and its stored value keeps showing with `counted: false` so it can be fixed.
    branches = await branches_not_yet_left(db, branches, target)
    if company_id is not None:
        branches = [branch for branch in branches if int(branch['id']) == company_id]
    if allowed_staff_keys is not None:
        # Resolving administrators of branches whose rows are discarded a few lines below is
        # pure waste, and this path is now reachable by every employee, not only by admins.
        owned_company_ids = {company for company, _ in allowed_staff_keys}
        branches = [branch for branch in branches if int(branch['id']) in owned_company_ids]
    company_ids = [int(branch['id']) for branch in branches]
    empty_payload = {
        'day': target.isoformat(),
        'month': _month_value(month_start),
        'period': {'start': target.isoformat(), 'end': target.isoformat()},
        'metric_code': metric_code,
        'total_value': 0.0,
        'month_total_value': 0.0,
        'rows': [],
    }
    if not company_ids:
        return empty_payload

    admin_ids_by_company = await _admin_staff_ids_by_company(db, month_start, month_end, company_ids)
    stored = await _stored_manual_facts(db, target, company_ids, metric_code)
    keys = {
        (company, staff)
        for company, staff_ids in admin_ids_by_company.items()
        for staff in staff_ids
    } | set(stored)
    if staff_id is not None:
        keys = {key for key in keys if _staff_in(staff_id, key[1])}
    if allowed_staff_keys is not None:
        keys &= allowed_staff_keys
    if not keys:
        return empty_payload

    month_daily, month_legacy = await _manual_month_values(db, target, company_ids, metric_code)
    titles = {int(branch['id']): branch['title'] for branch in branches}
    staff_info = {
        int(row.id): row
        for row in (
            await db.execute(
                select(Staff.id, Staff.name, Staff.position)
                .where(Staff.id.in_(sorted({staff for _, staff in keys})))
            )
        ).all()
    }

    payload_rows = []
    for company, staff in keys:
        info = staff_info.get(staff)
        if info is None:
            continue
        items = stored.get((company, staff), [])
        latest = max(items, key=lambda item: item.updated_at, default=None)
        legacy = month_legacy.get((company, staff))
        payload_rows.append({
            'company_id': company,
            'company_title': titles.get(company),
            'staff_id': staff,
            'staff_name': info.name,
            'position': info.position,
            'is_active': staff in admin_ids_by_company.get(company, []),
            # `None`, not `0`: the editor posts back every row it renders, so an empty cell
            # returning a zero would read as an edit and take the author of every untouched
            # row on the first save of the day. Nothing entered is not a value of zero.
            'value': _round_half_up_int(sum(float(item.value or 0.0) for item in items)) if items else None,
            # What a whole-month Plan/fact counts for the person: the legacy value stands in for the days.
            'month_value': _round_half_up_int(month_daily.get((company, staff), 0.0) + (legacy or 0.0)),
            'legacy_month_value': _round_half_up_int(legacy) if legacy is not None else None,
            'editable': legacy is None,
            'updated_at': latest.updated_at.isoformat() if latest is not None else None,
            'updated_by': latest.updated_by_user_id if latest is not None else None,
        })
    await _attach_manual_fact_authors(db, payload_rows, portal_account_id)
    branch_position = {company: position for position, company in enumerate(company_ids)}
    payload_rows.sort(
        key=lambda row: (branch_position[row['company_id']], row['staff_name'] or '', row['staff_id'])
    )
    return {
        **empty_payload,
        'total_value': _round_half_up_int(sum(float(row['value'] or 0.0) for row in payload_rows)),
        'month_total_value': _round_half_up_int(sum(row['month_value'] for row in payload_rows)),
        'rows': payload_rows,
    }


async def fetch_manual_review_facts(
    db: AsyncSession,
    day: str,
    company_id: Optional[int] = None,
    staff_id: Optional[StaffSelection] = None,
    allowed_company_ids: Optional[list[int]] = None,
    force_allowed: bool = False,
    allowed_staff_keys: Optional[frozenset[tuple[int, int]]] = None,
    *,
    portal_account_id: Optional[int],
) -> dict[str, Any]:
    return await _fetch_manual_facts(
        db,
        day,
        REVIEWS_QTY_CODE,
        company_id,
        staff_id,
        allowed_company_ids=allowed_company_ids,
        force_allowed=force_allowed,
        allowed_staff_keys=allowed_staff_keys,
        portal_account_id=portal_account_id,
    )


async def _admin_opz_current_values(
    db: AsyncSession,
    day: date,
    company_ids: list[int],
) -> dict[tuple[int, int], float]:
    """Calculated OPZ of one day per administrator, taken from the Plan/fact distribution itself.

    Same call chain as a single-branch Plan/fact over the window day..day, plan period included.
    The whole staff set of the branch takes part even when the editor is filtered down to
    one row: narrowing it earlier would hand the remaining administrators events that are
    not theirs.
    """
    values: dict[tuple[int, int], float] = {}
    for company_id in company_ids:
        plan_start, plan_end = await _resolve_plan_period(db, day, day, [company_id])
        totals = await _admin_opz_by_staff_for_period(db, day, day, plan_start, plan_end, company_id)
        for staff_id, value in totals.items():
            values[(int(company_id), int(staff_id))] = float(value)
    return values


async def _countable_manual_opz_keys(
    db: AsyncSession,
    day: date,
    company_ids: list[int],
) -> set[tuple[int, int]]:
    """(branch, staff) pairs whose value for this day would reach the reports.

    Answered from the roles and the reporting window alone, without looking at what is
    stored: the editor has to warn before a value is typed, not after it is saved.
    """
    if not company_ids:
        return set()
    # Same cut as `reporting_window_clause(company_id, period_end)` applied to a daily row
    # (its end is the day), in Python: the flag is answered before a row exists.
    reporting_windows = await fetch_reporting_windows(db, company_ids)
    role_periods = await _administrator_role_periods_by_company(db, day, day, company_ids)
    keys: set[tuple[int, int]] = set()
    for company_id, staff_periods in role_periods.items():
        window = reporting_windows.get(int(company_id))
        if window is not None and not window.covers(day):
            continue
        for staff_id, periods in staff_periods.items():
            if any(period_start <= day <= period_end for period_start, period_end in periods):
                keys.add((int(company_id), int(staff_id)))
    return keys


async def fetch_manual_opz_facts(
    db: AsyncSession,
    day: str,
    company_id: Optional[int] = None,
    staff_id: Optional[StaffSelection] = None,
    allowed_company_ids: Optional[list[int]] = None,
    force_allowed: bool = False,
    allowed_staff_keys: Optional[frozenset[tuple[int, int]]] = None,
    *,
    portal_account_id: Optional[int],
) -> dict[str, Any]:
    """Editor payload for additional OPZ of one day: calculated value, manual top-up and their sum."""
    payload = await _fetch_manual_facts(
        db,
        day,
        OPZ_QTY_CODE,
        company_id,
        staff_id,
        allowed_company_ids=allowed_company_ids,
        force_allowed=force_allowed,
        allowed_staff_keys=allowed_staff_keys,
        portal_account_id=portal_account_id,
    )
    target = _parse_manual_day(day)
    company_ids = sorted({int(row['company_id']) for row in payload['rows']})
    # Only the branches actually rendered: a staff filter or a branch without
    # administrators must not drag the whole network through the distribution.
    current_values = await _admin_opz_current_values(db, target, company_ids)
    # A value only reaches the reports through the administrator months and the
    # reporting window. The flag answers "would a value entered here count?", so the
    # editor can say so before the value is typed, not after it is saved and dropped.
    counted_keys = await _countable_manual_opz_keys(db, target, company_ids)
    for row in payload['rows']:
        key = (int(row['company_id']), int(row['staff_id']))
        current = current_values.get(key, 0.0)
        row['current_value'] = _round_half_up_int(current)
        counted = key in counted_keys
        row['counted'] = counted
        row['total_value'] = _round_half_up_int(
            current + (float(row['value'] or 0.0) if counted else 0.0)
        )
    counted_rows = [row for row in payload['rows'] if row['counted']]
    payload['manual_total'] = _round_half_up_int(
        sum(float(row['value'] or 0.0) for row in counted_rows)
    )
    payload['current_total'] = _round_half_up_int(
        sum(float(row['current_value'] or 0.0) for row in payload['rows'])
    )
    # `total_value` keeps the meaning it has in the shared payload (the manual sum); the
    # combined number this editor shows gets its own name.
    payload['total_value'] = payload['manual_total']
    payload['combined_total'] = _round_half_up_int(
        sum(float(row['total_value'] or 0.0) for row in payload['rows'])
    )
    return payload


MANUAL_FACT_CONFLICT_DETAIL = 'Value was changed by someone else; reload and try again'


class ManualFactConflict(Exception):
    """The stored value differs from the one the editor was showing when the user edited it."""


class ManualFactRowNotOpen(ValueError):
    """The row exists but is not open for entry on the requested day.

    Its own type because the editors are reachable by rank-and-file staff now: the detailed
    reason belongs in the log, not in the sentence the SPA prints to whoever pressed Save.
    """


def _stored_manual_value(
    stored: dict[tuple[int, int], list[ManualFactMetric]],
    key: tuple[int, int],
) -> float | None:
    """What the editor currently shows for one row — `None` when nothing is stored."""
    items = stored.get(key)
    if not items:
        return None
    return _round_half_up_int(sum(float(item.value or 0.0) for item in items))


def _parse_manual_value(raw: Any, metric_code: str, staff_id: int) -> float | None:
    """A posted cell as the editor shows it: `None` (nothing entered) or a whole count for the day."""
    if raw in (None, ''):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise ValueError(f'invalid {metric_code} fact for staff {staff_id}') from None
    if not math.isfinite(value):
        raise ValueError(f'invalid {metric_code} fact for staff {staff_id}')
    if value < 0:
        raise ValueError(f'{metric_code} fact cannot be negative for staff {staff_id}')
    if value > MAX_INPUT_VALUE:
        raise ValueError(f'{metric_code} fact cannot exceed {MAX_INPUT_VALUE:.0f} for staff {staff_id}')
    return _round_half_up_int(value)


async def _write_manual_facts(
    db: AsyncSession,
    day: str,
    metric_code: str,
    company_id: Optional[int],
    staff_id: Optional[StaffSelection],
    items: list[dict[str, Any]],
    allowed_company_ids: Optional[list[int]] = None,
    force_allowed: bool = False,
    allowed_staff_keys: Optional[frozenset[tuple[int, int]]] = None,
    *,
    actor_user_id: Optional[int],
    portal_account_id: Optional[int],
) -> None:
    """Write the changed rows of one day in one transaction, or refuse the whole batch.

    Each row carries `previous_value`, the value the editor showed when it loaded; it is the
    optimistic lock. Rows whose value equals it are not touched, so the author column keeps
    meaning "who last changed this" even though the editor posts every row it renders.

    Only rows of exactly this day are read and replaced; other days and legacy whole-month rows are
    never touched. A row whose month still holds a legacy value cannot be edited by day (the two
    would add up), and a branch whose reporting window ended before the day is closed.

    Raises:
        ValueError: invalid day, row or value (`ManualFactRowNotOpen` for a closed row).
        ManualFactConflict: a row was changed by someone else since the editor loaded it.
    """
    target = _parse_manual_day(day)
    month_start, _ = _manual_month_bounds(target)
    scoped_company_id = int(company_id) if company_id is not None else None
    normalized_items: dict[tuple[int, int], tuple[float | None, float | None]] = {}
    unversioned: set[tuple[int, int]] = set()
    for item in items:
        try:
            item_company_id = int(item.get('company_id'))
            item_staff_id = int(item.get('staff_id'))
        except (TypeError, ValueError):
            raise ValueError('company_id and staff_id are required for every row') from None
        if scoped_company_id is not None and item_company_id != scoped_company_id:
            raise ValueError(f'staff {item_staff_id} does not belong to selected company {scoped_company_id}')
        if staff_id is not None and not _staff_in(staff_id, item_staff_id):
            raise ValueError(f'staff {item_staff_id} is not among the selected staff')
        if (item_company_id, item_staff_id) in normalized_items:
            raise ValueError(f'duplicate row for staff {item_staff_id} in company {item_company_id}')
        normalized_items[(item_company_id, item_staff_id)] = (
            _parse_manual_value(item.get('value'), metric_code, item_staff_id),
            _parse_manual_value(item.get('previous_value'), metric_code, item_staff_id),
        )
        if 'previous_value' not in item:
            unversioned.add((item_company_id, item_staff_id))

    if not normalized_items:
        return

    allowed = await _resolve_allowed_company_ids(db, allowed_company_ids, force_allowed)
    item_company_ids = sorted({company for company, _ in normalized_items})
    if allowed is not None:
        invalid_company_ids = sorted(set(item_company_ids) - set(allowed))
        if invalid_company_ids:
            raise ValueError(f'company is not allowed: {invalid_company_ids[0]}')

    month_end = _manual_month_bounds(target)[1]
    admin_ids_by_company = await _admin_staff_ids_by_company(
        db, month_start, month_end, item_company_ids
    )
    stored = await _stored_manual_facts(db, target, item_company_ids, metric_code)
    # Staff who already have a value that day stay editable even after they stop being administrators —
    # otherwise their value would keep counting in the branch total with no way to clear it.
    valid_staff_keys = {
        (company, staff)
        for company, staff_ids in admin_ids_by_company.items()
        for staff in staff_ids
    } | set(stored)
    invalid_keys = sorted(set(normalized_items) - valid_staff_keys)
    if any(normalized_items[key][1] is not None for key in invalid_keys):
        # The editor showed a value for this row and it is gone: someone cleared it since.
        # That is a stale editor to reload, not a row that was never open.
        raise ManualFactConflict(MANUAL_FACT_CONFLICT_DETAIL)
    # An untouched empty row writes nothing, so its being closed since the editor loaded
    # (a staff member fired by the sync) must not refuse the rows that were actually edited.
    invalid_keys = [key for key in invalid_keys if normalized_items[key][0] is not None]
    if invalid_keys:
        invalid_company_id, invalid_staff_id = invalid_keys[0]
        raise ManualFactRowNotOpen(
            f'staff {invalid_staff_id} is not an active administrator in company {invalid_company_id}'
        )
    # A staff member reporting for themselves may only touch their own rows; branch-level
    # roles pass `None` and keep the whole branch.
    if allowed_staff_keys is not None:
        foreign_keys = sorted(set(normalized_items) - allowed_staff_keys)
        if foreign_keys:
            foreign_company_id, foreign_staff_id = foreign_keys[0]
            raise ValueError(
                f'staff {foreign_staff_id} in company {foreign_company_id} is not editable by this user'
            )

    # The editor posts every row it renders, not just the edited one. A row is an edit only when
    # its value differs from `previous_value` — what the last GET showed — and never because it
    # differs from what is stored now: that difference is someone else's save, and writing the
    # stale value back would silently undo it and re-sign the row to whoever pressed Save.
    # Comparison is on the rounded sum the editor shows. A legacy row whose raw value merely
    # rounds to the submitted one therefore keeps its raw value — resaving is not a
    # normalisation pass, and every value written since `0040` is already a whole month integer.
    changed_items: dict[tuple[int, int], tuple[float | None, float | None]] = {}
    for key, (value, previous) in normalized_items.items():
        if value == previous:
            # An editor that predates `previous_value` clears a cell with null, which here would
            # read as "untouched" and drop the clear without a word.
            if key in unversioned and _stored_manual_value(stored, key) is not None:
                raise ManualFactConflict(MANUAL_FACT_CONFLICT_DETAIL)
            continue
        current = _stored_manual_value(stored, key)
        # The same client posts the rows it did not touch with their stored value; that is no edit.
        if key in unversioned and value == current:
            continue
        if current != previous:
            raise ManualFactConflict(MANUAL_FACT_CONFLICT_DETAIL)
        changed_items[key] = (value, previous)
    if not changed_items:
        return

    # Same upper cut as the editor's own listing (`branches_not_yet_left`): days after a branch
    # left the tenant are not ours to enter, and a value written there could never be shown again.
    windows = await fetch_reporting_windows(db, sorted({company for company, _ in changed_items}))
    for company, staff in sorted(changed_items):
        window = windows.get(company)
        if window is not None and window.end is not None and window.end < target:
            raise ManualFactRowNotOpen(f'company {company} left the tenant before {target.isoformat()}, staff {staff}')
    # A whole-month value from before daily entry still covers this month: a day value next to it
    # would be counted on top. The editor shows such a row as closed; an untouched one is ignored above.
    changed_company_ids = sorted({company for company, _ in changed_items})
    _, legacy_values = await _manual_month_values(db, target, changed_company_ids, metric_code)
    for company, staff in sorted(changed_items):
        if (company, staff) in legacy_values:
            raise ManualFactRowNotOpen(
                f'staff {staff} in company {company} holds a whole-month value for {month_start:%Y-%m}'
            )

    # Rewritten as delete + insert, not update, so the new value replaces whatever the day holds.
    # Each deleted row is guarded by the exact value
    # read above, so a concurrent save that slipped in after the read leaves the count short.
    # Keys go in sorted order: two saves over the same rows then wait on each other in one
    # direction only, where payload order (the editor's row order) could cross the waits into
    # a PostgreSQL deadlock.
    now = factual_now()
    for (item_company_id, item_staff_id), (value, _) in sorted(changed_items.items()):
        replaced = stored.get((item_company_id, item_staff_id), [])
        if replaced:
            result = await db.execute(
                delete(ManualFactMetric)
                .where(or_(*(
                    and_(ManualFactMetric.id == item.id, ManualFactMetric.value == item.value)
                    for item in sorted(replaced, key=lambda item: item.id)
                )))
            )
            if result.rowcount != len(replaced):
                await db.rollback()
                raise ManualFactConflict(MANUAL_FACT_CONFLICT_DETAIL)
        if value is None:
            continue
        db.add(
            ManualFactMetric(
                period_start=target,
                period_end=target,
                company_id=item_company_id,
                staff_id=item_staff_id,
                metric_code=metric_code,
                value=value,
                source='dashboard',
                updated_at=now,
                updated_by_user_id=actor_user_id,
            )
        )
        try:
            await db.flush()
        except IntegrityError:
            # Someone inserted the same (day, branch, staff) row between our read and our write.
            await db.rollback()
            raise ManualFactConflict(MANUAL_FACT_CONFLICT_DETAIL) from None

    await log_portal_audit(
        db,
        actor_user_id=actor_user_id,
        portal_account_id=portal_account_id,
        action='manual_fact.updated',
        target_type='manual_fact',
        target_id=target.isoformat(),
        metadata={
            'metric_code': metric_code,
            'day': target.isoformat(),
            'company_ids': sorted({company for company, _ in changed_items}),
            # Pairs, not bare staff ids: one save may span branches.
            'rows': [[company, staff] for company, staff in sorted(changed_items)],
            'cleared': [
                [company, staff]
                for (company, staff), (value, _) in sorted(changed_items.items())
                if value is None
            ],
        },
    )
    await db.commit()


async def save_manual_facts(
    db: AsyncSession,
    day: str,
    metric_code: str,
    company_id: Optional[int],
    staff_id: Optional[StaffSelection],
    items: list[dict[str, Any]],
    allowed_company_ids: Optional[list[int]] = None,
    force_allowed: bool = False,
    allowed_staff_keys: Optional[frozenset[tuple[int, int]]] = None,
    *,
    actor_user_id: Optional[int],
    portal_account_id: Optional[int],
) -> dict[str, Any]:
    """Save one metric's editor rows and return the editor as the next GET would show it."""
    await _write_manual_facts(
        db,
        day,
        metric_code,
        company_id,
        staff_id,
        items,
        allowed_company_ids=allowed_company_ids,
        force_allowed=force_allowed,
        allowed_staff_keys=allowed_staff_keys,
        actor_user_id=actor_user_id,
        portal_account_id=portal_account_id,
    )
    fetch_editor = fetch_manual_opz_facts if metric_code == OPZ_QTY_CODE else fetch_manual_review_facts
    return await fetch_editor(
        db,
        day,
        int(company_id) if company_id is not None else None,
        staff_id,
        allowed_company_ids=allowed_company_ids,
        force_allowed=force_allowed,
        allowed_staff_keys=allowed_staff_keys,
        portal_account_id=portal_account_id,
    )


async def _branch_row_and_diagnostics(
    db: AsyncSession,
    start: date,
    end: date,
    branch: dict[str, Any],
    groups: list[dict[str, Any]],
    branch_opz_events: list[OpzEvent],
    branch_plan: dict[str, float],
    factual_at: datetime,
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
    role_periods_by_company = await _administrator_role_periods_by_company(db, start, end, [branch_id])
    legacy_manual_months = _countable_manual_months(start, end, factual_at)
    branch_review_facts = await _manual_fact_values_for_role_periods(
        db,
        role_periods_by_company,
        REVIEWS_QTY_CODE,
        start,
        end,
        legacy_manual_months,
    )
    branch_fact[REVIEWS_QTY_CODE] = branch_review_facts.get(branch_id, 0.0)
    branch_manual_opz = await _manual_fact_values_for_role_periods(
        db,
        role_periods_by_company,
        OPZ_QTY_CODE,
        start,
        end,
        legacy_manual_months,
    )
    _apply_manual_opz(branch_fact, branch_manual_opz.get(branch_id, 0.0))
    parent_group = {
        'company_id': branch_id,
        'title': branch['title'],
        'scope': 'branch',
        'metrics': _metric_cells(branch_plan, branch_fact),
    }
    diagnostics = _client_fact_diagnostics(branch_id, groups)
    branch_admin_periods = _merge_date_periods([
        period
        for periods in role_periods_by_company.get(branch_id, {}).values()
        for period in periods
    ])
    if branch_admin_periods:
        schedule_diagnostic = await _staff_schedule_coverage_diagnostic(
            db,
            start,
            end,
            branch_id,
            branch['title'],
            factual_at=factual_at,
            periods=branch_admin_periods,
        )
        if schedule_diagnostic is not None:
            diagnostics.append(schedule_diagnostic)
    return parent_group, diagnostics


async def _filter_groups_by_level(
    db: AsyncSession,
    groups: list[dict[str, Any]],
    end: date,
    position_ids: frozenset[int],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Keep the barber rows whose level (position id as of the period end) is in `position_ids`.

    Administrators and rows of unknown category carry no level and never match. Returns the kept rows and
    the `level_filter` echo: the requested ids and the distinct level titles of the rows that matched.
    """
    candidates = [
        group for group in groups
        if group.get('staff_id') is not None and group.get('category') == 'barber'
    ]
    positions = await _staff_positions_for_period(db, [int(group['staff_id']) for group in candidates], end)
    kept = [group for group in candidates if positions[int(group['staff_id'])][0] in position_ids]
    titles = {}
    for group in kept:
        title = positions[int(group['staff_id'])][1]
        titles.setdefault(level_key(title), title)
    return kept, {'position_ids': sorted(position_ids), 'titles': sorted(title for title in titles.values() if title)}


def staff_filter_echo(staff_ids: Collection[int]) -> dict[str, Any]:
    """`staff_filter` of a response about a chosen group of people, so the page can title the view."""
    return {'staff_ids': sorted(staff_ids), 'staff_count': len(staff_ids)}


async def _staff_without_rows(
    db: AsyncSession, chosen_ids: Collection[int], groups: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Chosen people the Plan/fact has no row for: no plan and no visits in the period (`_is_visible_staff_row`).

    Without them named, a chosen barber on leave silently vanished from the table under «3 selected».
    """
    shown = {group.get('staff_id') for group in groups}
    missing = sorted(set(chosen_ids) - shown)
    if not missing:
        return []
    rows = (await db.execute(
        select(Staff.id, Staff.name).where(Staff.id.in_(missing)).order_by(Staff.name.asc(), Staff.id.asc())
    )).all()
    return [{'staff_id': int(row.id), 'name': row.name} for row in rows]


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
    level_view = staff_position_ids is not None
    staff_view = level_view or staff_group is not None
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
    plan_start, plan_end = await _resolve_plan_period(db, start, end, company_ids)
    plans_by_company = await _plan_metric_components_by_company(db, plan_start, plan_end, company_ids)

    if company_id is not None:
        if not company_ids:
            empty = {
                'period': {'start': start.isoformat(), 'end': end.isoformat()},
                'plan_period': {'start': plan_start.isoformat(), 'end': plan_end.isoformat()},
                'view_scope': 'staff',
                'selected_staff': selected_staff,
                'selected_staff_plan': None,
                'metrics': list(PLAN_FACT_METRICS),
                'metric_sets': _metric_sets_payload(),
                'plan_rules': None,
                'diagnostics': [],
                'goods_kpi_execution': _goods_kpi_execution_payload([]),
                'groups': [],
            }
            if level_view:
                empty['level_filter'] = {'position_ids': sorted(staff_position_ids), 'titles': []}
            if staff_group is not None:
                empty['staff_filter'] = staff_filter_echo(staff_group)
            if for_ratings:
                empty['staff_leaderboards'] = _staff_leaderboards_payload([])
            return empty

        branch_id = company_ids[0]
        branch = branches[0]
        branch_opz_events = await _opz_events(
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
        if level_view:
            groups, level_filter = await _filter_groups_by_level(db, groups, end, staff_position_ids)
        elif staff_group is not None:
            groups = [group for group in groups if group.get('staff_id') in staff_group]
        selected_staff_plan = _selected_staff_plan_payload(selected_staff, groups)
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
                plans_by_company.get(branch_id, {}),
                factual_at,
            )
        extra_revenue_result = (
            await _extra_service_revenue_by_staff(db, start, end, [branch_id], factual_at) if for_ratings else None
        )

        payload = {
            'period': {'start': start.isoformat(), 'end': end.isoformat()},
            'plan_period': {'start': plan_start.isoformat(), 'end': plan_end.isoformat()},
            'view_scope': 'staff',
            'branch': branch,
            'selected_staff': selected_staff,
            'selected_staff_plan': selected_staff_plan,
            **({'parent_group': parent_group} if parent_group is not None else {}),
            'metrics': list(PLAN_FACT_METRICS),
            'metric_sets': _metric_sets_payload(),
            # Not money, so personal roles keep it even without the branch row; the ratings report never reads it.
            'plan_rules': None if for_ratings else await _plan_rules_for_branch(db, plan_start, plan_end, branch_id),
            'diagnostics': diagnostics,
            'goods_kpi_execution': _goods_kpi_execution_payload(groups),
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
            payload['staff_leaderboards'] = _staff_leaderboards_payload(
                groups,
                extra_revenue_by_staff=extra_revenue_result or {},
                extra_revenue_available=extra_revenue_result is not None,
                branch_groups=[parent_group] if parent_group is not None and staff_id is None else [],
            )
        return payload

    facts_by_company: dict[int, dict[str, float]] = {}
    opz_events_by_company: dict[int, list[OpzEvent]] = {}
    staff_groups_by_company: dict[int, list[dict[str, Any]]] = {}
    await _company_timezone_names(db, company_ids)
    # A group only has rows in the branches its members work in; the others would be computed to be thrown away.
    staff_company_ids = company_ids
    if staff_group:
        member_branches = set((await db.execute(
            select(Staff.company_id).where(Staff.id.in_(sorted(staff_group))).distinct()
        )).scalars().all())
        staff_company_ids = [branch_id for branch_id in company_ids if branch_id in member_branches]
    for branch_id in staff_company_ids:
        opz_events_by_company[branch_id] = await _opz_events(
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
    if not staff_view:
        role_periods_by_company = await _administrator_role_periods_by_company(
            db,
            start,
            end,
            company_ids,
        )
        legacy_manual_months = _countable_manual_months(start, end, factual_at)
        review_facts_by_company = await _manual_fact_values_for_role_periods(
            db,
            role_periods_by_company,
            REVIEWS_QTY_CODE,
            start,
            end,
            legacy_manual_months,
        )
        manual_opz_by_company = await _manual_fact_values_for_role_periods(
            db,
            role_periods_by_company,
            OPZ_QTY_CODE,
            start,
            end,
            legacy_manual_months,
        )
    for branch_id in staff_company_ids:
        if not staff_view:
            facts_by_company[branch_id][REVIEWS_QTY_CODE] = review_facts_by_company.get(branch_id, 0.0)
            _apply_manual_opz(facts_by_company[branch_id], manual_opz_by_company.get(branch_id, 0.0))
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
        network_plan = _sum_metric_components([plans_by_company.get(branch_id, {}) for branch_id in company_ids])
        # The network row is the sum of the branch rows, including the two average-check
        # components: the numerator is a sum of payment amounts, and the denominator counts
        # distinct appointment ids, each of which belongs to exactly one branch. Both are
        # additive, so recomputing them over the whole scope re-runs the heaviest query in
        # the report to land on the number the sum already holds. (`unique_clients` would
        # not be additive, which is why it is not one of these two and is not read here.)
        network_fact = _sum_metric_components([facts_by_company.get(branch_id, {}) for branch_id in company_ids])
        network_fact = _derive_metric_values(
            network_fact,
            include_zero_derived=True,
            prefer_explicit=False,
        )
        groups.append({
            'company_id': None,
            'title': 'Сеть',
            'scope': 'network',
            'metrics': _metric_cells(network_plan, network_fact),
        })

    for branch in ([] if staff_view else branches):
        branch_id = int(branch['id'])
        groups.append({
            'company_id': branch_id,
            'title': branch['title'],
            'scope': 'branch',
            'metrics': _metric_cells(
                plans_by_company.get(branch_id, {}),
                facts_by_company.get(branch_id, {}),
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
    diagnostics = []
    branch_title_by_id = {int(branch['id']): branch['title'] for branch in branches}
    for branch_id in company_ids:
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
            branch_title_by_id.get(branch_id),
            factual_at=factual_at,
            periods=admin_periods,
        )
        if schedule_diagnostic is not None:
            diagnostics.append(schedule_diagnostic)

    payload = {
        'period': {'start': start.isoformat(), 'end': end.isoformat()},
        'plan_period': {'start': plan_start.isoformat(), 'end': plan_end.isoformat()},
        'view_scope': 'staff' if staff_view else 'branch',
        'metrics': list(PLAN_FACT_METRICS),
        'metric_sets': _metric_sets_payload(),
        'diagnostics': diagnostics,
        'goods_kpi_execution': _goods_kpi_execution_payload(all_staff_groups),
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
        payload['staff_leaderboards'] = _staff_leaderboards_payload(
            all_staff_groups,
            extra_revenue_by_staff=extra_revenue_result or {},
            extra_revenue_available=extra_revenue_result is not None,
            branch_groups=[group for group in groups if group.get('scope') == 'branch'],
        )
    return payload


UNDEFINED_TABLE_SQLSTATE = '42P01'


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

    The catch is narrowed to a missing table (only a database stamped before migration 0004
    lacks one) on purpose: two of this function's callers are POST paths that treat `None` as
    "no restriction" and skip their own allow-check entirely, so swallowing a wider DBAPIError
    (a dropped connection, a lock timeout) would silently turn a write-path authorization check
    off instead of failing loudly. `ProgrammingError` alone is still Postgres's whole 42xxx
    class — syntax errors and a revoked grant (`insufficient_privilege`) included, not just
    undefined_table — so match the SQLSTATE and re-raise anything else in that class instead of
    reading it as "no restriction" too.
    """
    try:
        rows = await db.execute(select(PortalBranch.company_id).order_by(PortalBranch.id.asc()))
    except ProgrammingError as exc:
        if getattr(exc.orig, 'sqlstate', None) != UNDEFINED_TABLE_SQLSTATE:
            raise
        await db.rollback()
        return None
    company_ids = [row[0] for row in rows.all()]
    return company_ids or None


async def _resolve_allowed_company_ids(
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


async def fetch_tenant_branch_order(db: AsyncSession, portal_account_id: int) -> list[dict[str, Any]]:
    """The tenant's branches in the effective order, with whether the owner fixed that order."""
    rows = (
        await db.execute(
            select(Company.id, Company.title, PortalBranch.sort_order)
            .select_from(PortalBranch)
            .join(Company, Company.id == PortalBranch.company_id)
            .where(PortalBranch.portal_account_id == portal_account_id)
            .order_by(*branch_order_by())
        )
    ).all()
    return [{'id': row.id, 'title': row.title, 'sort_order': row.sort_order} for row in rows]


async def save_branch_order(db: AsyncSession, portal_account_id: int, company_ids: list[int]) -> list[int]:
    """Store the owner's branch order; an empty list drops it and restores the default order.

    Raises:
        ValueError: the list is not exactly the tenant's branches, each once. A partial list would leave
            the rest on the default order and interleave unpredictably with the chosen ones.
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
    if company_ids and sorted(company_ids) != sorted(branch.company_id for branch in branches):
        raise ValueError('company_ids must list each branch of the tenant exactly once')
    position = {company_id: index for index, company_id in enumerate(company_ids)}
    for branch in branches:
        branch.sort_order = position.get(branch.company_id)
    return list(company_ids)


async def fetch_branches(
    db: AsyncSession,
    allowed_company_ids: Optional[list[int]] = None,
    force_allowed: bool = False,
) -> list[dict[str, Any]]:
    allowed = await _resolve_allowed_company_ids(db, allowed_company_ids, force_allowed)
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
