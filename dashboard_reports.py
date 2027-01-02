"""Report catalog and report-data builders for the product dashboard SPA."""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

import dashboard_filters
import reports_client_calls
import reports_clients
import reports_feedback
import reports_finance
import reports_goods
import reports_new_clients
import reports_operations
import reports_payments
import reports_regular_clients
import reports_services
import reports_team
import reports_year_over_year
from auth_scope import (
    CALL_REPORT_DENIED_DETAIL,
    FINANCIALS_DENIED_DETAIL,
    PAYMENT_TOTALS_DENIED_DETAIL,
    REPORT_USAGE_DENIED_DETAIL,
    YANDEX_PAY_DENIED_DETAIL,
    AccessContext,
    can_view_branch_payments,
    can_view_call_report,
    can_view_financials,
    can_view_report_usage,
    can_view_yandex_pay,
    has_capability,
)
from branches import appointment_company_ids, branch_order_by
from dashboard_filters import (
    COMPLETED_ATTENDANCE,
    DateRange,
    StaffSelection,
    business_appointment_condition,
    coerce_date,
)
from models import Appointment, Company, Staff
from payment_methods import DAILY_ENTRY_FROM
from report_common import mark_dismissed_staff
from report_payload import ReportInputError, ReportRequest
from role_capabilities import REPORT_CAPABILITY_GROUPS, report_capability

REPORT_GRANULARITIES = {'day', 'week', 'month'}


def _report_now() -> datetime:
    # Reports read the same clock as the rest of the dashboard, through the module so that
    # freezing the dashboard clock (`freeze_now`) reaches reports too.
    return dashboard_filters.factual_now()


# Platform-admin only (`can_view_report_usage`) and built by the route with a tenant, unlike every other report.
REPORT_USAGE_ID = 'report_usage'
REPORT_GROUP_ORDER = ('finance', 'services', 'team', 'operations', 'clients', 'goods', 'diagnostics')
# A group the owner can switch per role is a capability `reports.<group>`; only the platform-only group has none.
if {group for group, _ in REPORT_CAPABILITY_GROUPS} != set(REPORT_GROUP_ORDER) - {'diagnostics'}:
    raise RuntimeError('REPORT_GROUP_ORDER and the report capabilities of role_capabilities disagree')


ReportBuilder = Callable[[ReportRequest], Awaitable[dict[str, Any]]]


@dataclass(frozen=True)
class ReportDefinition:
    """One catalog entry. `builder` is the report's coroutine function and is not part of the payload."""

    id: str
    title: str
    description: str
    group: str
    themes: tuple[str, ...]
    roles: tuple[str, ...]
    builder: ReportBuilder
    # Whether the payload carries money. A role without the `revenue` metric cannot open such a report
    # or see it in the catalog; unknown ids fail closed the same way.
    requires_financials: bool
    granularity: bool = False
    compare: bool = False
    staff_filter: bool = True
    # Whether the report can be narrowed to barber levels (`staff_position_ids`).
    staff_level: bool = False
    date_range: bool = True
    aliases: tuple[str, ...] = ()

    def to_payload(self) -> dict[str, Any]:
        return {
            'id': self.id,
            'title': self.title,
            'description': self.description,
            'group': self.group,
            'themes': list(self.themes),
            'roles': list(self.roles),
            'filters': {
                'date_range': self.date_range,
                'staff': self.staff_filter,
                'staff_level': self.staff_level,
                'granularity': self.granularity,
                'compare': self.compare,
            },
            'aliases': list(self.aliases),
        }


_OWNER_ROLES = ('владельцу', 'управляющему')
_MANAGER_ROLES = ('управляющему', 'владельцу')
_FRONT_DESK_ROLES = ('администратору', 'управляющему')
_PLATFORM_ADMIN_ROLES = ('платформенному администратору',)

async def _refuse_report_usage(req: ReportRequest) -> dict[str, Any]:
    """The report needs a tenant, which a `ReportRequest` does not carry, so the route calls
    `report_usage.fetch_report_usage` directly and the dispatcher must never run it."""
    raise RuntimeError('report_usage is built by fetch_report_usage with an explicit tenant')


