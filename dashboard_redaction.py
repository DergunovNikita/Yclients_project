"""Removal of money from dashboard payloads for roles that may not see it."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from plan_config import AVERAGE_CHECK_REVENUE_FIELDS, PAYLOAD_MONEY_CODES, money_payload_keys


# The `revenue` summary block is mostly money, but it also carries the visit and sale counts behind the
# Overview's count cards. With revenue hidden only these survive; a field not listed here is removed, so a
# new money field in the block is hidden by default.
REVENUE_BLOCK_COUNT_FIELDS: frozenset[str] = frozenset({
    'appointments',
    'appointments_change_pct',
    'unique_clients',
    'unique_clients_change_pct',
    'service_count',
    'service_count_change_pct',
    'goods_count',
    'goods_count_change_pct',
    'extra_service_count',
    'extra_service_count_change_pct',
})


def hide_summary_financials(summary: dict[str, Any], hidden_codes: frozenset[str]) -> dict[str, Any]:
    payload = deepcopy(summary)
    for key in money_payload_keys(hidden_codes, 'summary'):
        block = payload.get(key)
        if key == 'revenue' and isinstance(block, dict):
            payload[key] = {field: value for field, value in block.items() if field in REVENUE_BLOCK_COUNT_FIELDS}
        else:
            payload.pop(key, None)
    if 'revenue' in hidden_codes:
        # The whole `average_check` block survives on `avg_check`, but it carries the income it
        # was divided from. Hiding revenue at the top level and shipping it one key deeper is
        # not hiding it.
        average_check = payload.get('average_check')
        if isinstance(average_check, dict):
            for field in AVERAGE_CHECK_REVENUE_FIELDS:
                average_check.pop(field, None)
    personal = payload.get('administrator_personal')
    if isinstance(personal, dict):
        # An administrator's own Plan/fact facts carry the money metrics under their plan keys.
        for code in money_payload_keys(hidden_codes, 'plan'):
            personal['metrics'].pop(code, None)
    payload['financials_hidden'] = True
    return payload


def _strip_plan_fact_financials(value: Any, hidden_plan_codes: set[str], drop_all_money: bool) -> Any:
    if isinstance(value, list):
        items = []
        for item in value:
            stripped = _strip_plan_fact_financials(item, hidden_plan_codes, drop_all_money)
            if stripped is not None:
                items.append(stripped)
        return items
    if isinstance(value, dict):
        code = value.get('code')
        if code in hidden_plan_codes or (drop_all_money and value.get('format') == 'money'):
            return None
        result: dict[str, Any] = {}
        for key, item in value.items():
            stripped = _strip_plan_fact_financials(item, hidden_plan_codes, drop_all_money)
            if stripped is not None:
                result[key] = stripped
        return result
    return value


def hide_plan_fact_financials(plan_fact: dict[str, Any], hidden_codes: frozenset[str]) -> dict[str, Any]:
    # The widget never carries `staff_leaderboards` (only the ratings report asks `fetch_plan_fact` for them,
    # and `hide_staff_leaderboard_financials` covers that report), so only plan cells are money here.
    hidden_plan_codes = money_payload_keys(hidden_codes, 'plan')
    drop_all_money = PAYLOAD_MONEY_CODES <= hidden_codes
    payload = _strip_plan_fact_financials(plan_fact, hidden_plan_codes, drop_all_money) or {}
    payload['financials_hidden'] = True
    return payload


def _remove_table_field(table: dict[str, Any], field: str, metric: str | None = None) -> None:
    table['columns'] = [column for column in table.get('columns', []) if column.get('key') != field]
    for row in table.get('rows', []):
        row.pop(field, None)
    ranking = table.get('ranking')
    if not isinstance(ranking, dict):
        return
    if metric is not None:
        ranking['options'] = [option for option in ranking.get('options', []) if option.get('key') != metric]
        ranking.get('rows_by_metric', {}).pop(metric, None)
    for rows in ranking.get('rows_by_metric', {}).values():
        for row in rows:
            row.pop(field, None)


def hide_staff_leaderboard_financials(
    report: dict[str, Any],
    hidden_codes: frozenset[str],
) -> dict[str, Any]:
    """Apply per-metric visibility to the mixed ratings report without leaking raw values."""
    payload = deepcopy(report)
    tables = list(payload.get('tables') or [])

    hidden_table_ids = money_payload_keys(hidden_codes, 'leaderboard')
    if 'revenue' in hidden_codes:
        # The only card in this mixed report is the top barber revenue, derived
        # from the positive-revenue leaderboard; drop it with the revenue tables.
        payload['cards'] = []
        payload['charts'] = []
        extra_table = next((table for table in tables if table.get('id') == 'extra_services'), None)
        if extra_table is not None:
            _remove_table_field(extra_table, 'sum', metric='sum')
            _remove_table_field(extra_table, 'avg', metric='avg')
        cosmo_table = next((table for table in tables if table.get('id') == 'cosmo_barber'), None)
        if cosmo_table is not None:
            # The cosmetics share is cosmetics / personal revenue: with the share and the amount shown,
            # the revenue is one division away.
            _remove_table_field(cosmo_table, 'pct', metric='pct')

    payload['tables'] = [table for table in tables if table.get('id') not in hidden_table_ids]
    if hidden_codes:
        payload['financials_hidden'] = True
    return payload
