"""Pure assembly of the Plan/fact response: metric cells, ratings boards, the KPI tile and rounding.

Takes metric dictionaries that were already calculated and returns dictionaries: no database, no `async`, no import
of `dashboard_service`, which imports this module. The row keys and table ids of the ratings boards are a contract:
`reports_team` renders them and `dashboard_redaction.hide_staff_leaderboard_financials` strips money by those names.
"""

from __future__ import annotations

import math
from datetime import date
from typing import Any, Optional

from plan_config import (
    REVIEWS_QTY_CODE,
    MetricCatalog,
    is_visible_staff_plan,
    metric_scope_for_category,
)


def plan_fact_period_keys(start: date, end: date, plan_start: date, plan_end: date) -> dict[str, Any]:
    """The first two keys of every Plan/fact answer: the window asked about and the window the plan was read for."""
    return {
        'period': {'start': start.isoformat(), 'end': end.isoformat()},
        'plan_period': {'start': plan_start.isoformat(), 'end': plan_end.isoformat()},
    }


def plan_fact_metric_keys(catalog: MetricCatalog) -> dict[str, Any]:
    """The metric definitions of an answer. They are a separate half because they do not sit next to the period
    in any answer: the order of keys is part of the response, so each shape splices the halves where it always did."""
    return {'metrics': list(catalog.metrics), 'metric_sets': catalog.sets_payload()}


def derive_metric_values(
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


def sum_metric_components(component_rows: list[dict[str, float]], catalog: MetricCatalog) -> dict[str, float]:
    summed: dict[str, float] = {}
    for values in component_rows:
        for code in catalog.raw_codes:
            if code in values:
                summed[code] = summed.get(code, 0.0) + float(values[code] or 0.0)
    return derive_metric_values(summed, include_zero_derived=False, prefer_explicit=False)


def round_optional(value: Optional[float]) -> Optional[float]:
    if value is None:
        return None
    return round(float(value), 2)


def round_half_up_int(value: float) -> float:
    """School-style rounding: 16.5 → 17, unlike Python's banker's round()."""
    if value >= 0:
        return float(math.floor(value + 0.5))
    return float(-math.floor(-value + 0.5))


def round_metric_value(value: Optional[float], fmt: str) -> Optional[float]:
    """Round a plan/fact metric value to the precision its display format expects."""
    if value is None:
        return None
    v = float(value)
    if fmt == 'number':
        return round_half_up_int(v)
    return round(v, 2)


def completion_status(completion_pct: Optional[float]) -> str:
    if completion_pct is None:
        return 'no-plan'
    if completion_pct >= 100:
        return 'ok'
    if completion_pct >= 80:
        return 'warn'
    return 'bad'


def metric_cells(
    plan_values: dict[str, float],
    fact_values: dict[str, float],
    metrics: tuple[dict[str, Any], ...],
) -> list[dict[str, Any]]:
    cells = []
    for metric in metrics:
        code = metric['code']
        fmt = metric['format']
        plan = round_metric_value(plan_values.get(code), fmt)
        fact = round_metric_value(fact_values.get(code, 0.0), fmt)
        remaining = None if plan is None else round_metric_value(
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
            'completion_pct': round_metric_value(completion_pct, 'percent'),
            'status': completion_status(completion_pct),
        })
    return cells


def has_fact_values(fact_values: dict[str, float]) -> bool:
    return any(float(value or 0.0) != 0.0 for value in fact_values.values())


def is_visible_staff_row(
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
        or has_fact_values(fact_values)
        or category == 'administrator'
    )


def metric_fact_value(group: dict[str, Any], code: str) -> float:
    for cell in group.get('metrics') or []:
        if cell.get('code') == code:
            return float(cell.get('fact') or 0.0)
    return 0.0


def metric_fact_optional(group: dict[str, Any], code: str) -> float | None:
    for cell in group.get('metrics') or []:
        if cell.get('code') != code:
            continue
        value = cell.get('fact')
        return None if value is None else float(value or 0.0)
    return None


def metric_plan_value(group: dict[str, Any], code: str) -> float | None:
    for cell in group.get('metrics') or []:
        if cell.get('code') == code:
            value = cell.get('plan')
            return None if value is None else float(value or 0.0)
    return None


STAFF_LEADERBOARD_LIMIT = 5


