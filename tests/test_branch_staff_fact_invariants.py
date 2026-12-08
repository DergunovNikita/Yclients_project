"""A branch's Plan/fact fact is its barbers' rows plus the sales nobody is credited with; the network is its branches.

The branch row and the staff rows are read by two separate queries (`_goods_sales_metrics` / `_service_group_counts`
against the grouped reads in `_staff_fact_components_by_branch`). Nothing but these checks stops a filter added to one
of them from leaving the Goods KPI tile out of step with the branch row.
"""

from datetime import date, datetime

import pytest
import pytest_asyncio

import dashboard_service
from kpi_helpers import group_member, kpi_group
from models import (
    Appointment,
    Company,
    GoodCatalog,
    GoodCategoryCatalog,
    GoodTransaction,
    Group,
    Staff,
    Transaction,
)

JANUARY = {'start_date': '2025-01-01', 'end_date': '2025-01-31'}
SEEDED_AT = datetime(2025, 1, 1)
WAX_SERVICE, CAMOUFLAGE_SERVICE = 101, 102
GOODS_SALE_TYPE_ID = 1

# Facts seeded on rows that no barber owns: a visit without a master and a stock movement without a master. The branch
# row counts them, a barber's row cannot.
MASTERLESS = {
    1: {'wax_qty': 4.0, 'camouflage_qty': 0.0, 'extra_services_qty': 4.0, 'cosmo_qty': 3.0, 'cosmo_sum': 450.0},
    2: {'wax_qty': 0.0, 'camouflage_qty': 7.0, 'extra_services_qty': 0.0, 'cosmo_qty': 2.0, 'cosmo_sum': 200.0},
}
CHECKED_CODES = ('wax_qty', 'camouflage_qty', 'extra_services_qty', 'cosmo_qty', 'cosmo_sum')


def _visit(visit_id, company_id, staff_id, day, services):
    """A completed visit and its service lines: `services` is `[(service_id, units)]`."""
    return [
        Appointment(
            id=visit_id, company_id=company_id, staff_id=staff_id, date=date(2025, 1, day),
            datetime=datetime(2025, 1, day, 12), attendance=1,
        ),
        *[
            Transaction(
                id=visit_id * 10 + index, appointment_id=visit_id, service_id=service_id, service_title='service',
                amount=units, cost=100.0, first_cost=100.0, company_id=company_id,
            )
            for index, (service_id, units) in enumerate(services)
        ],
    ]


def _sale(sale_id, company_id, master_id, units, cost, title='Шампунь', good_id=None, day=15):
    """A goods sale; YClients stores it as a negative stock movement."""
    return GoodTransaction(
        id=sale_id, company_id=company_id, type_id=GOODS_SALE_TYPE_ID, master_id=master_id, amount=-units, cost=cost,
        good_title=title, good_id=good_id, date=datetime(2025, 1, day, 12),
    )


@pytest_asyncio.fixture
async def two_branches(async_session):
    """Two branches of one tenant, two barbers each, two KPI groups (wax counts as extra, camouflage does not)."""
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='First', group_id=1, portal_account_id=1),
        Company(id=2, title='Second', group_id=1, portal_account_id=1),
        Staff(id=1, name='Alpha', position='Барбер', company_id=1),
        Staff(id=2, name='Beta', position='Барбер', company_id=1),
        Staff(id=3, name='Gamma', position='Барбер', company_id=2),
        Staff(id=4, name='Delta', position='Барбер', company_id=2),
        kpi_group(1, 'wax_qty', counts_as_extra=True),
        kpi_group(2, 'camouflage_qty', counts_as_extra=False),
        *[
            group_member(company_id, service_id, group_id)
            for company_id in (1, 2)
            for service_id, group_id in ((WAX_SERVICE, 1), (CAMOUFLAGE_SERVICE, 2))
        ],
        GoodCategoryCatalog(company_id=1, category_id=7, title='Абонементы', updated_at=SEEDED_AT),
        GoodCatalog(company_id=1, good_id=77, title='Gift pass', category_id=7, updated_at=SEEDED_AT),
    ])
    await async_session.flush()
    async_session.add_all([
        *_visit(1, 1, 1, 10, [(WAX_SERVICE, 2), (CAMOUFLAGE_SERVICE, 1)]),
        *_visit(2, 1, 2, 11, [(WAX_SERVICE, 3)]),
        *_visit(3, 1, None, 12, [(WAX_SERVICE, 4)]),
        *_visit(4, 2, 3, 10, [(WAX_SERVICE, 1), (CAMOUFLAGE_SERVICE, 2)]),
        *_visit(5, 2, 4, 11, [(CAMOUFLAGE_SERVICE, 5)]),
        *_visit(6, 2, None, 12, [(CAMOUFLAGE_SERVICE, 7)]),
    ])
    async_session.add_all([
        _sale(1, 1, 1, 2, 300.0),
        _sale(2, 1, 2, 1, 150.0),
        _sale(3, 1, None, 3, 450.0),
        # Not cosmetics: by the title marker and by the catalog category. No row may count them.
        _sale(4, 1, 1, 5, 9000.0, title='Сертификат 3000'),
        _sale(5, 1, 2, 4, 8000.0, title='Gift pass', good_id=77),
        _sale(6, 2, 3, 1, 100.0),
        _sale(7, 2, 4, 4, 400.0),
        _sale(8, 2, None, 2, 200.0),
        _sale(9, 2, 4, 1, 700.0, title='Абонемент на год'),
    ])
    await async_session.commit()


