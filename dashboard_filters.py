"""SQL conditions, reporting windows and period types the dashboard shares with the report builders.

A leaf module: it reads `models`, `config` and `clock` and nothing from `dashboard_service`, which imports it.
Everything here is a predicate over the fact tables, a branch's reporting window, the types that carry a
request's period and staff filter, or a month and branch-timezone helper the layers above share; the only database
reads are `fetch_reporting_windows` and `company_timezone_names`.
"""

from __future__ import annotations

from calendar import monthrange
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, Literal, Optional, get_args
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import Boolean, String, and_, case, cast, exists, false, func, or_, select, union_all
from sqlalchemy import Date as SQLDate
from sqlalchemy import DateTime as SQLDateTime
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import aliased
from sqlalchemy.sql.expression import FunctionElement
from sqlalchemy.sql.visitors import InternalTraversal

import clock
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
    ServiceCatalog,
    Staff,
    Transaction,
)


GOODS_SALE_TYPE_ID = 1
SERVICE_SOLD_ITEM_TYPE = 'service'
GOODS_SOLD_ITEM_TYPE = 'goods_transaction'
COMPLETED_ATTENDANCE = 1
# Facts start in 2018; the bounds keep one request from sweeping thousands of empty months (and keep the
# half-open window arithmetic far from the ends of the calendar).
MIN_REPORT_DATE = date(2000, 1, 1)
MAX_REPORT_DATE = date(2099, 12, 31)
PERSONAL_ACCOUNT_TYPES = ('client_account', 'personal_account', 'account_replenishment')
PERSONAL_ACCOUNT_EXPENSE_MARKERS = ('пополн', 'личн', 'депозит')
NON_CASH_ACCOUNT_MARKERS = ('бонус', 'скид', 'лояльн', 'сертификат')
NON_COSMETICS_GOODS_MARKERS = ('сертификат', 'абонемент', 'налог')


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


# A staff filter is one person (`int`) or a group of people (`frozenset[int]`, see `staff_ids_for_levels`). Every
# `staff_id` parameter annotated `Optional[StaffSelection]` takes either, so it must never be passed to `int()` or
# compared with `==`: use `staff_match` (SQL) / `staff_in` (rows in memory). `is not None` still means "a staff
# filter is active", and an EMPTY group is a filter that matches nobody, never "no filter". The administrator
# paths keep `Optional[int]`: a group never reaches them (`admin_attribution.administrator_service_scope` answers
# "not an administrator" for a group). Plan/fact and the reports take a group too (several chosen people).
StaffSelection = int | frozenset[int]


def staff_match(column, selection: StaffSelection):
    """`column` is the selected person, or one of the selected group (nobody for an empty group)."""
    if isinstance(selection, frozenset):
        return column.in_(sorted(selection)) if selection else false()
    return column == selection


def staff_in(selection: StaffSelection, staff_id: Any) -> bool:
    """Python mirror of `staff_match` for rows already in memory."""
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


def financial_appointment_branches_union(build_select):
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
    reports_year_over_year.py's _year_over_year_activity_bounds, reports_operations.py's _staff_rows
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


def business_financial_master_condition(factual_at: Optional[datetime] = None):
    linked_conditions = [
        financial_appointment_match_condition(),
        business_appointment_condition(),
    ]
    if factual_at is not None:
        linked_conditions.append(appointment_factual_at_condition(factual_at))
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


def coerce_date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def company_scope_clause(column, company_id: Optional[int], allowed_company_ids: Optional[list[int]]):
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

    def left_before(self, day: date) -> bool:
        """The branch's last day is earlier than `day`: it had left the tenant by then."""
        return self.end is not None and self.end < day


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
        if (window := windows.get(int(branch['id']))) is None or not window.left_before(start)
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


def request_cache(db: AsyncSession, name: str) -> dict[Any, Any]:
    """The named per-request cache of the session, which lives for one request.

    Only the dict is shared: what a key means and when it misses stay with each reader, and the names are what
    tests and `staff_roles.ROLE_DERIVED_CACHES` refer to.
    """
    return db.info.setdefault(name, {})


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
    cache: dict[int, ReportingWindow] = request_cache(db, 'reporting_windows')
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
                start=coerce_date(row.reporting_start_date) if row.reporting_start_date else None,
                end=coerce_date(row.reporting_end_date) if row.reporting_end_date else None,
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
    return clock.utcnow()


def factual_branch_date(factual_at: Optional[datetime] = None) -> date:
    """Business day of a naive-UTC moment — branch time, not UTC.

    `factual_now()` is UTC, so taking `.date()` off it moves the business day three hours
    early for Moscow branches: between 00:00 and 03:00 local it still reads as yesterday.
    """
    moment = factual_at if factual_at is not None else factual_now()
    return moment.replace(tzinfo=UTC).astimezone(ZoneInfo(DEFAULT_BRANCH_TIMEZONE)).date()


