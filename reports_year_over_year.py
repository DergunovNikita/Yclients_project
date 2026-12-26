"""Builder for the year-over-year report."""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import and_, case, extract, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from branches import appointment_company_ids
from dashboard_filters import (
    COMPLETED_ATTENDANCE,
    MIN_REPORT_DATE,
    SERVICE_SOLD_ITEM_TYPE,
    DateRange,
    ReportingWindow,
    StaffSelection,
    appointment_factual_at_condition,
    appt_revenue_filters,
    business_appointment_condition,
    coerce_date,
    company_scope_clause,
    day_window,
    _direct_payment_filters,
    direct_revenue_classifiers,
    _direct_revenue_stmt,
    factual_branch_date,
    fetch_reporting_windows,
    financial_account_join,
    financial_appointment_branches_union,
    physical_account_condition,
    reporting_window_clause,
    service_paid_filters,
    service_revenue_union,
    staff_match,
)
from dashboard_service import _opz_split_fields, _pct_change
from manual_fact_values import manual_opz_by_month
from opz_events import OpzEvent, first_visit_join, scope_opz_events
from kpi_groups import ACTIVE_GROUP_LINK, IS_EXTRA_GROUP, group_timeline, transaction_group_on
from models import AccountCatalog, Appointment, FinancialTransaction, SyncSourceState, Transaction
from report_payload import (
    DATE_FORMAT,
    MONEY_FORMAT,
    NUMBER_FORMAT,
    PERCENT_FORMAT,
    TEXT_FORMAT,
    ReportRequest,
    chart,
    table,
    without_empty_columns,
)


# Goods movements (`goods_transactions_detail`) only fed a units-sold figure the report never showed; the goods
# revenue column comes from payments, which `financial_transactions_detail` certifies.
YOY_SOURCES = (
    'appointments_detail',
    'financial_transactions_detail',
)


_YOY_ANNUAL_ZERO: dict[str, float | int] = {
    'revenue': 0.0,
    'service_revenue': 0.0,
    'goods_revenue': 0.0,
    'topup_revenue': 0.0,
    'appointments': 0,
    'first_visits': 0,
    'unique_clients': 0,
    'extra_service_count': 0.0,
}
_YOY_MONTHLY_ZERO: dict[str, float | int] = {
    key: value for key, value in _YOY_ANNUAL_ZERO.items() if key not in ('unique_clients', 'extra_service_count')
}


async def _yoy_appointment_facts(
    db: AsyncSession,
    start: date,
    end: date,
    company_id: int | None,
    staff_id: StaffSelection | None,
    allowed_company_ids: list[int] | None,
    factual_at: datetime | None,
) -> tuple[dict[int, dict[str, float | int]], dict[int, dict[int, dict[str, float | int]]]]:
    """Completed visits, clients, extra-service units and first visits: `({year: fields}, {year: {month: fields}})`."""
    annual: dict[int, dict[str, float | int]] = {}
    monthly: dict[int, dict[int, dict[str, float | int]]] = {}
    timeline = await group_timeline(db)

    appointment_year = extract('year', Appointment.date)
    appointment_month = extract('month', Appointment.date)
    appointment_filters = [
        appt_revenue_filters(
            start,
            end,
            company_id,
            staff_id,
            allowed_company_ids=allowed_company_ids,
            factual_at=factual_at,
        )
    ]
    extra_amount = case(
        (IS_EXTRA_GROUP, func.coalesce(Transaction.amount, 0)),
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
            .outerjoin(ACTIVE_GROUP_LINK, transaction_group_on(timeline))
            .where(*appointment_filters)
            .group_by(appointment_year)
        )
    ).all()
    for row in appointment_annual_rows:
        annual.setdefault(int(row.year), {}).update(
            appointments=int(row.appointments or 0),
            unique_clients=int(row.unique_clients or 0),
            extra_service_count=float(row.extra_service_count or 0),
        )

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
        monthly.setdefault(int(row.year), {}).setdefault(int(row.month), {})['appointments'] = int(
            row.appointments or 0
        )

    # The bases of OPZ after a first visit; the rest of the completed visits are the repeat base.
    first_days, on_first_day = first_visit_join(DateRange(start, end), company_id, allowed_company_ids)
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
        year = int(row.year)
        first_visits = int(row.first_visits or 0)
        year_bucket = annual.setdefault(year, {})
        year_bucket['first_visits'] = year_bucket.get('first_visits', 0) + first_visits
        monthly.setdefault(year, {}).setdefault(int(row.month), {})['first_visits'] = first_visits
    return annual, monthly