def _share(value: float, total: float) -> Optional[float]:
    return round_metric_value(100.0 * value / total, 'percent') if total else None


def _average(total: Optional[float], qty: Optional[float]) -> Optional[float]:
    if total is None or qty is None or qty <= 0:
        return None
    return round_metric_value(total / qty, 'money')


def _identity(group: dict[str, Any]) -> dict[str, Any]:
    return {
        'staff': group.get('title'),
        'staff_id': group.get('staff_id'),
        'company_id': group.get('company_id'),
        'company_title': group.get('company_title'),
    }


def _top_rows(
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


def _extra_rows(
    source: list[dict[str, Any]],
    *,
    include_revenue: bool,
    extra_revenue_by_staff: dict[int, float],
    extra_revenue_available: bool,
) -> list[dict[str, Any]]:
    total = sum(metric_fact_value(group, 'extra_services_qty') for group in source)
    rows = []
    for group in source:
        qty = metric_fact_optional(group, 'extra_services_qty')
        row = _identity(group)
        row.update({
            'qty': round_metric_value(qty, 'number'),
            'pct': round_metric_value(
                metric_fact_optional(group, 'extra_services_pct'),
                'percent',
            ),
        })
        if include_revenue:
            amount = (
                round_metric_value(extra_revenue_by_staff.get(group.get('staff_id'), 0.0), 'money')
                if extra_revenue_available else None
            )
            row.update({
                'sum': amount,
                'avg': _average(amount, qty),
                'share_pct': _share(qty or 0.0, total),
            })
        rows.append(row)
    return rows


def _cosmo_rows(source: list[dict[str, Any]]) -> list[dict[str, Any]]:
    total = sum(metric_fact_value(group, 'cosmo_sum') for group in source)
    rows = []
    for group in source:
        amount = metric_fact_value(group, 'cosmo_sum')
        revenue = metric_fact_value(group, 'revenue')
        qty = metric_fact_value(group, 'cosmo_qty')
        row = _identity(group)
        row.update({
            'qty': round_metric_value(qty, 'number'),
            'sum': round_metric_value(amount, 'money'),
            'avg': _average(amount, qty),
            'pct': _share(amount, revenue),
            'share_pct': _share(amount, total),
        })
        rows.append(row)
    return rows


def _opz_rows(source: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows = []
    for group in source:
        row = _identity(group)
        row.update({
            'qty': round_metric_value(metric_fact_value(group, 'opz_qty'), 'number'),
            'pct': round_metric_value(metric_fact_value(group, 'opz_pct'), 'percent'),
        })
        rows.append(row)
    return rows


def _value_rows(source: list[dict[str, Any]], code: str, fmt: str) -> list[dict[str, Any]]:
    rows = []
    for group in source:
        row = _identity(group)
        row['value'] = round_metric_value(metric_fact_value(group, code), fmt)
        rows.append(row)
    return rows


def _avg_check_rows(source: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows = []
    for group in source:
        row = _identity(group)
        row.update({
            'value': metric_fact_optional(group, 'avg_check_total'),
            'visits': round_metric_value(metric_fact_value(group, 'clients'), 'number'),
        })
        rows.append(row)
    return _top_rows(
        rows,
        'value',
        eligibility=lambda row: float(row.get('visits') or 0.0) > 0 and row.get('value') is not None,
    )


def _avg_check_plan_rows(source: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows = []
    for group in source:
        plan = metric_plan_value(group, 'avg_check_total')
        if plan is None or plan <= 0:
            continue
        fact = metric_fact_value(group, 'avg_check_total')
        row = _identity(group)
        row.update({
            'plan': round_metric_value(plan, 'money'),
            'fact': round_metric_value(fact, 'money'),
            'pct': round_metric_value(100.0 * fact / plan, 'percent'),
        })
        rows.append(row)
    return _top_rows(rows, 'pct', eligibility=lambda row: float(row.get('plan') or 0.0) > 0)


def staff_leaderboards_payload(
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

    extra_barber_rows = _extra_rows(
        barbers,
        include_revenue=True,
        extra_revenue_by_staff=extra_revenue_by_staff,
        extra_revenue_available=extra_revenue_available,
    )
    extra_admin_rows = _extra_rows(
        admins,
        include_revenue=False,
        extra_revenue_by_staff=extra_revenue_by_staff,
        extra_revenue_available=extra_revenue_available,
    )
    extra_barber_rankings = {
        metric: _top_rows(extra_barber_rows, metric)
        for metric in ('qty', 'sum', 'pct', 'avg')
    }
    extra_admin_rankings = {
        metric: _top_rows(extra_admin_rows, metric)
        for metric in ('qty', 'pct')
    }
    cosmo_barber_rows = _cosmo_rows(barbers)
    cosmo_admin_rows = _cosmo_rows(admins)
    cosmo_barber_rankings = {
        metric: _top_rows(cosmo_barber_rows, metric) for metric in ('qty', 'sum', 'pct', 'avg')
    }
    # No 'pct' for administrators: it is a share of personal revenue, and they have no revenue metric.
    cosmo_admin_rankings = {
        metric: _top_rows(cosmo_admin_rows, metric) for metric in ('qty', 'sum', 'avg')
    }
    opz_barber_rows = _opz_rows(barbers)
    opz_admin_rows = _opz_rows(admins)
    opz_barber_rankings = {metric: _top_rows(opz_barber_rows, metric) for metric in ('qty', 'pct')}
    opz_admin_rankings = {metric: _top_rows(opz_admin_rows, metric) for metric in ('qty', 'pct')}
    revenue_barber = _top_rows(_value_rows(barbers, 'revenue', 'money'), 'value')
    reviews_admin = _top_rows(_value_rows(admins, REVIEWS_QTY_CODE, 'number'), 'value')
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
        'avg_check_barber': _avg_check_rows(barbers),
        'avg_check_plan_branch': _avg_check_plan_rows(branch_groups),
        'avg_check_plan_staff': _avg_check_plan_rows(barbers),
    }
    if not extra_revenue_available:
        payload['_partial_reasons'] = ['extra_service_revenue']
    return payload


def goods_kpi_execution_payload(groups: list[dict[str, Any]], catalog: MetricCatalog) -> list[dict[str, Any]]:
    metric_by_code = {metric['code']: metric for metric in catalog.metrics}
    out = []
    for code in catalog.group_codes:
        metric = metric_by_code[code]
        plan_values = [
            plan
            for plan in (metric_plan_value(group, code) for group in groups)
            if plan is not None
        ]
        plan_raw = sum(plan_values) if plan_values else None
        fact_raw = sum(metric_fact_value(group, code) for group in groups)
        cell = metric_cells({code: plan_raw}, {code: fact_raw}, (metric,))[0]
        out.append({
            'code': code,
            'label': metric['label'],
            'format': metric['format'],
            **{key: value for key, value in cell.items() if key != 'code'},
        })
    return out


def selected_staff_plan_payload(
    selected_staff: dict[str, Any] | None,
    groups: list[dict[str, Any]],
    catalog: MetricCatalog,
) -> dict[str, Any] | None:
    if not selected_staff:
        return None
    staff_id = int(selected_staff['id'])
    group = next((item for item in groups if item.get('staff_id') == staff_id), None)
    if group is None:
        return None
    cells_by_code = {cell['code']: cell for cell in group.get('metrics') or []}
    metrics = []
    for metric in catalog.for_category(group.get('category')):
        cell = cells_by_code.get(metric['code'], {})
        metrics.append({
            'code': metric['code'],
            'label': metric['label'],
            'format': metric['format'],
            **({'kpi_group': True} if metric.get('kpi_group') else {}),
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
        'fired': bool(group.get('fired')),
        'category': group.get('category'),
        'category_label': group.get('category_label'),
        'metrics': metrics,
    }


def client_fact_diagnostics(branch_id: int, groups: list[dict[str, Any]]) -> list[dict[str, Any]]:
    barber_groups = [group for group in groups if group.get('category') == 'barber']
    admin_groups = [group for group in groups if group.get('category') == 'administrator']
    if not barber_groups or not admin_groups:
        return []

    barber_clients = sum(metric_fact_value(group, 'clients') for group in barber_groups)
    admin_clients = sum(metric_fact_value(group, 'clients') for group in admin_groups)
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
        'barber_clients_fact': round_half_up_int(barber_clients or 0.0),
        'administrator_clients_fact': round_half_up_int(admin_clients or 0.0),
    }]