# The catalog: one row per report. Catalog order is REPORT_GROUP_ORDER, then the order of this list.
# `aliases` are retired ids that still resolve here, so old links and favourites keep working.
REPORT_DEFINITIONS: tuple[ReportDefinition, ...] = (
    ReportDefinition(
        id='financial_overview',
        title='Финансовый обзор',
        description=(
            'Выручка, средний чек и завершённые визиты по периодам: услуги, товары и пополнения отдельно, '
            'с динамикой по дням, неделям или месяцам.'
        ),
        group='finance',
        themes=('выручка', 'средний чек'),
        roles=_OWNER_ROLES,
        builder=reports_finance.build_financial_overview,
        requires_financials=True,
        granularity=True,
        compare=True,
        aliases=('revenue_dynamics', 'avg_check_dynamics', 'revenue_decomposition', 'day_overview'),
    ),
    ReportDefinition(
        id='payment_methods',
        title='Формы оплаты',
        description='Доли наличных, безналичных платежей, Яндекс Пэй и прочих касс в выручке по филиалам и месяцам.',
        group='finance',
        themes=('выручка',),
        roles=_OWNER_ROLES,
        builder=reports_payments.build_payment_methods,
        requires_financials=True,
        # Branch-level totals by payment form have no per-employee reading.
        staff_filter=False,
    ),
    ReportDefinition(
        id='yandex_pay_shifts',
        title='Яндекс Пэй по сменам',
        description=(
            'Доля Яндекс Пэй, введённого администратором, в безналичной выручке его смен: по администраторам '
            f'и периодам, с {DAILY_ENTRY_FROM:%d.%m.%Y}.'
        ),
        group='finance',
        themes=('выручка', 'смены'),
        roles=('владельцу', 'администратору'),
        builder=reports_payments.build_yandex_pay_shifts,
        # The money here is gated by its own `yandex_pay` code (`YANDEX_PAY_REPORTS`), not by `revenue`.
        requires_financials=False,
        granularity=True,
        compare=True,
    ),
    ReportDefinition(
        id='year_over_year',
        title='Сравнение по годам',
        description='Выручка, визиты, средний чек и ОПЗ по годам и по месяцам года к году.',
        group='finance',
        themes=('выручка', 'средний чек'),
        roles=_OWNER_ROLES,
        builder=reports_year_over_year.build_year_over_year,
        requires_financials=True,
        date_range=False,
        aliases=('seasonality',),
    ),
    ReportDefinition(
        id='avg_check_by_service',
        title='Услуги: количество, цена, выручка',
        description=(
            'Каждая услуга: сколько раз оказана, какую выручку и долю выручки даёт и по какой средней цене; '
            'дополнительные услуги отдельно.'
        ),
        group='services',
        themes=('услуги', 'средний чек'),
        roles=_OWNER_ROLES,
        builder=reports_services.build_avg_check_by_service,
        requires_financials=True,
        compare=True,
        aliases=('service_trends',),
    ),
    ReportDefinition(
        id='service_staff_profit',
        title='Услуги по мастерам',
        description='Услуги в разрезе мастеров: сколько раз каждый мастер оказал услугу, выручка и средняя цена.',
        group='services',
        themes=('услуги', 'мастера'),
        roles=_OWNER_ROLES,
        builder=reports_services.build_service_staff_profit,
        requires_financials=True,
        compare=True,
        aliases=('staff_services',),
    ),
    ReportDefinition(
        id='service_combos',
        title='Комбинации услуг',
        description='Какие услуги клиенты берут вместе в одном визите и как часто встречается каждая пара.',
        group='services',
        themes=('услуги',),
        roles=_OWNER_ROLES,
        builder=reports_services.build_service_combos,
        requires_financials=False,
        compare=True,
    ),
    ReportDefinition(
        id='staff_efficiency',
        title='Эффективность сотрудников',
        description='Сводка по сотрудникам: завершённые записи, клиенты, выручка услуг и выручка на запись.',
        group='team',
        themes=('мастера',),
        roles=_MANAGER_ROLES,
        builder=reports_operations.build_staff_efficiency,
        requires_financials=True,
        compare=True,
    ),
    ReportDefinition(
        id='staff_leaderboard',
        title='Рейтинги и топы',
        description=(
            'Рейтинги мастеров и администраторов по выручке, допуслугам, косметике, ОПЗ, отзывам '
            'и выполнению плана среднего чека.'
        ),
        group='team',
        themes=('мастера',),
        roles=_MANAGER_ROLES,
        builder=reports_team.build_staff_leaderboard,
        # A mixed report (OPZ, reviews and percentages next to money): the route strips the money columns.
        requires_financials=False,
        staff_level=True,
    ),
    ReportDefinition(
        id='peak_load',
        title='Загрузка по дням недели и часам',
        description=(
            'Завершённые визиты по дням недели и часам по местному времени филиала: '
            'когда загрузка пиковая, а когда кресла простаивают.'
        ),
        group='operations',
        themes=('записи',),
        roles=_MANAGER_ROLES,
        builder=reports_operations.build_peak_load,
        requires_financials=False,
        compare=True,
        aliases=('staff_time_heatmap',),
    ),
    ReportDefinition(
        id='bookings_dynamics',
        title='Записи и неявки',
        description='Динамика записей по периодам и мастерам: сколько записано, сколько завершено и сколько не пришло.',
        group='operations',
        themes=('записи',),
        roles=_MANAGER_ROLES,
        builder=reports_operations.build_bookings_dynamics,
        requires_financials=False,
        granularity=True,
        compare=True,
        aliases=('cancellation_analysis',),
    ),
    ReportDefinition(
        id='booking_channels',
        title='Каналы записи: онлайн и администратор',
        description='Сколько записей клиенты оформили сами онлайн и сколько создали сотрудники: по периодам и в долях.',
        group='operations',
        themes=('записи',),
        roles=_MANAGER_ROLES,
        builder=reports_operations.build_booking_channels,
        # Counts only: record totals and shares, no money anywhere in the payload.
        requires_financials=False,
        granularity=True,
        compare=True,
    ),
    ReportDefinition(
        id='new_vs_returning_cross',
        title='Новые и повторные клиенты',
        description=(
            'Сколько клиентов пришло впервые и сколько вернулось, их доли и изменение к прошлому периоду; '
            'ОПЗ после первого и повторного визита.'
        ),
        group='clients',
        themes=('клиенты',),
        roles=_FRONT_DESK_ROLES,
        builder=reports_clients.build_new_vs_returning_cross,
        # Counts only, and the Overview links here, so a role without revenue must reach it.
        requires_financials=False,
        compare=True,
    ),
    ReportDefinition(
        id='new_clients_by_master',
        title='Новые клиенты по мастерам',
        description=(
            'Кому из мастеров достались новые клиенты и какой у них возврат: сколько пришли ещё раз — в сеть и '
            'к тому же мастеру; то же по месяцам первого визита и лестница визитов с первого по пятый.'
        ),
        group='clients',
        themes=('клиенты', 'мастера'),
        roles=_MANAGER_ROLES,
        builder=reports_new_clients.build_new_clients_by_master,
        # Head counts and shares only; the payload carries no money.
        requires_financials=False,
        # «Возвратность новых клиентов» counted a branch card and a return to the same branch only; its months
        # are a table of this report now, counted by this report's rule.
        aliases=('retention_3_6_12', 'client_cohorts', 'month_return'),
    ),
    ReportDefinition(
        id='regular_clients_by_master',
        title='Постоянные клиенты по мастерам',
        description=(
            'Возвращаются ли постоянные клиенты после визита — в сеть и к тому же мастеру — и каков цикл стрижки: '
            'сколько дней обычно проходит между визитами, по мастерам и филиалам.'
        ),
        group='clients',
        themes=('клиенты', 'мастера'),
        roles=_MANAGER_ROLES,
        builder=reports_regular_clients.build_regular_clients_by_master,
        # Head counts, shares and days only; the payload carries no money.
        requires_financials=False,
    ),
    ReportDefinition(
        id='top_clients_pareto',
        title='Клиентская база: концентрация и частотность',
        description='Какую долю выручки дают лучшие клиенты (принцип Парето) и как часто клиенты возвращаются.',
        group='clients',
        themes=('клиенты', 'выручка'),
        roles=_FRONT_DESK_ROLES,
        builder=reports_clients.build_top_clients_pareto,
        requires_financials=True,
        compare=True,
        aliases=('rfm_analysis', 'client_labels', 'client_journey'),
    ),
    ReportDefinition(
        id='revenue_at_risk',
        title='Отток клиентов',
        description=(
            'Клиенты, не вернувшиеся в течение 90 дней после последнего визита: их число и доля, '
            'выручка под риском и мастера, у которых они были в последний раз.'
        ),
        group='clients',
        themes=('клиенты', 'отток'),
        roles=_FRONT_DESK_ROLES,
        builder=reports_clients.build_revenue_at_risk,
        requires_financials=True,
        compare=True,
        aliases=('lost_clients_list', 'return_priorities', 'losses_by_staff', 'churn_dynamics'),
    ),
    ReportDefinition(
        id='client_calls',
        title='Звонки клиентам',
        description=(
            'Сколько клиентов обзвонили по спискам раздела «Клиенты», до скольких дозвонились и сколько из них '
            f'пришли за {reports_client_calls.CAME_WITHIN_DAYS} дней — рядом с такими же клиентами, которых '
            'оставили без звонка.'
        ),
        group='clients',
        themes=('клиенты', 'звонки'),
        roles=_OWNER_ROLES,
        builder=reports_client_calls.build_client_calls,
        # Counts and shares only: calls, people, visits.
        requires_financials=False,
        # Who called is an account of the portal, not a row of the staff filter.
        staff_filter=False,
    ),
    ReportDefinition(
        id='goods_dynamics',
        title='Товары',
        description=(
            'Продажи товаров: выручка, единицы и доля визитов с покупкой товара, '
            'в разрезе периодов, товаров и продавцов.'
        ),
        group='goods',
        themes=('товары', 'выручка'),
        roles=_OWNER_ROLES,
        builder=reports_goods.build_goods_dynamics,
        requires_financials=True,
        granularity=True,
        compare=True,
        aliases=('top_goods_revenue', 'goods_by_staff', 'goods_conversion'),
    ),
    ReportDefinition(
        id='nps_dashboard',
        title='Отзывы',
        description='Отзывы клиентов из YClients: количество, средняя оценка, распределение оценок и низкие оценки.',
        group='clients',
        themes=('клиенты', 'отзывы'),
        roles=_OWNER_ROLES,
        builder=reports_feedback.build_nps_dashboard,
        requires_financials=False,
        compare=True,
    ),
    ReportDefinition(
        id=REPORT_USAGE_ID,
        title='Использование отчётов',
        description=(
            'Какие отчёты открывают сотрудники выбранного аккаунта: дни-пользователи, вызовы, доля со сравнением, '
            'время ответа и отчёты, которые давно не открывали.'
        ),
        group='diagnostics',
        themes=('диагностика',),
        roles=_PLATFORM_ADMIN_ROLES,
        # Dispatched by the route with an explicit tenant (the registry builder refuses to run without one).
        builder=_refuse_report_usage,
        requires_financials=False,
        # Own gate: `can_view_report_usage`, not a money metric.
        staff_filter=False,
    ),
)


