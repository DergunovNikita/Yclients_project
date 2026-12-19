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

from dashboard_service import fetch_summary
from kpi_helpers import extra_service
from models import Appointment, Company, FinancialTransaction, GoodTransaction, Group, Staff, Transaction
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


def _changes(summary: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        block: {key: value for key, value in summary[block].items() if key.endswith('change_pct')}
        for block in ('revenue', 'visit_metrics', 'average_check')
    }


GROWTH_NOW = datetime(2026, 1, 1, 12, 0)


async def _seed_two_months_with_their_own_growth(async_session, *, extra_service_group=True):
    """March against April 2025 for one branch; every quantity grows by a percentage of its own.

    March: 2 visits (clients 1, 2), 3 service lines, 2400 of services (400 of it extra), 3 goods units for 500,
    both visits rebooked. April: 4 visits (clients 1, 2, 3, 3), 7 service lines, 5000 of services (1000 of it extra
    in 3 lines), 4 goods units for 1200, three visits rebooked.
    """
    async_session.add_all([Group(id=1, title='G'), Company(id=1, title='Salon', group_id=1)])
    await async_session.flush()
    async_session.add(Staff(id=1, name='Master', position='Барбер', company_id=1))
    # (visit, day, client, [(service, price), ...]); service 11 is the extra one.
    visits = [
        (1, date(2025, 3, 10), 1, [(10, 1000.0), (11, 400.0)]),
        (2, date(2025, 3, 11), 2, [(10, 1000.0)]),
        (3, date(2025, 4, 10), 1, [(10, 1000.0), (11, 600.0)]),
        (4, date(2025, 4, 11), 2, [(10, 1000.0), (11, 300.0)]),
        (5, date(2025, 4, 12), 3, [(10, 1000.0)]),
        (6, date(2025, 4, 13), 3, [(10, 1000.0), (11, 100.0)]),
    ]
    rebooked = {1, 2, 3, 4, 5}
    for visit_id, day, client_id, _ in visits:
        visit_at = datetime.combine(day, datetime.min.time()).replace(hour=12)
        async_session.add(Appointment(
            id=visit_id, company_id=1, staff_id=1, client_id=client_id, date=day, datetime=visit_at, attendance=1,
        ))
        if visit_id in rebooked:
            async_session.add(Appointment(
                id=100 + visit_id, company_id=1, staff_id=1, client_id=client_id, date=date(2025, 6, visit_id),
                create_date=visit_at.replace(hour=14), attendance=0,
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
    # (day, units, price)
    for number, (day, units, price) in enumerate(
        [(date(2025, 3, 15), 3, 500.0), (date(2025, 4, 15), 4, 1200.0)], start=1,
    ):
        moment = datetime.combine(day, datetime.min.time()).replace(hour=12)
        async_session.add(GoodTransaction(
            id=number, document_id=number, type_id=1, amount=-float(units), cost=price, master_id=1, company_id=1,
            date=moment,
        ))
        async_session.add(FinancialTransaction(
            id=1000 + number, date=moment, amount=price, sold_item_id=number, sold_item_type='goods_transaction',
            master_id=1, company_id=1,
        ))
    if extra_service_group:
        async_session.add_all(extra_service(1, 11))
    await async_session.commit()
    return await fetch_summary(async_session, date(2025, 4, 1), date(2025, 4, 30), factual_at=GROWTH_NOW)


@pytest.mark.asyncio
async def test_each_change_is_measured_on_its_own_quantity(async_session):
    """A `*_change_pct` taken from a neighbour (clients from services, goods from services) still has the right keys.

    Every pair has its own growth, so a percentage computed from another quantity shows as a wrong number.
    """
    summary = await _seed_two_months_with_their_own_growth(async_session)

    assert _changes(summary) == {
        'revenue': {
            'change_pct': 113.79,  # 6200 against 2900
            'service_revenue_change_pct': 108.33,  # 5000 against 2400
            'goods_revenue_change_pct': 140.0,  # 1200 against 500
            'extra_service_revenue_change_pct': 150.0,  # 1000 against 400
            'service_count_change_pct': 133.33,  # 7 lines against 3
            'goods_count_change_pct': 33.33,  # 4 units against 3
            'extra_service_count_change_pct': 200.0,  # 3 lines against 1
            'appointments_change_pct': 100.0,  # 4 visits against 2
            'unique_clients_change_pct': 50.0,  # 3 clients against 2
        },
        'visit_metrics': {
            'opz_qty_change_pct': 50.0,  # 3 rebooked visits against 2
            'opz_pct_change_pct': -25.0,  # 3 of 4 visits (75 %) against 2 of 2 (100 %)
            'opz_first_visit_qty_change_pct': -50.0,  # 1 against 2
            'opz_first_visit_pct_change_pct': 0.0,  # 1 of 1 against 2 of 2
            'opz_repeat_visit_qty_change_pct': None,  # nobody was a repeat visit in March
            'opz_repeat_visit_pct_change_pct': None,
            'extra_services_per_appointment_pct_change_pct': 50.0,  # 3 / 4 against 1 / 2
            'unique_clients_change_pct': 50.0,
            'visits_per_client_change_pct': 33.33,  # 4 / 3 against 2 / 2
            'new_clients_change_pct': -50.0,  # 1 new client against 2
            'new_clients_pct_change_pct': -66.67,  # 1 of 3 against 2 of 2
            'repeat_clients_change_pct': None,
            'repeat_clients_pct_change_pct': None,
        },
        'average_check': {
            'total_change_pct': 6.9,  # 6200 / 4 against 2900 / 2
            'services_change_pct': 4.17,  # 5000 / 4 against 2400 / 2
            'goods_change_pct': 80.0,  # 1200 / 4 against 500 / 3
            'extra_services_change_pct': -16.67,  # 1000 / 3 against 400 / 1
        },
    }


@pytest.mark.asyncio
async def test_a_change_of_an_unavailable_extra_service_figure_is_empty_not_zero(async_session):
    """With no extra-service group its figures are `None`; their change stays empty, not 0 %."""
    summary = await _seed_two_months_with_their_own_growth(async_session, extra_service_group=False)

    changes = _changes(summary)

    assert changes['revenue']['extra_service_revenue_change_pct'] is None
    assert changes['revenue']['extra_service_count_change_pct'] is None
    assert changes['visit_metrics']['extra_services_per_appointment_pct_change_pct'] is None
    assert changes['average_check']['extra_services_change_pct'] is None
    assert changes['revenue']['service_revenue_change_pct'] == 108.33  # the rest of the answer is unaffected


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
