"""Shared plan/fact metric definitions and staff category helpers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from auth_hierarchy import PLATFORM_ADMIN_ROLE, TENANT_OWNER_ROLE


REVIEWS_QTY_CODE = 'reviews_qty'
OPZ_QTY_CODE = 'opz_qty'

# The KPI-group columns sit between `clients` and `cosmo_qty`; the owner defines them (see `MetricCatalog`).
METRICS_BEFORE_GROUPS: tuple[dict[str, str], ...] = (
    {'code': 'revenue', 'label': 'Выручка', 'format': 'money'},
    {'code': 'avg_check_total', 'label': 'СЧ общий', 'format': 'money'},
    {'code': 'clients', 'label': 'Завершённые визиты', 'format': 'number'},
)
METRICS_AFTER_GROUPS: tuple[dict[str, str], ...] = (
    {'code': 'cosmo_qty', 'label': 'Космо, шт', 'format': 'number'},
    {'code': 'cosmo_sum', 'label': 'Космо сумм.', 'format': 'money'},
    {'code': 'opz_qty', 'label': 'ОПЗ, шт', 'format': 'number'},
    {'code': 'opz_pct', 'label': 'ОПЗ,%', 'format': 'percent'},
    {'code': 'extra_services_qty', 'label': 'Доп. услуги, шт', 'format': 'number'},
    {'code': 'extra_services_pct', 'label': '% доп.услуг', 'format': 'percent'},
    {'code': REVIEWS_QTY_CODE, 'label': 'Отзывы', 'format': 'number'},
)

MONEY_METRICS: tuple[dict[str, Any], ...] = (
    {
        'code': 'revenue',
        'label': 'Выручка',
        'summary': ('revenue',),
        'plan': ('revenue',),
        'leaderboard': ('revenue_barber',),
    },
    {
        'code': 'avg_check',
        'label': 'Средний чек',
        'summary': ('average_check', 'average_check_source_status'),
        'plan': ('avg_check_total',),
        'leaderboard': ('avg_check_barber', 'avg_check_plan_branch', 'avg_check_plan_staff'),
    },
    {
        'code': 'cosmo_sum',
        'label': 'Космо, сумма',
        'summary': (),
        'plan': ('cosmo_sum', 'cosmo_price'),
        'leaderboard': ('cosmo_barber', 'cosmo_admin'),
    },
    # Gates the by-day Yandex Pay editor columns and the shift report; no summary/plan/ratings key carries it.
    {'code': 'yandex_pay', 'label': 'Яндекс Пэй', 'summary': (), 'plan': (), 'leaderboard': ()},
)

ALL_MONEY_CODES: frozenset[str] = frozenset(metric['code'] for metric in MONEY_METRICS)
# Codes that own keys of the Overview / Plan-fact / ratings payloads. Only these decide `financials_hidden` there:
# a code with no key in them (`yandex_pay`) missing from a role's list would otherwise hide revenue it never governed.
PAYLOAD_MONEY_CODES: frozenset[str] = frozenset(
    metric['code'] for metric in MONEY_METRICS if metric['summary'] or metric['plan'] or metric['leaderboard']
)

# Absolute-currency fields living inside the `average_check` summary block. The block as a
# whole is governed by `avg_check`, but these four are the branch's income, so they follow
# `revenue` instead: without them a role holding `avg_check` and not `revenue` — the manager
# default — is handed `numerator`, the period's income, in a payload marked financials_hidden.
# This removes the sum as a ready number, not the arithmetic: an average check times the visit
# count the role legitimately sees is still the income. See docs/roles-and-access.md on that trade.
AVERAGE_CHECK_REVENUE_FIELDS: frozenset[str] = frozenset({
    'service_revenue',
    'goods_revenue',
    'topup_revenue',
    'numerator',
})

# Roles allowed to configure subordinate visibility always see every money metric.
DEFAULT_ROLE_MONEY_CODES: dict[str, frozenset[str]] = {
    PLATFORM_ADMIN_ROLE: ALL_MONEY_CODES,
    TENANT_OWNER_ROLE: ALL_MONEY_CODES,
    'branch_admin': ALL_MONEY_CODES,
    # Средний чек менеджеру нужен для разговора со сменой, выручка филиала — нет.
    'manager': frozenset({'avg_check'}),
    # Космо-сумма у администратора — его личная метрика (продажи косметики); выручки и среднего чека у него нет.
    'admin': frozenset({'cosmo_sum'}),
    'barber': frozenset(),
}

# Roles whose money visibility is configurable per tenant (rest are fixed at ALL).
CONFIGURABLE_MONEY_ROLES: tuple[str, ...] = ('branch_admin', 'manager', 'admin', 'barber')


def default_money_codes_for_role(role: str | None) -> frozenset[str]:
    return DEFAULT_ROLE_MONEY_CODES.get(role or '', frozenset())


def money_payload_keys(hidden_codes: frozenset[str], group: str) -> set[str]:
    """Payload keys governed by the given hidden money codes.

    `summary` and `plan` name keys of the Overview and Plan/fact payloads; `leaderboard` names
    the tables of the ratings report.
    """
    keys: set[str] = set()
    for metric in MONEY_METRICS:
        if metric['code'] in hidden_codes:
            keys.update(metric.get(group, ()))
    return keys


STATIC_RAW_PLAN_FACT_CODES = frozenset({
    'revenue',
    'clients',
    'avg_check_denominator',
    'cosmo_qty',
    'cosmo_sum',
    'opz_qty',
    'extra_services_qty',
    'extra_services_denominator',
    REVIEWS_QTY_CODE,
})


class MetricCatalog:
    """The plan/fact metrics of one request: the static ones plus the owner's active KPI groups.

    `groups` are `(code, title, counts_as_extra)` in display order. Every place that needs the metric list
    reads this object, so a group the owner adds is a column, a plan and a total everywhere at once.
    """

    def __init__(self, groups: Sequence[tuple[str, str, bool]] = ()):
        self.groups = tuple((code, title, bool(counts_as_extra)) for code, title, counts_as_extra in groups)
        self.group_codes = tuple(code for code, _, _ in self.groups)
        self.extra_codes = tuple(code for code, _, counts_as_extra in self.groups if counts_as_extra)
        group_metrics = tuple(
            {'code': code, 'label': f'{title}, шт', 'format': 'number', 'kpi_group': True}
            for code, title, _ in self.groups
        )
        self.metrics: tuple[dict[str, Any], ...] = (*METRICS_BEFORE_GROUPS, *group_metrics, *METRICS_AFTER_GROUPS)
        self.raw_codes = STATIC_RAW_PLAN_FACT_CODES | frozenset(self.group_codes)
        self.barber_codes = tuple(metric['code'] for metric in self.metrics if metric['code'] != REVIEWS_QTY_CODE)

    def for_category(self, category: str | None) -> tuple[dict[str, Any], ...]:
        codes = set(ADMIN_METRIC_CODES if category == 'administrator' else self.barber_codes)
        return tuple(metric for metric in self.metrics if metric['code'] in codes)

    def sets_payload(self) -> dict[str, list[dict[str, Any]]]:
        return {
            'branch': list(self.metrics),
            **{category: list(self.for_category(category)) for category in STAFF_CATEGORIES},
        }


# No revenue / average check: an administrator's are mostly cosmetics over goods-sale "visits" (owner, 2026-10-16);
# their money plan and fact is cosmo_sum.
ADMIN_METRIC_CODES = (
    'clients',
    'cosmo_qty',
    'cosmo_sum',
    'opz_qty',
    'opz_pct',
    'extra_services_qty',
    'extra_services_pct',
    REVIEWS_QTY_CODE,
)

STAFF_CATEGORIES = ('barber', 'administrator')

STAFF_CATEGORY_LABELS = {
    'barber': 'Барберы',
    'administrator': 'Администраторы',
    'unknown': 'Без категории',
}

ADMIN_METRIC_SCOPE_BY_CODE = {
    'clients': 'administrator_records',
    'opz_qty': 'administrator_records',
    'opz_pct': 'administrator_records',
    'extra_services_qty': 'administrator_records',
    'extra_services_pct': 'administrator_records',
}

# Order is load-bearing: `normalize_staff_category()` returns the first alias found in the
# text, so a mixed title like «Барбер-администратор» resolves to `barber` because the barber
# aliases are listed first. Sorting this dict would silently reclassify such staff — and with
# them the portal role `role_for_staff()` hands out. Covered by tests/test_staff_roles.py.
STAFF_CATEGORY_ALIASES = {
    'barber': 'barber',
    'barbers': 'barber',
    'master': 'barber',
    'masters': 'barber',
    'барбер': 'barber',
    'барберы': 'barber',
    'мастер': 'barber',
    'мастера': 'barber',
    'administrator': 'administrator',
    'administrators': 'administrator',
    'admin': 'administrator',
    'admins': 'administrator',
    'администратор': 'administrator',
    'администраторы': 'administrator',
    'админ': 'administrator',
    'админы': 'administrator',
}


def normalize_plan_text(value: Any) -> str:
    return str(value or '').strip().lower().replace('ё', 'е')


def normalize_staff_category(value: Any) -> str | None:
    text = normalize_plan_text(value)
    if not text:
        return None
    for alias, category in STAFF_CATEGORY_ALIASES.items():
        if alias in text:
            return category
    return None


def metric_scope_for_category(category: str | None, code: str) -> str:
    if category != 'administrator':
        return 'personal'
    return ADMIN_METRIC_SCOPE_BY_CODE.get(code, 'personal')


def has_zero_clients_plan(plan_values: Mapping[str, Any]) -> bool:
    return (
        'clients' in plan_values
        and float(plan_values.get('clients') or 0.0) == 0.0
    )


def has_positive_plan_values(plan_values: Mapping[str, Any]) -> bool:
    return any(float(value or 0.0) > 0.0 for value in plan_values.values())


def is_visible_staff_plan(plan_values: Mapping[str, Any]) -> bool:
    return (
        not has_zero_clients_plan(plan_values)
        and (not plan_values or has_positive_plan_values(plan_values))
    )