def _build_registry(definitions: tuple[ReportDefinition, ...]) -> dict[str, ReportDefinition]:
    """Validate the table and index it in catalog order; a malformed table is a startup error."""
    ids = [definition.id for definition in definitions]
    if len(set(ids)) != len(ids):
        raise RuntimeError('duplicate report id in REPORT_DEFINITIONS')
    claimed = set(ids)
    for definition in definitions:
        if definition.group not in REPORT_GROUP_ORDER:
            raise RuntimeError(f'report {definition.id}: unknown group {definition.group}')
        if not inspect.iscoroutinefunction(definition.builder):
            raise RuntimeError(f'report {definition.id}: builder must be an async function')
        for alias in definition.aliases:
            if alias in claimed:
                raise RuntimeError(f'report alias {alias} of {definition.id} is already taken')
            claimed.add(alias)
    ordered = sorted(definitions, key=lambda definition: REPORT_GROUP_ORDER.index(definition.group))
    return {definition.id: definition for definition in ordered}


REPORT_REGISTRY = _build_registry(REPORT_DEFINITIONS)
REPORT_ALIASES: dict[str, str] = {
    alias: definition.id for definition in REPORT_REGISTRY.values() for alias in definition.aliases
}


def resolve_report_id(raw: str | None) -> str | None:
    """Canonical id for a canonical id or a retired alias; None for anything unknown."""
    if raw in REPORT_REGISTRY:
        return raw
    return REPORT_ALIASES.get(raw) if raw else None


