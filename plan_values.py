"""The plan's own rules, with no database: what a typed number may be and which metrics a plan row implies.

A lower layer of the dashboard: it reads `models`, `plan_config`, `plan_fact_payload` and `dashboard_filters` and
nothing from `dashboard_service`, which imports it, as do the plan-settings editor and the manual-fact editor above it.
`MAX_INPUT_VALUE` caps every number a person types (plan settings and manual facts alike).
"""

from __future__ import annotations

import math
from datetime import date
from typing import Any

from dashboard_filters import plan_month_range
from models import PlanBranchSetting
from plan_config import REVIEWS_QTY_CODE, STAFF_CATEGORIES, MetricCatalog, normalize_staff_category
from plan_fact_payload import derive_metric_values, round_half_up_int, round_metric_value, round_optional


# Same ceiling as the Yandex Pay amount (`payment_methods.MAX_AMOUNT`): an unbounded typed value overflows to inf
# downstream (OPZ percent, plan revenue) and inf cannot be serialized.
MAX_INPUT_VALUE = 1e9


BRANCH_SETTING_FIELDS = (
    'cosmo_pct',
    'opz_pct',
    'cosmo_price',
)


PERCENT_SETTING_FIELDS = (
    'cosmo_pct',
    'opz_pct',
)


STAFF_INPUT_FIELDS = (
    'clients',
    'avg_check_total',
    'reviews_qty',
    'cosmo_qty',
    'extra_services_qty',
    'extra_services_pct',
)


def parse_setting_number(value: Any, field: str, *, percent: bool = False) -> float | None:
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
        except OverflowError:  # an integer too large for a float
            raise ValueError(f'{field} must be a finite number') from None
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


def plan_staff_category(position: Any, fallback: Any = None) -> str:
    category = normalize_staff_category(fallback) or normalize_staff_category(position)
    return category if category == 'administrator' else 'barber'


def setting_has_values(values: dict[str, float | None], fields: tuple[str, ...]) -> bool:
    return any(values.get(field) is not None for field in fields)


def setting_display_value(setting: PlanBranchSetting | None, field: str) -> float | None:
    """A stored branch setting as the editor shows it: percent fields as percents, not fractions."""
    if setting is None:
        return None
    value = getattr(setting, field, None)
    if field in PERCENT_SETTING_FIELDS and value is not None:
        value = float(value) * 100.0
    return round_optional(value)


def staff_metric_values_from_input(
    staff_input: dict[str, Any],
    branch_setting: dict[str, Any],
    catalog: MetricCatalog,
) -> dict[str, float]:
    """Plan values of one staff row; `branch_setting['group_pcts']` maps group code to the branch's fraction."""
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
            values['clients'] = round_half_up_int(clients)
        if reviews_qty > 0:
            values[REVIEWS_QTY_CODE] = round_half_up_int(reviews_qty)
        if cosmo_qty_input > 0:
            rounded_cosmo = round_half_up_int(cosmo_qty_input)
            values['cosmo_qty'] = rounded_cosmo
            values['cosmo_sum'] = rounded_cosmo * cosmo_price
        if clients > 0 and branch_setting.get('opz_pct') is not None:
            values['opz_qty'] = round_half_up_int(clients * float(branch_setting['opz_pct']))
        if extra_services_qty is not None:
            values['extra_services_qty'] = round_half_up_int(float(extra_services_qty))
        if extra_services_pct is not None:
            values['extra_services_pct'] = float(extra_services_pct)
        return values

    if clients <= 0 or avg_check <= 0:
        return {}

    # No percent, no plan: a group the branch has not planned is "—", not a plan of zero.
    group_pcts = branch_setting.get('group_pcts') or {}
    group_qty = {
        code: round_half_up_int(clients * float(group_pcts[code]))
        for code in catalog.group_codes
        if group_pcts.get(code) is not None
    }
    cosmo_qty = round_half_up_int(clients * float(branch_setting.get('cosmo_pct') or 0.0))
    opz_qty = round_half_up_int(clients * float(branch_setting.get('opz_pct') or 0.0))
    return {
        'revenue': clients * avg_check,
        'avg_check_total': avg_check,
        'clients': round_half_up_int(clients),
        **group_qty,
        'cosmo_qty': cosmo_qty,
        'cosmo_sum': cosmo_qty * cosmo_price,
        'opz_qty': opz_qty,
        **(
            {'extra_services_qty': sum(group_qty[code] for code in catalog.extra_codes if code in group_qty)}
            if any(code in group_qty for code in catalog.extra_codes)
            else {}
        ),
    }