async def _plan_fact(client, **params):
    response = await client.get('/dashboard/widget/plan_fact', params={**JANUARY, **params})
    assert response.status_code == 200
    return response.json()['data']


def _facts(group):
    return {cell['code']: cell['fact'] for cell in group['metrics']}


def _barber_rows(data):
    return [group for group in data['groups'] if group.get('staff_id') is not None]


@pytest.mark.asyncio
@pytest.mark.parametrize('company_id', [1, 2])
async def test_a_branch_fact_is_its_barbers_rows_plus_what_nobody_is_credited_with(client, two_branches, company_id):
    """A filter added to the branch read only (or the staff read only) shifts the tile away from the branch row."""
    data = await _plan_fact(client, company_id=company_id)

    branch = _facts(data['parent_group'])
    rows = [_facts(group) for group in _barber_rows(data)]
    assert len(rows) == 2
    for code in CHECKED_CODES:
        assert branch[code] == sum(row[code] for row in rows) + MASTERLESS[company_id][code], code


@pytest.mark.asyncio
async def test_the_goods_kpi_tile_is_the_barbers_rows_and_leaves_the_masterless_sales_out(client, two_branches):
    data = await _plan_fact(client, company_id=1)

    tile = {row['code']: row['fact'] for row in data['goods_kpi_execution']}
    # The tile sums the barbers' rows, so it is the branch row without the masterless visit (wax 2 + 3 of Alpha, Beta).
    assert tile['wax_qty'] == 5.0
    assert tile['wax_qty'] == _facts(data['parent_group'])['wax_qty'] - MASTERLESS[1]['wax_qty']


@pytest.mark.asyncio
async def test_the_network_row_is_the_sum_of_its_branch_rows(client, two_branches):
    data = await _plan_fact(client)

    by_scope = {group['scope']: group for group in data['groups'] if group.get('scope')}
    branches = [group for group in data['groups'] if group.get('scope') == 'branch']
    assert len(branches) == 2
    assert by_scope['network']['metrics']
    network = _facts(by_scope['network'])
    for code in CHECKED_CODES:
        assert network[code] == sum(_facts(branch)[code] for branch in branches), code
    # Known from the seed, not from the rows under test: wax 2+3+4 (first) and 1 (second), camouflage 1 and 2+5+7.
    assert network['wax_qty'] == 10.0
    assert network['camouflage_qty'] == 15.0
    assert network['extra_services_qty'] == 10.0
    # Cosmetics: 2+1+3 and 1+4+2 units; the certificate, the gift pass and the annual pass are out.
    assert network['cosmo_qty'] == 13.0
    assert network['cosmo_sum'] == 1600.0


@pytest.mark.asyncio
async def test_nothing_after_the_data_was_current_is_counted_by_either_read(async_session, two_branches):
    """A read that drops `factual_at` would count a sale or a visit dated after it, in the branch row or a barber's."""
    async_session.add_all([
        *_visit(7, 1, 1, 20, [(WAX_SERVICE, 100)]),
        _sale(10, 1, 1, 50, 5000.0, day=20),
        _sale(11, 1, None, 40, 4000.0, day=20),
    ])
    await async_session.commit()

    data = await dashboard_service.fetch_plan_fact(
        async_session, date(2025, 1, 1), date(2025, 1, 31), company_id=1, factual_at=datetime(2025, 1, 16, 12),
    )

    branch = _facts(data['parent_group'])
    rows = [_facts(group) for group in _barber_rows(data)]
    # The seed of the first branch only: wax 2+3 (barbers) and 4 (nobody), cosmetics 2+1 units (barbers) and 3 (nobody).
    assert (branch['wax_qty'], branch['cosmo_qty'], branch['cosmo_sum']) == (9.0, 6.0, 900.0)
    assert (sum(row['wax_qty'] for row in rows), sum(row['cosmo_qty'] for row in rows)) == (5.0, 3.0)