def report_requires_financials(report_id: str) -> bool:
    """Money gate of a report, read from the definition of the resolved id. Unknown ids fail closed."""
    definition = REPORT_REGISTRY.get(resolve_report_id(report_id) or '')
    return True if definition is None else definition.requires_financials


# The demo tenant is generated, not synced: it holds a rolling year and a half (`demo_activity`).
# year_over_year certifies whole years against sync coverage, so for demo it can only
# ever render every metric as unknown.
# client_calls counts call marks and the «каждый пятый без звонка» switch: the demo tenant is read-only and can have
# neither, so its report would be an empty page for good.
DEMO_UNAVAILABLE_REPORTS = frozenset({'year_over_year', 'yandex_pay_shifts', 'client_calls', REPORT_USAGE_ID})


# Reports that disclose branch-level payment totals; the caller's right to them is
# `can_view_branch_payments`, which is stricter than the revenue gate.
BRANCH_PAYMENT_REPORTS = frozenset({'payment_methods'})

# Reports gated by the `yandex_pay` money code (`can_view_yandex_pay`): the administrators' own figures, which
# the revenue gate neither grants (an administrator has no revenue) nor needs.
YANDEX_PAY_REPORTS = frozenset({'yandex_pay_shifts'})

# Reports that say how much each colleague called (`can_view_call_report`): branch-level roles only, on top of the
# capability of the report group, which the front desk and the chair may hold.
CALL_REPORTS = frozenset({'client_calls'})


