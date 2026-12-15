"""`fetch_summary` keeps the keys of its answer, and their order, whatever way its code is organised.

The Overview reads the answer by key and money redaction removes keys by explicit lists, so a key that moved,
vanished or appeared (a money field, above all) is a behaviour change even when every number is right. The values
are pinned elsewhere (hundreds of direct calls); this pins the shape: the key tree of the answer, order included,
for the scopes the Overview asks about, over the world of `plan_fact_world`. The snapshots hold keys only, so the
`*_change_pct` values, which a key tree cannot tell apart, are pinned by a direct test of `_summary_payload` below.

Regenerate the files only for an intended change of the answer's shape:
`PLAN_FACT_SNAPSHOT_UPDATE=1 pytest tests/test_summary_characterization.py`.
"""
from datetime import date, datetime
from typing import Any

import pytest

from dashboard_filters import DateRange
from dashboard_service import AdministratorServiceScope, _summary_payload, fetch_summary
from kpi_helpers import extra_service
from models import Appointment, Company, FinancialTransaction, Group, Staff, Transaction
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


def _summary_inputs() -> dict[str, Any]:
    """The blocks `fetch_summary` hands to `_summary_payload`, with every quantity growing by its own percentage.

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

    return dict(
        start=date(2025, 4, 1), end=date(2025, 4, 30), prev_dr=DateRange(date(2025, 3, 1), date(2025, 3, 31)),
        current_service_scope=AdministratorServiceScope(is_administrator=False),
        cur=cur, prev=prev,
        cur_average_check=average_check(cur, 45, 1200.0 / 45), prev_average_check=average_check(prev, 40, 1000.0 / 40),
        cur_appointments=45.0, prev_appointments=40.0,
        cur_extra={
            'revenue': 90.0, 'count': 11.0, 'clients': 12.0, 'average': 58.0,
            'per_appointment_pct': 28.0, 'clients_pct': 40.0,
        },
        prev_extra={
            'revenue': 60.0, 'count': 8.0, 'clients': 10.0, 'average': 40.0,
            'per_appointment_pct': 16.0, 'clients_pct': 30.0,
        },
        cur_opz_qty=26.0, prev_opz_qty=20.0, cur_opz_visits=52.0, prev_opz_visits=50.0,
        opz_split={}, client_frequency={}, client_recency_metrics={}, administrator_personal=None,
        appointments_breakdown={},
    )


def _changes(summary: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        block: {key: value for key, value in summary[block].items() if key.endswith('change_pct')}
        for block in ('revenue', 'visit_metrics', 'average_check')
    }


def test_each_change_is_measured_on_its_own_quantity():
    """A `*_change_pct` taken from a neighbour (clients from services, goods from services) still has the right keys.

    Every pair has its own growth, so a percentage computed from another quantity shows as a wrong number.
    """
    assert _changes(_summary_payload(**_summary_inputs())) == {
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


def test_a_change_of_an_unavailable_extra_service_figure_is_empty_not_zero():
    """While the extra-service source is not ready its figures are `None`; their change stays empty, not 0 %."""
    inputs = _summary_inputs()
    inputs['cur_extra'] = {key: None for key in inputs['cur_extra']}

    changes = _changes(_summary_payload(**inputs))

    assert changes['revenue']['extra_service_revenue_change_pct'] is None
    assert changes['revenue']['extra_service_count_change_pct'] is None
    assert changes['visit_metrics']['extra_services_per_appointment_pct_change_pct'] is None
    assert changes['average_check']['extra_services_change_pct'] is None
    assert changes['revenue']['service_revenue_change_pct'] == -12.5  # the rest of the answer is unaffected


@pytest.mark.asyncio
async def test_changes_compare_the_period_with_the_one_before_it(async_session):
    """`fetch_summary` hands the previous period's figures to the payload, not the current ones twice.

    March has one extra-service sale in two visits, April three in three, so the four growths differ
    (revenue +350 %, count +200 %, per visit +100 %, average +50 %) and each lands in its own field.
    The clients of March are all new; of April's three, one is new and two came back.
    """
    async_session.add_all([Group(id=1, title='G'), Company(id=1, title='Salon', group_id=1)])
    await async_session.flush()
    async_session.add(Staff(id=1, name='Master', position='Барбер', company_id=1))
    # (visit, day, client, [(service, price), ...]); service 11 is the extra one.
    visits = [
        (1, date(2025, 3, 10), 1, [(10, 1000.0), (11, 400.0)]),
        (2, date(2025, 3, 11), 2, [(10, 1000.0)]),
        (3, date(2025, 4, 10), 1, [(10, 1000.0), (11, 600.0), (11, 300.0)]),
        (4, date(2025, 4, 11), 2, [(10, 1000.0), (11, 900.0)]),
        (5, date(2025, 4, 12), 3, [(10, 1000.0)]),
    ]
    for visit_id, day, client_id, _ in visits:
        async_session.add(Appointment(
            id=visit_id, company_id=1, staff_id=1, client_id=client_id, date=day,
            datetime=datetime.combine(day, datetime.min.time()).replace(hour=12), attendance=1,
        ))
    await async_session.flush()
    line_id = 0
    for visit_id, day, _, lines in visits:
        for service_id, price in lines:
            line_id += 1
            async_session.add(Transaction(
                id=line_id, appointment_id=visit_id, company_id=1, service_id=service_id,
                service_title=f'service {service_id}', cost=price, first_cost=price, amount=1,
            ))
            async_session.add(FinancialTransaction(
                id=line_id, date=datetime.combine(day, datetime.min.time()).replace(hour=12), amount=price,
                record_id=visit_id, visit_id=visit_id, sold_item_id=service_id, sold_item_type='service',
                master_id=1, company_id=1,
            ))
    async_session.add_all(extra_service(1, 11))
    await async_session.commit()

    summary = await fetch_summary(
        async_session, date(2025, 4, 1), date(2025, 4, 30), factual_at=datetime(2026, 1, 1, 12, 0),
    )

    assert (summary['revenue']['extra_service_revenue'], summary['revenue']['extra_service_count']) == (1800.0, 3.0)
    assert summary['revenue']['extra_service_revenue_change_pct'] == 350.0  # 1800 against March's 400
    assert summary['revenue']['extra_service_count_change_pct'] == 200.0  # 3 against 1
    assert summary['visit_metrics']['extra_services_per_appointment_pct_change_pct'] == 100.0  # 3 / 3 against 1 / 2
    assert summary['average_check']['extra_services_change_pct'] == 50.0  # 1800 / 3 against 400 / 1
    visit_metrics = summary['visit_metrics']
    assert visit_metrics['new_clients_change_pct'] == -50.0  # 1 new client against 2
    assert visit_metrics['new_clients_pct_change_pct'] == -66.67  # 1 of 3 against 2 of 2
    assert visit_metrics['repeat_clients_change_pct'] is None  # nobody came back in March: no base to compare with
