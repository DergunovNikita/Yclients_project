"""`fetch_summary` keeps the keys of its answer, and their order, whatever way its code is organised.

The Overview reads the answer by key and money redaction removes keys by explicit lists, so a key that moved,
vanished or appeared (a money field, above all) is a behaviour change even when every number is right. The values
are pinned elsewhere (hundreds of direct calls); this pins the shape: the key tree of the answer, order included,
for the scopes the Overview asks about, over the world of `plan_fact_world`. The snapshots hold keys only, so the
`*_change_pct` values, which a key tree cannot tell apart, are pinned by a direct test of `_summary_payload` below.

Regenerate the files only for an intended change of the answer's shape:
`PLAN_FACT_SNAPSHOT_UPDATE=1 pytest tests/test_summary_characterization.py`.
"""
from datetime import date
from typing import Any

import pytest

from dashboard_filters import DateRange
from dashboard_service import AdministratorServiceScope, _summary_payload
from plan_fact_world import SUMMARY_SCENARIOS, differences_from_snapshot, run_summary, seed_world


def key_tree(value: Any) -> Any:
    """The keys of every nested dictionary in order; lists are one entry per element, scalars are `None`."""
    if isinstance(value, dict):
        return {key: key_tree(item) for key, item in value.items()}
    if isinstance(value, list):
        return [key_tree(item) for item in value]
    return None


@pytest.mark.asyncio
@pytest.mark.parametrize('name', sorted(SUMMARY_SCENARIOS))
async def test_the_summary_keeps_its_keys_and_their_order(async_session, name):
    """Catches a summary key that was added, dropped or renamed, or a block whose keys changed order."""
    await seed_world(async_session)
    actual = key_tree(await run_summary(async_session, name))

    assert differences_from_snapshot(f'summary_keys_{name}.json', actual) == []


def test_each_change_is_measured_on_its_own_quantity():
    """A `*_change_pct` taken from a neighbour (clients from services, goods from services) still has the right keys.

    Every pair below has its own growth, so a percentage computed from another quantity shows as a wrong number.
    The blocks agree with each other the way `fetch_summary` makes them agree (one visit count, one client count).
    """
    cur = {
        'service_revenue': 700.0, 'goods_revenue': 300.0, 'topup_revenue': 200.0, 'revenue': 1200.0,
        'service_count': 14, 'goods_count': 6, 'unique_clients': 33,
    }
    prev = {
        'service_revenue': 800.0, 'goods_revenue': 150.0, 'topup_revenue': 50.0, 'revenue': 1000.0,
        'service_count': 10, 'goods_count': 8, 'unique_clients': 30,
    }

    def average_check(block, visits, total):
        return {
            'source_status': 'ready', 'missing_components': [], 'service_revenue': block['service_revenue'],
            'goods_revenue': block['goods_revenue'], 'topup_revenue': block['topup_revenue'],
            'completed_appointments': visits, 'unique_clients': block['unique_clients'],
            'numerator': block['revenue'], 'denominator': visits, 'total': total,
        }

    cur_extra = {
        'revenue': 90.0, 'count': 11.0, 'clients': 12.0, 'average': 58.0,
        'per_appointment_pct': 28.0, 'clients_pct': 40.0,
    }
    prev_extra = {
        'revenue': 60.0, 'count': 8.0, 'clients': 10.0, 'average': 40.0,
        'per_appointment_pct': 16.0, 'clients_pct': 30.0,
    }

    summary = _summary_payload(
        start=date(2025, 4, 1), end=date(2025, 4, 30), prev_dr=DateRange(date(2025, 3, 1), date(2025, 3, 31)),
        current_service_scope=AdministratorServiceScope(is_administrator=False),
        cur=cur, prev=prev,
        cur_average_check=average_check(cur, 45, 1200.0 / 45), prev_average_check=average_check(prev, 40, 1000.0 / 40),
        cur_appointments=45.0, prev_appointments=40.0, cur_extra=cur_extra, prev_extra=prev_extra,
        cur_opz_qty=26.0, prev_opz_qty=20.0, cur_opz_visits=52.0, prev_opz_visits=50.0,
        opz_split={}, client_frequency={}, client_recency_metrics={}, administrator_personal=None,
        appointments_breakdown={},
    )

    changes = {
        block: {key: value for key, value in summary[block].items() if key.endswith('change_pct')}
        for block in ('revenue', 'visit_metrics', 'average_check')
    }
    assert changes == {
        'revenue': {
            'change_pct': 20.0,
            'service_revenue_change_pct': -12.5,
            'goods_revenue_change_pct': 100.0,
            'extra_service_revenue_change_pct': 50.0,
            'service_count_change_pct': 40.0,
            'goods_count_change_pct': -25.0,
            'extra_service_count_change_pct': 37.5,
            'appointments_change_pct': 12.5,
            'unique_clients_change_pct': 10.0,
        },
        'visit_metrics': {
            'opz_qty_change_pct': 30.0,
            'opz_pct_change_pct': 25.0,  # 26 of 52 visits (50 %) against 20 of 50 (40 %)
            'extra_services_per_appointment_pct_change_pct': 75.0,
            'unique_clients_change_pct': 10.0,
            'visits_per_client_change_pct': 2.27,  # 45 / 33 visits per client against 40 / 30
        },
        'average_check': {
            'total_change_pct': 6.67,  # 1200 / 45 against 1000 / 40
            'services_change_pct': -22.22,  # 700 / 45 against 800 / 40
            'goods_change_pct': 166.67,  # 300 / 6 against 150 / 8
            'extra_services_change_pct': 45.0,
        },
    }