_DEMO_REPORT_DETAIL = 'Report is not available in the demo tenant'
REPORT_GROUP_DENIED_DETAIL = 'Reports of this group are not allowed for this role'


def report_access_denied(ctx: AccessContext, canonical_id: str) -> tuple[int, str] | None:
    """Why the caller may not open a report: `(status, detail)` of the first gate that refuses, `None` if it is open.

    The one place that decides: the catalog lists exactly the reports this lets through, and the data
    route answers with this refusal. A new gate goes here and nowhere else. Takes the canonical id.
    """
    if ctx.is_demo and canonical_id in DEMO_UNAVAILABLE_REPORTS:
        return 404, _DEMO_REPORT_DETAIL
    definition = REPORT_REGISTRY.get(canonical_id)
    group_capability = report_capability(definition.group) if definition is not None else None
    if group_capability is not None and not has_capability(ctx, group_capability):
        return 403, REPORT_GROUP_DENIED_DETAIL
    if report_requires_financials(canonical_id) and not can_view_financials(ctx):
        return 403, FINANCIALS_DENIED_DETAIL
    if canonical_id in BRANCH_PAYMENT_REPORTS and not can_view_branch_payments(ctx):
        return 403, PAYMENT_TOTALS_DENIED_DETAIL
    if canonical_id in YANDEX_PAY_REPORTS and not can_view_yandex_pay(ctx):
        return 403, YANDEX_PAY_DENIED_DETAIL
    if canonical_id in CALL_REPORTS and not can_view_call_report(ctx):
        return 403, CALL_REPORT_DENIED_DETAIL
    if canonical_id == REPORT_USAGE_ID and not can_view_report_usage(ctx):
        return 403, REPORT_USAGE_DENIED_DETAIL
    return None


def fetch_report_registry(ctx: AccessContext) -> list[dict[str, Any]]:
    """Catalog of reports the caller can actually open.

    A card the role may not open is worse than no card: `/reports/data` answers 403 for it,
    so the only thing it can do is take the user to an error page.
    """
    return [
        definition.to_payload()
        for definition in REPORT_REGISTRY.values()
        if report_access_denied(ctx, definition.id) is None
    ]