def _branch_metric_values_from_staff(
    staff_metric_rows: list[tuple[str, dict[str, float]]],
    catalog: MetricCatalog,
) -> dict[str, float]:
    values: dict[str, float] = {}
    for category, metrics in staff_metric_rows:
        if category == 'barber':
            for code in (
                'revenue',
                'clients',
                *catalog.group_codes,
                'cosmo_qty',
                'cosmo_sum',
                'opz_qty',
                'extra_services_qty',
            ):
                if code in metrics:
                    values[code] = values.get(code, 0.0) + float(metrics[code] or 0.0)
        elif category == 'administrator' and REVIEWS_QTY_CODE in metrics:
            values[REVIEWS_QTY_CODE] = values.get(REVIEWS_QTY_CODE, 0.0) + float(metrics[REVIEWS_QTY_CODE] or 0.0)
    return derive_metric_values(values, include_zero_derived=False, prefer_explicit=False)


def metric_preview(metrics: dict[str, float], catalog: MetricCatalog) -> list[dict[str, Any]]:
    cells = []
    for metric in catalog.metrics:
        value = metrics.get(metric['code'])
        if value is None:
            continue
        cells.append({
            'code': metric['code'],
            'label': metric['label'],
            'format': metric['format'],
            **({'kpi_group': True} if metric.get('kpi_group') else {}),
            'value': round_metric_value(value, metric['format']),
        })
    return cells


def calculate_plan_settings_metrics(
    branches: list[dict[str, Any]],
    staff_inputs: list[dict[str, Any]],
    catalog: MetricCatalog,
) -> tuple[dict[int, dict[str, float]], dict[int, dict[str, float]]]:
    branch_settings = {int(branch['company_id']): branch for branch in branches}
    staff_metrics: dict[int, dict[str, float]] = {}
    staff_rows_by_company: dict[int, list[tuple[str, dict[str, float]]]] = {}
    for item in staff_inputs:
        company_id = int(item['company_id'])
        staff_id = int(item['staff_id'])
        values = staff_metric_values_from_input(item, branch_settings.get(company_id, {}), catalog)
        if not values:
            continue
        category = item.get('staff_category') if item.get('staff_category') in STAFF_CATEGORIES else 'barber'
        staff_metrics[staff_id] = derive_metric_values(values, include_zero_derived=False)
        staff_rows_by_company.setdefault(company_id, []).append((category, values))

    branch_metrics = {
        int(branch['company_id']): _branch_metric_values_from_staff(
            staff_rows_by_company.get(int(branch['company_id']), []),
            catalog,
        )
        for branch in branches
    }
    return branch_metrics, staff_metrics


def normalize_plan_settings_payload(
    month: str,
    branches: list[dict[str, Any]],
    staff: list[dict[str, Any]],
) -> tuple[date, date, list[dict[str, Any]], list[dict[str, Any]]]:
    period_start, period_end = plan_month_range(month)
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
            field: parse_setting_number(row.get(field), field, percent=field in PERCENT_SETTING_FIELDS)
            for field in BRANCH_SETTING_FIELDS
        }
        raw_group_pcts = row.get('group_pcts') or {}
        group_pcts: dict[int, float | None] = {}
        for raw_id, raw_value in raw_group_pcts.items():
            try:
                group_id = int(raw_id)
            except (TypeError, ValueError):
                raise ValueError(f'group_pcts key must be a group id: {raw_id}') from None
            if isinstance(raw_value, bool):
                raise ValueError(f'group_pcts[{group_id}] must be a number')
            group_pcts[group_id] = parse_setting_number(raw_value, f'group_pcts[{group_id}]', percent=True)
        normalized_branches.append({'company_id': company_id, 'group_pcts': group_pcts, **values})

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
        if category not in STAFF_CATEGORIES:
            raise ValueError(f'invalid staff category for staff {staff_id}')
        values = {
            field: parse_setting_number(row.get(field), field)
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