def appointment_factual_at_condition(factual_at: datetime):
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


def appt_revenue_filters(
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
    scope = company_scope_clause(Appointment.company_id, company_id, allowed_company_ids)
    if scope is not None:
        parts.append(scope)
    if staff_id is not None:
        parts.append(staff_match(Appointment.staff_id, staff_id))
    if factual_at is not None:
        parts.append(appointment_factual_at_condition(factual_at))
    return and_(*parts)


def client_visit_filters(
    company_id: Optional[int],
    allowed_company_ids: Optional[list[int]],
    factual_at: Optional[datetime],
) -> list:
    """Completed, attributable visits of a known client: the history the Overview and the client reports read.

    No dates and no staff filter on purpose: a client's history is cut neither by the period nor by the master.
    """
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


def goods_revenue_filters(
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
    scope = company_scope_clause(GoodTransaction.company_id, company_id, allowed_company_ids)
    if scope is not None:
        parts.append(scope)
    if staff_id is not None:
        parts.append(staff_match(GoodTransaction.master_id, staff_id))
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


class DayShift(FunctionElement):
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


@compiles(DayShift)
def _compile_day_shift(element, compiler, **kw):
    (expr,) = element.clauses
    sign = '+' if element.days >= 0 else '-'
    return f'(CAST({compiler.process(expr, **kw)} AS DATE) {sign} {abs(element.days)})'


@compiles(DayShift, 'sqlite')
def _compile_day_shift_sqlite(element, compiler, **kw):
    (expr,) = element.clauses
    return f"date({compiler.process(expr, **kw)}, '{element.days:+d} days')"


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


def service_paid_filters(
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
    scope = company_scope_clause(Appointment.company_id, company_id, allowed_company_ids)
    if scope is not None:
        parts.append(scope)
    if staff_id is not None:
        parts.append(staff_match(Appointment.staff_id, staff_id))
    if factual_at is not None:
        parts.extend((
            FinancialTransaction.date <= factual_at,
            appointment_factual_at_condition(factual_at),
        ))
    return and_(*parts)


def goods_paid_filters(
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
        business_financial_master_condition(factual_at),
        reporting_window_clause(FinancialTransaction.company_id, FinancialTransaction.date),
    ]
    scope = company_scope_clause(FinancialTransaction.company_id, company_id, allowed_company_ids)
    if scope is not None:
        parts.append(scope)
    if staff_id is not None:
        parts.append(_financial_staff_attribution_condition(staff_id))
    if factual_at is not None:
        parts.append(FinancialTransaction.date <= factual_at)
    return and_(*parts)


def _financial_staff_attribution_condition(staff_id: StaffSelection):
    """Use the same deterministic master for filtering and returned rows."""
    return staff_match(_financial_attributed_staff_id(), staff_id)


def physical_account_condition():
    title = func.coalesce(AccountCatalog.title, '')
    return and_(*[~_TitleContains(title, marker) for marker in NON_CASH_ACCOUNT_MARKERS])


def _personal_account_condition():
    expense_title = func.coalesce(FinancialTransaction.expense_title, '')
    return or_(
        func.coalesce(FinancialTransaction.sold_item_type, '').in_(PERSONAL_ACCOUNT_TYPES),
        *[_TitleContains(expense_title, marker) for marker in PERSONAL_ACCOUNT_EXPENSE_MARKERS],
    )


def service_revenue_union(
    dr: DateRange,
    company_id: Optional[int],
    staff_id: Optional[StaffSelection],
    allowed_company_ids: Optional[list[int]],
    factual_at: Optional[datetime],
    extra_columns: tuple = (),
):
    """Paid service rows of completed visits, exactly the set the Overview's revenue sums.

    The rows are `service_paid_filters(...)` + `physical_account_condition()` — the filters
    fetch_top_services / fetch_revenue_daily / etc. share. `extra_columns` are labelled columns
    the caller wants to group by; they never change which rows are selected.
    """
    return financial_appointment_branches_union(
        lambda join_condition: (
            select(FinancialTransaction.amount.label('amount'), *extra_columns)
            .select_from(FinancialTransaction)
            .join(Appointment, join_condition)
            .outerjoin(AccountCatalog, financial_account_join())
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


def _direct_payment_filters(
    dr: DateRange,
    company_id: Optional[int],
    allowed_company_ids: Optional[list[int]],
    factual_at: Optional[datetime],
) -> list:
    """Row filter shared by goods, top-up and unclassified revenue (no Appointment join)."""
    filters = [
        FinancialTransaction.amount > 0,
        *day_window(FinancialTransaction.date, dr.start, dr.end),
        physical_account_condition(),
        reporting_window_clause(FinancialTransaction.company_id, FinancialTransaction.date),
    ]
    if factual_at is not None:
        filters.append(FinancialTransaction.date <= factual_at)
    filters.append(business_financial_master_condition(factual_at))
    scope = company_scope_clause(FinancialTransaction.company_id, company_id, allowed_company_ids)
    if scope is not None:
        filters.append(scope)
    return filters


def direct_revenue_classifiers(staff_id: Optional[StaffSelection] = None) -> tuple[Any, Any]:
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
    goods_condition, topup_condition = direct_revenue_classifiers(staff_id)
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
        .outerjoin(AccountCatalog, financial_account_join())
        .where(*filters)
    )
    if classified_only:
        stmt = stmt.where(or_(goods_condition, topup_condition))
    return stmt.group_by(*group_by) if group_by else stmt


def service_group_key(title_expr, service_id_expr):
    normalized_title = func.lower(func.replace(title_expr, 'ё', 'е'))
    return func.coalesce(func.nullif(normalized_title, ''), cast(service_id_expr, String))


def financial_account_join():
    return and_(
        AccountCatalog.company_id == FinancialTransaction.company_id,
        AccountCatalog.account_id == FinancialTransaction.account_id,
    )


def transaction_service_catalog_join():
    return and_(
        ServiceCatalog.service_id == Transaction.service_id,
        ServiceCatalog.company_id == Appointment.company_id,
    )


def _financial_service_catalog_join():
    return and_(
        ServiceCatalog.service_id == FinancialTransaction.sold_item_id,
        ServiceCatalog.company_id == Appointment.company_id,
    )


def coerce_time(value: Any) -> time | None:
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


async def company_timezone_names(
    db: AsyncSession,
    company_ids: list[int],
) -> dict[int, str | None]:
    cache: dict[int, str | None] = request_cache(db, 'company_timezone_names')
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


def branch_timezone(value: str | None) -> ZoneInfo:
    try:
        return ZoneInfo(value or DEFAULT_BRANCH_TIMEZONE)
    except ZoneInfoNotFoundError:
        return ZoneInfo(DEFAULT_BRANCH_TIMEZONE)


def local_event_moment(value: Optional[datetime], timezone: ZoneInfo) -> datetime | None:
    if value is None:
        return None
    source = value.replace(tzinfo=UTC) if value.tzinfo is None else value
    return source.astimezone(timezone).replace(tzinfo=None)


def schedule_slot_covers_local_moment(
    schedule_date: date,
    slot_from: Any,
    slot_to: Any,
    local_moment: datetime,
) -> bool:
    start_time = coerce_time(slot_from)
    end_time = coerce_time(slot_to)
    if start_time is None or end_time is None:
        return False
    start_moment = datetime.combine(schedule_date, start_time)
    end_day = schedule_date + timedelta(days=1) if end_time <= start_time else schedule_date
    end_moment = datetime.combine(end_day, end_time)
    return start_moment <= local_moment < end_moment


def month_slices(start: date, end: date) -> list[tuple[date, date]]:
    slices = []
    cursor = date(start.year, start.month, 1)
    while cursor <= end:
        month_end = date(cursor.year, cursor.month, monthrange(cursor.year, cursor.month)[1])
        slices.append((max(start, cursor), min(end, month_end)))
        cursor = month_end + timedelta(days=1)
    return slices


def branch_local_moment(appointment_datetime: Any, timezone_name: str) -> Any:
    """The visit's wall-clock moment in the branch's own timezone."""
    return func.timezone(timezone_name, func.timezone('UTC', appointment_datetime))


def plan_month_range(month: str) -> tuple[date, date]:
    raw = str(month or '').strip()
    try:
        parsed = datetime.strptime(raw, '%Y-%m')
    except ValueError:
        raise ValueError('month must be in YYYY-MM format') from None
    first = parsed.date()
    # Date arithmetic around a month at the edge of the calendar overflows.
    if not MIN_REPORT_DATE <= first <= MAX_REPORT_DATE:
        raise ValueError(f'month must be between {MIN_REPORT_DATE:%Y-%m} and {MAX_REPORT_DATE:%Y-%m}')
    return month_window(first, first)


def month_value(period_start: date) -> str:
    return f'{period_start.year:04d}-{period_start.month:02d}'


def month_window(start: date, end: date) -> tuple[date, date]:
    """Widen a period to the full months it touches."""
    return (
        date(start.year, start.month, 1),
        date(end.year, end.month, monthrange(end.year, end.month)[1]),
    )