async def fetch_report_data(
    db: AsyncSession,
    report_id: str,
    start: date,
    end: date,
    company_id: int | None = None,
    staff_id: StaffSelection | None = None,
    granularity: str = 'day',
    compare_start: date | None = None,
    compare_end: date | None = None,
    compare_staff_id: int | None = None,
    allowed_company_ids: list[int] | None = None,
    period_preset: str | None = None,
    compare_previous: bool = False,
    staff_position_ids: frozenset[int] | None = None,
) -> dict[str, Any]:
    """Report payload for a canonical id or a retired alias.

    The payload always carries the canonical `report_id`; `requested_report_id` appears only when
    the caller asked by an alias. `compare_previous` measures the period against the Overview's
    baseline (`DateRange.previous_period`); an explicit compare window wins over it.
    """
    canonical_id = resolve_report_id(report_id)
    if canonical_id is None:
        raise ReportInputError(f'unknown report_id: {report_id}')
    if granularity not in REPORT_GRANULARITIES:
        raise ReportInputError('granularity must be one of day, week, month')
    if start > end:
        raise ReportInputError('start_date must be <= end_date')
    if compare_start and compare_end and compare_start > compare_end:
        raise ReportInputError('compare_start_date must be <= compare_end_date')

    factual_at = _report_now()
    # An explicit comparison governs the whole page. Letting the preset drive the deltas
    # inside the tables while the comparison block measures against the window the user
    # ticked would put two different percentages for one metric on one screen — the
    # segments table and the comparison panel of `new_vs_returning_cross` sit together.
    explicit_window = bool(compare_start and compare_end)
    compares = REPORT_REGISTRY[canonical_id].compare
    # The comparison window must come from the preset the page was opened with, before it is dropped below.
    # A report without comparison ignores the request, so it must not fail on a window it will never use.
    cmp_start, cmp_end = (
        (compare_start, compare_end)
        if explicit_window
        else _previous_window(start, end, period_preset)
        if compare_previous and compares
        else (start, end)
    )
    if explicit_window:
        period_preset = None
    data = await _fetch_report_payload(
        db,
        canonical_id,
        start,
        end,
        company_id,
        staff_id,
        granularity,
        allowed_company_ids,
        factual_at,
        period_preset,
        staff_position_ids=staff_position_ids,
    )
    if canonical_id != report_id:
        data['requested_report_id'] = report_id
    if compares and (explicit_window or compare_previous or compare_staff_id is not None):
        cmp_staff_id = compare_staff_id if compare_staff_id is not None else staff_id
        compare_data = await _fetch_report_payload(
            db,
            canonical_id,
            cmp_start,
            cmp_end,
            company_id,
            cmp_staff_id,
            granularity,
            allowed_company_ids,
            factual_at,
            # The preset names the primary window; the compare window is its own range.
            None,
            for_comparison=True,
            staff_position_ids=staff_position_ids,
        )
        data['comparison'] = _comparison_payload(data, compare_data)
        uneven = await _branches_uneven_between_windows(
            db, company_id, staff_id, allowed_company_ids, (start, end), (cmp_start, cmp_end)
        )
        if uneven:
            data['comparison']['uneven_branches'] = uneven
    return data