async def _yoy_revenue_facts(
    db: AsyncSession,
    start: date,
    end: date,
    company_id: int | None,
    staff_id: StaffSelection | None,
    allowed_company_ids: list[int] | None,
    factual_at: datetime | None,
) -> tuple[dict[int, dict[str, float]], dict[int, dict[int, dict[str, float]]]]:
    """Service, goods and top-up revenue by payment date: `({year: fields}, {year: {month: fields}})`."""
    annual: dict[int, dict[str, float]] = {}
    monthly: dict[int, dict[int, dict[str, float]]] = {}

    def add(year: int, month: int, **revenue: float) -> None:
        year_bucket = annual.setdefault(year, {})
        for field, value in revenue.items():
            year_bucket[field] = year_bucket.get(field, 0.0) + value
        monthly.setdefault(year, {}).setdefault(month, {}).update(revenue)

    payment_year = extract('year', FinancialTransaction.date)
    payment_month = extract('month', FinancialTransaction.date)
    service_filters = [
        service_paid_filters(
            start,
            end,
            company_id,
            staff_id,
            allowed_company_ids=allowed_company_ids,
            factual_at=factual_at,
        ),
        physical_account_condition(),
    ]
    service_branches = financial_appointment_branches_union(
        lambda join_condition: (
            select(
                payment_year.label('year'),
                payment_month.label('month'),
                FinancialTransaction.amount.label('amount'),
            )
            .select_from(FinancialTransaction)
            .join(Appointment, join_condition)
            .outerjoin(AccountCatalog, financial_account_join())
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
        add(int(row.year), int(row.month), service_revenue=float(row.service_revenue or 0))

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
        add(
            int(row.year),
            int(row.month),
            goods_revenue=float(row.goods_revenue or 0),
            topup_revenue=float(row.topup_revenue or 0),
        )
    return annual, monthly


async def _yoy_dependencies(
    db: AsyncSession,
    start: date,
    end: date,
    company_id: int | None,
    staff_id: StaffSelection | None,
    allowed_company_ids: list[int] | None,
    factual_at: datetime | None,
) -> dict[str, Any]:
    """The span of visits the payments of each year and month rest on, per branch.

    Shape: `{'annual': {year: {company_id: (first, last)}}, 'monthly': {year: {month: {company_id: (first, last)}}}}`.
    Not `service_paid_filters`: the span also takes payments nobody is credited with and ties the staff filter
    to two kinds of row. The differences are deliberate and pinned by `tests/test_yoy_dependencies.py`.
    """
    payment_year = extract('year', FinancialTransaction.date)
    payment_month = extract('month', FinancialTransaction.date)
    direct_component = or_(*direct_revenue_classifiers(staff_id))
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
        physical_account_condition(),
        dependency_component,
        # Both anchors, matching service_paid_filters. Without the visit anchor a
        # payment this report already excludes would still widen the appointment
        # coverage this year demands, blanking the branch's opening year.
        reporting_window_clause(FinancialTransaction.company_id, FinancialTransaction.date),
        reporting_window_clause(Appointment.company_id, Appointment.date),
    ]
    dependency_scope = company_scope_clause(
        FinancialTransaction.company_id, company_id, allowed_company_ids
    )
    if dependency_scope is not None:
        dependency_filters.append(dependency_scope)
    if staff_id is not None:
        dependency_filters.append(or_(
            and_(
                FinancialTransaction.sold_item_type == SERVICE_SOLD_ITEM_TYPE,
                staff_match(Appointment.staff_id, staff_id),
            ),
            and_(
                FinancialTransaction.master_id.is_(None),
                direct_component,
            ),
        ))
    if factual_at is not None:
        dependency_filters.extend((
            FinancialTransaction.date <= factual_at,
            appointment_factual_at_condition(factual_at),
        ))
    dependency_branches = financial_appointment_branches_union(
        lambda join_condition: (
            select(
                FinancialTransaction.company_id.label('company_id'),
                payment_year.label('year'),
                payment_month.label('month'),
                Appointment.date.label('appointment_date'),
            )
            .select_from(FinancialTransaction)
            .join(Appointment, join_condition)
            .outerjoin(AccountCatalog, financial_account_join())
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
    annual: dict[int, dict[int, tuple[date, date]]] = {}
    monthly: dict[int, dict[int, dict[int, tuple[date, date]]]] = {}
    for row in dependency_rows:
        dependency_start = coerce_date(row.appointment_start)
        dependency_end = coerce_date(row.appointment_end)
        year = int(row.year)
        item_company_id = int(row.company_id)
        year_spans = annual.setdefault(year, {})
        current = year_spans.get(item_company_id)
        year_spans[item_company_id] = (
            min(current[0], dependency_start) if current else dependency_start,
            max(current[1], dependency_end) if current else dependency_end,
        )
        monthly.setdefault(year, {}).setdefault(int(row.month), {})[item_company_id] = (
            dependency_start,
            dependency_end,
        )
    return {'annual': annual, 'monthly': monthly}


def _with_revenue_total(values: dict[str, float | int]) -> dict[str, float | int]:
    # Plain left-to-right addition, like the Overview: `sum()` of floats is compensated and lands one ulp away.
    values['revenue'] = (
        float(values['service_revenue']) + float(values['goods_revenue']) + float(values['topup_revenue'])
    )
    return values


async def fetch_year_over_year_facts(
    db: AsyncSession,
    start: date,
    end: date,
    company_id: int | None = None,
    staff_id: StaffSelection | None = None,
    allowed_company_ids: list[int] | None = None,
    factual_at: datetime | None = None,
) -> dict[str, Any]:
    """Batch annual/monthly facts using the Overview/plan-fact primitives."""
    scope = (db, start, end, company_id, staff_id, allowed_company_ids, factual_at)
    appointment_annual, appointment_monthly = await _yoy_appointment_facts(*scope)
    revenue_annual, revenue_monthly = await _yoy_revenue_facts(*scope)
    return {
        'annual': {
            year: _with_revenue_total(
                {**_YOY_ANNUAL_ZERO, **appointment_annual.get(year, {}), **revenue_annual.get(year, {})}
            )
            for year in {*appointment_annual, *revenue_annual}
        },
        'monthly': {
            year: {
                month: _with_revenue_total({
                    **_YOY_MONTHLY_ZERO,
                    **appointment_monthly.get(year, {}).get(month, {}),
                    **revenue_monthly.get(year, {}).get(month, {}),
                })
                for month in {*appointment_monthly.get(year, {}), *revenue_monthly.get(year, {})}
            }
            for year in {*appointment_monthly, *revenue_monthly}
        },
        'appointment_dependencies': await _yoy_dependencies(*scope),
    }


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
    company_id: int | None,
    staff_id: StaffSelection | None,
    allowed_company_ids: list[int] | None = None,
    factual_at: datetime | None = None,
) -> dict[str, Any]:
    """Load OPZ once per branch, returning annual and monthly counts.

    Events are counted per anchor visit, so the months of a year sum to the year. `counts` and
    `monthly_counts` carry the manual top-up; `monthly_first_visit_counts` and
    `monthly_repeat_visit_counts` split the calculated events by the anchor visit and carry no
    top-up. `appointment_dependencies` is the span of visits the year's events rest on;
    `monthly_appointment_dependencies` is the same per event month, as
    `{year: {month: {company_id: (first, last)}}}`.
    """
    company_ids = await appointment_company_ids(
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
    for item_company_id, event in await scope_opz_events(db, start, end, company_ids, staff_id, factual_at):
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
        manual_months = await manual_opz_by_month(db, start, end, company_ids, factual_at)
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


async def _year_over_year_activity_start(
    db: AsyncSession,
    company_id: int | None,
    staff_id: StaffSelection | None,
    allowed_company_ids: list[int],
    now: datetime,
) -> date | None:
    """The day of the first YClients record the report reads, if there is one.

    Every factual component opens the history: completed visits, paid services and goods/top-up payments, each
    selected by the builder the Overview sums it with. Goods movements are not read, so they do not open a year.
    """
    history = DateRange(MIN_REPORT_DATE, factual_branch_date(now))
    first_visit = await db.scalar(
        select(func.min(Appointment.date)).where(
            appt_revenue_filters(history.start, history.end, company_id, staff_id, allowed_company_ids, now)
        )
    )
    # Only a payment before the first visit can open an earlier year, and scanning the rest is most of the cost.
    payments = (
        history if first_visit is None
        else DateRange(history.start, coerce_date(first_visit) - timedelta(days=1))
    )
    payment_day = func.date(FinancialTransaction.date)
    paid_services = service_revenue_union(
        payments, company_id, staff_id, allowed_company_ids, now, extra_columns=(payment_day.label('day'),)
    )
    first_service_payment = await db.scalar(select(func.min(paid_services.c.day)))
    first_direct_payment = await db.scalar(
        select(func.min(payment_day))
        .select_from(FinancialTransaction)
        .outerjoin(AccountCatalog, financial_account_join())
        .where(
            *_direct_payment_filters(payments, company_id, allowed_company_ids, now),
            or_(*direct_revenue_classifiers(staff_id)),
        )
    )
    starts = [
        coerce_date(day)
        for day in (first_visit, first_service_payment, first_direct_payment)
        if day is not None
    ]
    return min(starts) if starts else None


async def _year_over_year_source_states(
    db: AsyncSession,
    scope_company_ids: list[int],
) -> dict[tuple[int, str], SyncSourceState]:
    if not scope_company_ids:
        return {}

    states = (
        await db.execute(
            select(SyncSourceState).where(
                SyncSourceState.company_id.in_(scope_company_ids),
                SyncSourceState.source.in_(YOY_SOURCES),
            )
        )
    ).scalars().all()
    return {(int(state.company_id), state.source): state for state in states}


def _branch_periods(
    scope_company_ids: list[int],
    period_start: date,
    period_end: date,
    reporting_windows: dict[int, ReportingWindow] | None,
) -> list[tuple[int, date, date]]:
    """Each branch with the part of the period inside its reporting window; a branch wholly outside is left out."""
    periods = []
    for company_id in scope_company_ids:
        # A branch contributes no facts outside its reporting window, so demanding sync
        # coverage there would blank a year the branch simply predates or has left — and a
        # branch that did not exist yet has no coverage to demand at all.
        # Unlike _source_coverage_status, which answers for a user-chosen range and calls
        # a fully unreportable period uncertifiable, the years here are derived from already
        # trimmed facts — a year outside every branch's window never reaches this function.
        window = (reporting_windows or {}).get(company_id)
        reportable = window.intersect(period_start, period_end) if window is not None else (period_start, period_end)
        if reportable is not None:
            periods.append((company_id, *reportable))
    return periods


# The sync marks a source covered to its run day in UTC and the report ends on the branch's own day, so a healthy
# source trails today by a day every night; two more days cover a failed run. A longer gap is a source that
# stopped: its year would be a sum of visits without money, not a late tail.
LOADING_TAIL_DAYS = 3


def _loading_tail_floor(branch_period_start: date, report_end: date) -> date:
    """The earliest day a source of the running period may end on and still count as being loaded."""
    return max(branch_period_start, report_end - timedelta(days=LOADING_TAIL_DAYS))


def _year_over_year_missing_sources(
    state_by_key: dict[tuple[int, str], SyncSourceState],
    scope_company_ids: list[int],
    period_start: date,
    period_end: date,
    required_sources: tuple[str, ...] = YOY_SOURCES,
    appointment_dependencies: dict[int, tuple[date, date]] | None = None,
    reporting_windows: dict[int, ReportingWindow] | None = None,
    report_end: date | None = None,
) -> list[str]:
    """Sources whose sync coverage leaves a hole in the period.

    `report_end` is the report's last day (today). A period that runs to it is still being loaded: until the
    first sync of a new day every source ends yesterday. Such a tail of a few days (`LOADING_TAIL_DAYS`) is not
    a hole — the row is shown to the day the source reaches (`_loaded_through`) — as long as the source has
    reached the period at all.
    """
    missing = set()
    for item_company_id, branch_period_start, branch_period_end in _branch_periods(
        scope_company_ids, period_start, period_end, reporting_windows
    ):
        still_loading = report_end is not None and branch_period_end >= report_end
        for source in required_sources:
            state = state_by_key.get((item_company_id, source))
            required_start = branch_period_start
            required_end = branch_period_end
            if source == 'appointments_detail' and appointment_dependencies:
                dependency = appointment_dependencies.get(item_company_id)
                if dependency is not None:
                    required_start = min(required_start, dependency[0])
                    required_end = max(required_end, dependency[1])
            if state is None or state.period_start > required_start:
                missing.add(source)
            elif state.period_end < required_end and not (
                still_loading and state.period_end >= _loading_tail_floor(branch_period_start, report_end)
            ):
                missing.add(source)
    return sorted(missing)


def _loaded_through(
    state_by_key: dict[tuple[int, str], SyncSourceState],
    scope_company_ids: list[int],
    period_start: date,
    report_end: date,
    reporting_windows: dict[int, ReportingWindow] | None = None,
) -> date:
    """The last day every source of the period that runs to the report's end is loaded to.

    A branch whose reporting window closed earlier ends on its own day and does not pull the date back; a source
    that stopped earlier than the loading tail is a hole (`_year_over_year_missing_sources`), not a late tail.
    """
    loaded = report_end
    for company_id, branch_period_start, branch_period_end in _branch_periods(
        scope_company_ids, period_start, report_end, reporting_windows
    ):
        if branch_period_end < report_end:
            continue
        for source in YOY_SOURCES:
            state = state_by_key.get((company_id, source))
            if state is not None and _loading_tail_floor(branch_period_start, report_end) <= state.period_end < loaded:
                loaded = state.period_end
    return loaded


# The keys `_opz_split_fields` fills, so the mask below cannot miss one it gains.
OPZ_SPLIT_METRICS = tuple(_opz_split_fields(0.0, 0.0, 0, 0))
VISIT_METRICS = ('appointments', 'extra_service_count', 'unique_clients', 'visits_per_client')
OPZ_METRICS = ('opz_qty', 'opz_pct', *OPZ_SPLIT_METRICS)
REVENUE_METRICS = ('revenue', 'service_revenue', 'goods_revenue', 'topup_revenue', 'avg_check')
# A month carries fewer metrics than a year, and the mask only touches the ones a row has.
MONTH_METRICS = (*REVENUE_METRICS, 'appointments', *OPZ_METRICS)


def _mask_unknown_metrics(row: dict[str, Any], missing_sources: list[str], opz_missing: list[str]) -> None:
    """Blank the metrics of a yearly or monthly row its sources do not cover: no partial sum, no factual zero.

    `opz_missing` is the gap of the visits the row's OPZ events rest on: it hides OPZ and leaves the rest.
    """
    visits_known = 'appointments_detail' not in missing_sources
    payments_known = 'financial_transactions_detail' not in missing_sources
    unknown: tuple[str, ...] = ()
    if not visits_known:
        unknown += VISIT_METRICS
    if not visits_known or 'appointments_detail' in opz_missing:
        unknown += OPZ_METRICS
    if not (visits_known and payments_known):
        unknown += REVENUE_METRICS
    for metric in unknown:
        if metric in row:
            row[metric] = None


def _year_periods(activity_start: date, report_end: date) -> list[dict[str, Any]]:
    periods = []
    for year in range(activity_start.year, report_end.year + 1):
        calendar_start = date(year, 1, 1)
        calendar_end = date(year, 12, 31)
        period_start = max(calendar_start, activity_start)
        period_end = min(calendar_end, report_end)
        is_partial_year = (
            period_start != calendar_start
            or period_end != calendar_end
            or year == report_end.year
        )
        periods.append({
            'year': year,
            'start': period_start,
            'end': period_end,
            'is_partial_year': is_partial_year,
        })
    return periods


def _year_row(
    year: int,
    period: dict[str, Any],
    annual: dict[str, Any],
    opz_qty: float,
    opz_split: tuple[float, float],
) -> dict[str, Any]:
    appointments = int(annual.get('appointments') or 0)
    revenue = float(annual.get('revenue') or 0)
    unique_clients = int(annual.get('unique_clients') or 0)
    is_partial_year = bool(period['is_partial_year'])
    return {
        'year': year,
        'period_start': period['start'].isoformat(),
        'period_end': period['end'].isoformat(),
        'revenue': revenue,
        'service_revenue': float(annual.get('service_revenue') or 0),
        'goods_revenue': float(annual.get('goods_revenue') or 0),
        'topup_revenue': float(annual.get('topup_revenue') or 0),
        'appointments': appointments,
        'extra_service_count': float(annual.get('extra_service_count') or 0),
        'unique_clients': unique_clients,
        # No completed visits means no average check, visits per client or OPZ rate; a zero would draw a real bar.
        'avg_check': revenue / appointments if appointments else None,
        'visits_per_client': (appointments / unique_clients if unique_clients else 0.0) if appointments else None,
        'opz_qty': opz_qty,
        'opz_pct': 100.0 * opz_qty / appointments if appointments else None,
        **_opz_split_fields(*opz_split, appointments, int(annual.get('first_visits') or 0)),
        'source_status': 'ready',
        'missing_components': [],
        'is_partial_year': is_partial_year,
        'period_status': 'Неполный' if is_partial_year else 'Полный',
    }


def _monthly_yoy_rows(
    year: int,
    monthly_facts: dict[int, dict[str, Any]],
    period_start: date,
    period_end: date,
    state_by_key: dict[tuple[int, str], SyncSourceState],
    scope_company_ids: list[int],
    appointment_dependencies: dict[int, dict[int, tuple[date, date]]] | None = None,
    reporting_windows: dict[int, ReportingWindow] | None = None,
    opz_counts: dict[int, float] | None = None,
    opz_dependencies: dict[int, dict[int, tuple[date, date]]] | None = None,
    opz_split_counts: tuple[dict[int, float], dict[int, float]] = ({}, {}),
    report_end: date | None = None,
) -> list[dict[str, Any]]:
    metrics = ('revenue', 'service_revenue', 'goods_revenue', 'topup_revenue', 'appointments', 'first_visits')
    monthly = {
        month: {metric: float(monthly_facts.get(month, {}).get(metric) or 0) for metric in metrics}
        for month in range(1, 13)
    }

    rows = []
    for month, values in monthly.items():
        month_start = date(year, month, 1)
        month_end = date(year + (month == 12), 1 if month == 12 else month + 1, 1) - timedelta(days=1)
        label = {'year': year, 'month': month, 'month_label': f'{month:02d}'}
        if month_end < period_start or month_start > period_end:
            # Before the first record or after today: not a hole in the sync, so no source is named.
            rows.append({**label, **dict.fromkeys(MONTH_METRICS), 'source_status': 'partial', 'missing_components': []})
            continue
        slice_start = max(month_start, period_start)
        slice_end = min(month_end, period_end)
        missing_sources = _year_over_year_missing_sources(
            state_by_key,
            scope_company_ids,
            slice_start,
            slice_end,
            YOY_SOURCES,
            (appointment_dependencies or {}).get(month),
            reporting_windows,
            report_end,
        )
        opz_missing = _year_over_year_missing_sources(
            state_by_key,
            scope_company_ids,
            slice_start,
            slice_end,
            required_sources=('appointments_detail',),
            appointment_dependencies=(opz_dependencies or {}).get(month),
            reporting_windows=reporting_windows,
            report_end=report_end,
        )
        opz_qty = float((opz_counts or {}).get(month, 0.0))
        visits = values['appointments']
        row = {
            **label,
            'revenue': values['revenue'],
            'service_revenue': values['service_revenue'],
            'goods_revenue': values['goods_revenue'],
            'topup_revenue': values['topup_revenue'],
            'appointments': visits,
            # Same formulas as the annual row. A month with no visits has no average check and no rate
            # rather than zero ones.
            'avg_check': values['revenue'] / visits if visits else None,
            'opz_qty': opz_qty,
            'opz_pct': 100.0 * opz_qty / visits if visits else None,
            **_opz_split_fields(
                *(float(counts.get(month, 0.0)) for counts in opz_split_counts),
                visits,
                values['first_visits'],
            ),
            'source_status': 'partial' if missing_sources or opz_missing else 'ready',
            'missing_components': sorted({*missing_sources, *opz_missing}),
        }
        _mask_unknown_metrics(row, missing_sources, opz_missing)
        rows.append(row)
    return rows


def _with_year_changes(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    previous: dict[str, Any] | None = None
    out = []
    for row in sorted(rows, key=lambda item: item['year']):
        enriched = dict(row)
        # A full year spans 1 January to 31 December, so two full years are always the same shape.
        comparable_period = (
            previous is not None
            and not row.get('is_partial_year')
            and not previous.get('is_partial_year')
        )
        for metric in (
            'revenue',
            'appointments',
            'avg_check',
            'unique_clients',
            'opz_qty',
            'opz_pct',
            'opz_first_visit_pct',
            'opz_repeat_visit_pct',
        ):
            metric_comparable = (
                comparable_period
                and row.get(metric) is not None
                and previous.get(metric) is not None
            )
            enriched[f'{metric}_change_pct'] = (
                _pct_change(float(row[metric]), float(previous[metric]))
                if metric_comparable
                else None
            )
        out.append(enriched)
        previous = row
    return out


# (metric, series label, format, (by-year chart id and title, month-by-month chart id and title))
YEAR_OVER_YEAR_CHART_METRICS = (
    (
        'revenue', 'Выручка', MONEY_FORMAT,
        ('year_revenue', 'Выручка по годам', 'monthly_revenue_yoy', 'Помесячная выручка год к году'),
    ),
    (
        'appointments', 'Визиты', NUMBER_FORMAT,
        ('year_appointments', 'Визиты по годам', 'monthly_appointments_yoy', 'Помесячные визиты год к году'),
    ),
    (
        'avg_check', 'Средний чек', MONEY_FORMAT,
        ('year_avg_check', 'Средний чек по годам', 'monthly_avg_check_yoy', 'Помесячный средний чек год к году'),
    ),
    (
        'opz_qty', 'ОПЗ', NUMBER_FORMAT,
        ('year_opz', 'ОПЗ по годам', 'monthly_opz_yoy', 'Помесячные ОПЗ год к году'),
    ),
    (
        'opz_pct', 'ОПЗ %', PERCENT_FORMAT,
        ('year_opz_pct', 'ОПЗ % по годам', 'monthly_opz_pct_yoy', 'Помесячный ОПЗ % год к году'),
    ),
)


def _year_and_month_charts(
    year_rows: list[dict[str, Any]],
    monthly_by_year: dict[int, list[dict[str, Any]]],
    metric: str,
    label: str,
    fmt: str,
    ids: tuple[str, str, str, str],
    skip_empty_years: bool = False,
    note: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """A metric by year (bars) next to its month-by-month year-over-year lines.

    With `skip_empty_years` a year with no value in any month is left off the lines, and the
    remaining ones keep the colour they would have had, so they match the neighbouring charts.
    """
    year_id, year_title, month_id, month_title = ids
    series = []
    for position, year in enumerate(sorted(monthly_by_year)):
        values = [row[metric] for row in monthly_by_year[year]]
        if skip_empty_years and all(value is None for value in values):
            continue
        item = {'label': str(year), 'data': values, 'format': fmt}
        if skip_empty_years:
            item['colorIndex'] = position
        series.append(item)
    return (
        chart(
            year_id,
            year_title,
            'bar',
            [str(row['year']) for row in year_rows],
            [{'label': label, 'data': [row[metric] for row in year_rows], 'format': fmt}],
            note=note,
        ),
        chart(month_id, month_title, 'line', [f'{month:02d}' for month in range(1, 13)], series, note=note),
    )


def _partial_years_note(year_rows: list[dict[str, Any]]) -> str | None:
    """Caption of the charts: which years are not whole and where they are cut, e.g. «2026 — по 24.12»."""
    parts = []
    for row in year_rows:
        if not row['is_partial_year']:
            continue
        year = int(row['year'])
        start = date.fromisoformat(row['period_start'])
        end = date.fromisoformat(row['period_end'])
        bounds = []
        if start != date(year, 1, 1):
            bounds.append(f'с {start:%d.%m}')
        # The running year (the last row) is not whole even on 31 December: the day is not over.
        if end != date(year, 12, 31) or row is year_rows[-1]:
            bounds.append(f'по {end:%d.%m}')
        parts.append(f'{year} — {" ".join(bounds)}')
    if not parts:
        return None
    return f'{"Неполный год" if len(parts) == 1 else "Неполные годы"}: {", ".join(parts)}'


async def build_year_over_year(req: ReportRequest) -> dict[str, Any]:
    base = req.base
    db = req.db
    report_now = req.factual_at
    scope_company_ids = req.allowed_company_ids
    activity_start = await _year_over_year_activity_start(
        db, req.company_id, req.staff_id, scope_company_ids, report_now
    )
    if activity_start is None:
        base['source_status'] = 'partial'
        base['notes'].append({
            'kind': 'missing',
            'title': 'Нет фактических записей YClients',
            'text': 'Для выбранного среза пока нельзя определить границы истории.',
        })
        return base

    report_end = factual_branch_date(report_now)
    opz_facts = await fetch_opz_year_facts(
        db, activity_start, report_end, req.company_id, req.staff_id, scope_company_ids, factual_at=report_now
    )
    opz_by_year = opz_facts['counts']
    opz_split_by_year = (opz_facts['monthly_first_visit_counts'], opz_facts['monthly_repeat_visit_counts'])
    opz_dependencies_by_year = opz_facts['appointment_dependencies']
    periods = _year_periods(activity_start, report_end)
    state_by_key = await _year_over_year_source_states(db, scope_company_ids)
    reporting_windows = await fetch_reporting_windows(db, scope_company_ids)
    fact_rows = await fetch_year_over_year_facts(
        db,
        activity_start,
        report_end,
        req.company_id,
        req.staff_id,
        scope_company_ids,
        factual_at=report_now,
    )
    year_rows = []
    monthly_by_year: dict[int, list[dict[str, Any]]] = {}

    for period in periods:
        period_start = period['start']
        period_end = period['end']
        year = int(period['year'])
        year_row = _year_row(
            year,
            period,
            fact_rows['annual'].get(year, {}),
            float(opz_by_year.get(year, 0.0)),
            tuple(sum(counts.get(year, {}).values()) for counts in opz_split_by_year),
        )
        technical_missing = _year_over_year_missing_sources(
            state_by_key,
            scope_company_ids,
            period_start,
            period_end,
            appointment_dependencies=fact_rows['appointment_dependencies']['annual'].get(year),
            reporting_windows=reporting_windows,
            report_end=report_end,
        )
        opz_missing = _year_over_year_missing_sources(
            state_by_key,
            scope_company_ids,
            period_start,
            period_end,
            required_sources=('appointments_detail',),
            appointment_dependencies=opz_dependencies_by_year.get(year),
            reporting_windows=reporting_windows,
            report_end=report_end,
        )
        if period_end == report_end:
            # The running year is shown to the day its sources reach, and says so, instead of going blank.
            year_row['period_end'] = _loaded_through(
                state_by_key, scope_company_ids, period_start, report_end, reporting_windows
            ).isoformat()
        year_row['missing_components'] = sorted({
            *year_row['missing_components'],
            *technical_missing,
            *opz_missing,
        })
        if year_row['missing_components']:
            year_row['source_status'] = 'partial'
        year_row['coverage'] = 'Полное' if year_row['source_status'] == 'ready' else 'Неполное'
        _mask_unknown_metrics(year_row, technical_missing, opz_missing)
        year_rows.append(year_row)
        monthly_by_year[year] = _monthly_yoy_rows(
            year,
            fact_rows['monthly'].get(year, {}),
            period_start,
            period_end,
            state_by_key,
            scope_company_ids,
            fact_rows['appointment_dependencies']['monthly'].get(year),
            reporting_windows,
            opz_facts['monthly_counts'].get(year),
            opz_facts['monthly_appointment_dependencies'].get(year),
            tuple(counts.get(year, {}) for counts in opz_split_by_year),
            report_end=report_end,
        )

    year_rows = _with_year_changes(year_rows)
    monthly_rows = [
        row
        for year in sorted(monthly_by_year)
        for row in monthly_by_year[year]
    ]

    base['notes'].append({
        'kind': 'formula',
        'title': 'Единая формула с Обзором и План/факт',
        'text': (
            'Выручка, завершённые визиты и средний чек рассчитаны по тем же '
            'оплаченным компонентам и бизнес-фильтрам. Первый и последний годы '
            'показываются за их фактический период. ОПЗ считается по формуле Обзора: '
            'одно событие на визит, после которого клиент записался, поэтому месяцы '
            'складываются в год. ОПЗ после первого и после повторного визита считаются '
            'от своих визитов (первых в филиале и остальных) и ручную добавку не включают. '
            'Ручные добавки ОПЗ входят в итог филиала и сети и не учитываются при фильтре '
            'по сотруднику.'
        ),
    })
    partial_rows = [row for row in year_rows if row.get('source_status') != 'ready']
    if partial_rows:
        base['source_status'] = 'partial'
        base['missing_sources'] = sorted({
            component
            for row in partial_rows
            for component in row.get('missing_components', [])
        })
        base['notes'].append({
            'kind': 'warning',
            'title': 'Есть технически неполные компоненты',
            'text': 'Годы сохранены в отчёте; доступные факты показаны вместе со статусом покрытия.',
        })
    base['period'] = {
        'start': activity_start.isoformat(),
        'end': report_end.isoformat(),
        'granularity': 'month',
    }
    # No cards: the latest year is almost always partial, so its change cards only showed a dash, and
    # its values are already the last bar of every by-year chart. The report has no period to pick.
    # The grid is two columns wide, so each metric is a row: by year on the left, its
    # month-by-month year-over-year comparison on the right.
    partial_years = _partial_years_note(year_rows)
    base['charts'] = [
        year_chart
        for metric, label, fmt, ids in YEAR_OVER_YEAR_CHART_METRICS
        for year_chart in _year_and_month_charts(
            year_rows, monthly_by_year, metric, label, fmt, ids, note=partial_years
        )
    ]
    # A part with no visits in any year (a history of first visits only) has no rate to plot, and an
    # all-empty chart reads as a broken one, so its pair of charts and empty years are left out.
    for key, title in (('first', 'после первого визита'), ('repeat', 'после повторного визита')):
        metric = f'opz_{key}_visit_pct'
        if any(row[metric] is not None for row in year_rows):
            base['charts'].extend(_year_and_month_charts(
                year_rows,
                monthly_by_year,
                metric,
                'ОПЗ %',
                PERCENT_FORMAT,
                (
                    f'year_opz_{key}_visit_pct',
                    f'ОПЗ % {title} по годам',
                    f'monthly_opz_{key}_visit_pct_yoy',
                    f'Помесячный ОПЗ % {title} год к году',
                ),
                skip_empty_years=True,
                note=partial_years,
            ))
    base['tables'] = [
        table(
            'years',
            'Итоги по годам',
            without_empty_columns([
                ('year', 'Год', NUMBER_FORMAT),
                ('period_start', 'С', DATE_FORMAT),
                ('period_end', 'По', DATE_FORMAT),
                ('period_status', 'Период', TEXT_FORMAT),
                ('coverage', 'Покрытие', TEXT_FORMAT),
                ('revenue', 'Выручка', MONEY_FORMAT),
                ('revenue_change_pct', 'Выручка к прошлому году', PERCENT_FORMAT),
                ('appointments', 'Визиты', NUMBER_FORMAT),
                ('appointments_change_pct', 'Визиты к прошлому году', PERCENT_FORMAT),
                ('avg_check', 'Средний чек', MONEY_FORMAT),
                ('avg_check_change_pct', 'Средний чек к прошлому году', PERCENT_FORMAT),
                ('unique_clients', 'Клиенты', NUMBER_FORMAT),
                ('unique_clients_change_pct', 'Клиенты к прошлому году', PERCENT_FORMAT),
                ('service_revenue', 'Услуги', MONEY_FORMAT),
                ('goods_revenue', 'Товары', MONEY_FORMAT),
                ('topup_revenue', 'Пополнения', MONEY_FORMAT),
                ('extra_service_count', 'Доп. услуги', NUMBER_FORMAT),
                ('opz_qty', 'ОПЗ', NUMBER_FORMAT),
                ('opz_qty_change_pct', 'ОПЗ к прошлому году', PERCENT_FORMAT),
                ('opz_pct', 'ОПЗ %', PERCENT_FORMAT),
                ('opz_pct_change_pct', 'ОПЗ % к прошлому году', PERCENT_FORMAT),
                ('opz_first_visit_qty', 'ОПЗ после первого визита', NUMBER_FORMAT),
                ('opz_first_visit_pct', 'ОПЗ % после первого визита', PERCENT_FORMAT),
                ('opz_first_visit_pct_change_pct', 'ОПЗ % после первого визита к прошлому году', PERCENT_FORMAT),
                ('opz_repeat_visit_qty', 'ОПЗ после повторного визита', NUMBER_FORMAT),
                ('opz_repeat_visit_pct', 'ОПЗ % после повторного визита', PERCENT_FORMAT),
                ('opz_repeat_visit_pct_change_pct', 'ОПЗ % после повторного визита к прошлому году', PERCENT_FORMAT),
            ], year_rows, {'topup_revenue'}),
            year_rows,
            row_key='year',
            # «… к прошлому году» makes a header longer than its numbers; unwrapped it would stretch the table.
            wrap_headers=True,
        ),
        table(
            'months',
            'Итоги по месяцам',
            without_empty_columns([
                ('year', 'Год', NUMBER_FORMAT),
                ('month_label', 'Месяц', TEXT_FORMAT),
                ('revenue', 'Выручка', MONEY_FORMAT),
                ('appointments', 'Визиты', NUMBER_FORMAT),
                ('avg_check', 'Средний чек', MONEY_FORMAT),
                ('opz_qty', 'ОПЗ', NUMBER_FORMAT),
                ('opz_pct', 'ОПЗ %', PERCENT_FORMAT),
                ('opz_first_visit_qty', 'ОПЗ после первого визита', NUMBER_FORMAT),
                ('opz_first_visit_pct', 'ОПЗ % после первого визита', PERCENT_FORMAT),
                ('opz_repeat_visit_qty', 'ОПЗ после повторного визита', NUMBER_FORMAT),
                ('opz_repeat_visit_pct', 'ОПЗ % после повторного визита', PERCENT_FORMAT),
                ('service_revenue', 'Услуги', MONEY_FORMAT),
                ('goods_revenue', 'Товары', MONEY_FORMAT),
                ('topup_revenue', 'Пополнения', MONEY_FORMAT),
            ], monthly_rows, {'topup_revenue'}),
            monthly_rows,
        ),
    ]
    return base