async def _branches_uneven_between_windows(
    db: AsyncSession,
    company_id: int | None,
    staff_id: StaffSelection | None,
    allowed_company_ids: list[int] | None,
    window: tuple[date, date],
    compare_window: tuple[date, date],
) -> list[dict[str, Any]]:
    """Branches whose facts do not span both windows: opened after the earlier one began or left before the later ended.

    The reporting window empties such a branch's part of a window without a word, and a network total then reads the
    opening or the leaving as growth or decline. A branch with facts in neither window distorts nothing and is left
    out; so is the comparison of two people over one window.
    """
    if window == compare_window:
        return []
    # The same scope the builders resolve for themselves in `_fetch_report_payload`.
    company_ids = await appointment_company_ids(db, company_id, staff_id, allowed_company_ids)
    if not company_ids:
        return []
    earliest_start = min(window[0], compare_window[0])
    latest_end = max(window[1], compare_window[1])
    # One index probe per branch (`ix_appointments_company_date`); a grouped scan reads every visit of the scope.
    # The first fact is the first counted visit inside the reporting window: test records left before it are not one.
    first_visit = (
        select(Appointment.date)
        .where(
            Appointment.company_id == Company.id,
            Appointment.attendance == COMPLETED_ATTENDANCE,
            business_appointment_condition(),
            or_(Company.reporting_start_date.is_(None), Appointment.date >= Company.reporting_start_date),
        )
        .order_by(Appointment.date)
        .limit(1)
        .scalar_subquery()
    )
    rows = (
        await db.execute(
            select(Company.id, Company.title, Company.reporting_end_date, first_visit)
            .where(Company.id.in_(company_ids))
            .order_by(*branch_order_by())
        )
    ).all()
    uneven = []
    for branch_id, title, reporting_end, first_visit_day in rows:
        if first_visit_day is None:
            continue
        data_from = coerce_date(first_visit_day)
        data_to = coerce_date(reporting_end) if reporting_end else None
        if data_from > latest_end or (data_to is not None and (data_to < earliest_start or data_to < data_from)):
            continue
        opened_late = data_from > earliest_start
        left_early = data_to is not None and data_to < latest_end
        if opened_late or left_early:
            uneven.append({
                'company_id': int(branch_id),
                'title': title,
                'data_from': data_from.isoformat() if opened_late else None,
                'data_to': data_to.isoformat() if left_early else None,
            })
    return uneven


def _previous_window(start: date, end: date, period_preset: str | None) -> tuple[date, date]:
    try:
        previous = DateRange(start=start, end=end).previous_period(period_preset)
    except (OverflowError, ValueError) as exc:  # a period at the very start of the calendar has no baseline
        raise ReportInputError('the period has no previous period to compare with') from exc
    return previous.start, previous.end


def _comparison_payload(data: dict[str, Any], compare_data: dict[str, Any]) -> dict[str, Any]:
    """Comparison block: cards matched by label, charts and tables only for ids the current payload has.

    A table without a `row_key` cannot be paired row by row, so it is not carried at all (a list of events
    such as the negative reviews would only ship the previous window's rows for nothing).
    """
    current_charts = {item.get('id'): item for item in data.get('charts', [])}
    current_tables = {item.get('id'): item for item in data.get('tables', [])}
    return {
        'period': compare_data['period'],
        'source_status': compare_data['source_status'],
        'cards': compare_data.get('cards', []),
        'rows': _comparison_rows(data.get('cards', []), compare_data.get('cards', [])),
        'charts': [
            _comparison_chart(current_charts[item['id']], item)
            for item in compare_data.get('charts', [])
            if item.get('id') in current_charts
        ],
        'tables': [
            {'id': item['id'], 'rows': _comparison_table_rows(current_tables[item['id']], item)}
            for item in compare_data.get('tables', [])
            if item.get('id') in current_tables and item.get('row_key')
        ],
    }


def _comparison_chart(current: dict[str, Any], previous: dict[str, Any]) -> dict[str, Any]:
    """Labels and series of the comparison chart that the page can pair with a point of the current one.

    Category charts are paired by label, so the comparison run's extra entities (it carries every row, not the
    top few) are dropped, like the rows in `_comparison_table_rows`. Charts of consecutive periods are paired by
    position and go whole.
    """
    labels = previous.get('labels', [])
    datasets = previous.get('datasets', [])
    if previous.get('x_kind') != 'time':
        shown = {str(label) for label in current.get('labels', [])}
        kept = [index for index, label in enumerate(labels) if str(label) in shown]
        labels = [labels[index] for index in kept]
        datasets = [_keep_points(dataset, kept) for dataset in datasets]
    return {'id': previous['id'], 'labels': labels, 'datasets': datasets}


def _keep_points(dataset: dict[str, Any], kept: list[int]) -> dict[str, Any]:
    data = dataset.get('data') or []
    return {**dataset, 'data': [data[index] if index < len(data) else None for index in kept]}


def _comparison_table_rows(current: dict[str, Any], previous: dict[str, Any]) -> list[dict[str, Any]]:
    """Rows of the comparison table that the page can pair with a row of the current one.

    The comparison run of a long-tailed table (`service_combos` returns every pair) carries rows the current window
    does not show; the page looks the current rows up by key and never reads the rest. Tables of consecutive periods
    are paired by position, so they go whole.
    """
    rows = previous.get('rows', [])
    if previous.get('x_kind') == 'time':
        return rows
    row_key = previous['row_key']
    shown = {str(row.get(row_key)) for row in current.get('rows', [])}
    return [row for row in rows if str(row.get(row_key)) in shown]


async def _fetch_report_payload(
    db: AsyncSession,
    report_id: str,
    start: date,
    end: date,
    company_id: int | None,
    staff_id: StaffSelection | None,
    granularity: str,
    allowed_company_ids: list[int] | None,
    factual_at: datetime,
    period_preset: str | None = None,
    for_comparison: bool = False,
    staff_position_ids: frozenset[int] | None = None,
) -> dict[str, Any]:
    definition = REPORT_REGISTRY[report_id]
    base = {
        'report_id': definition.id,
        'title': definition.title,
        # `today` is the business day the facts were read on: the page marks the bucket that is still running.
        'period': {
            'start': start.isoformat(),
            'end': end.isoformat(),
            'granularity': granularity,
            'today': dashboard_filters.factual_branch_date(factual_at).isoformat(),
        },
        'source_status': 'ready',
        'missing_sources': [],
        'cards': [],
        'charts': [],
        'tables': [],
        'notes': [],
    }
    if not definition.staff_filter:
        # No employee filter, and the roles that may open such a report are not clamped to a
        # staff row, so a stray staff_id must not narrow the branch totals.
        staff_id = None
    # The selected person wins over a level, and a report without levels has nothing to narrow.
    if not definition.staff_level or staff_id is not None:
        staff_position_ids = None
    allowed_company_ids = await appointment_company_ids(
        db, company_id, staff_id, allowed_company_ids
    )
    # The page words a note only for one person's own numbers; the ratings read as Plan/fact. The comparison run's
    # base is thrown away, so it is not worth a query.
    if not for_comparison and isinstance(staff_id, int) and report_id != 'staff_leaderboard':
        base['calculation_scope'] = await _personal_calculation_scope(db, staff_id)
    request = ReportRequest(
        db=db,
        base=base,
        start=start,
        end=end,
        company_id=company_id,
        staff_id=staff_id,
        granularity=granularity,
        allowed_company_ids=allowed_company_ids,
        factual_at=factual_at,
        period_preset=period_preset,
        for_comparison=for_comparison,
        staff_position_ids=staff_position_ids,
    )
    payload = await definition.builder(request)
    await mark_dismissed_staff(db, payload)
    return payload


async def _personal_calculation_scope(db: AsyncSession, staff_id: int) -> dict[str, Any]:
    staff = (
        await db.execute(
            select(Staff.name, Company.title.label('company_title'))
            .join(Company, Company.id == Staff.company_id)
            .where(Staff.id == staff_id)
        )
    ).one_or_none()
    return {
        'kind': 'staff',
        'mode': 'personal',
        'staff_name': staff.name if staff is not None else None,
        'company_title': staff.company_title if staff is not None else None,
    }


def _comparison_rows(current_cards: list[dict[str, Any]], compare_cards: list[dict[str, Any]]) -> list[dict[str, Any]]:
    compare_by_label = {card.get('label'): card for card in compare_cards}
    rows = []
    for card in current_cards:
        label = card.get('label')
        compare_card = compare_by_label.get(label)
        current_value = card.get('value')
        compare_value = compare_card.get('value') if compare_card else None
        delta = None
        delta_pct = None
        if isinstance(current_value, (int, float)) and isinstance(compare_value, (int, float)):
            delta = current_value - compare_value
            # A zero base has no percentage change; the page prints a dash instead of a made-up +100%.
            # Four decimals, not two: the page rounds once to one decimal, and a value already rounded to
            # -0.55 would land on -0.6 while the table cells of the same metric (exact values) say -0.5.
            delta_pct = round(100.0 * delta / compare_value, 4) if compare_value else None
        row = {
            'label': label,
            'format': card.get('format') or (compare_card.get('format') if compare_card else None),
            'current': current_value,
            'compare': compare_value,
            'delta': delta,
            'delta_pct': delta_pct,
        }
        if card.get('lower_is_better'):
            row['lower_is_better'] = True
        rows.append(row)
    return rows


