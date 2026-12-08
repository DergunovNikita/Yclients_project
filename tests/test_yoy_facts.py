"""The year-over-year facts a branch reports per year and per month: visits, clients, extras, first visits, revenue.

`fetch_year_over_year_facts` assembles three independent reads (visits, revenue, dependencies); the totals below are
known from the seed, not recomputed from the reads under test.
"""

from datetime import date, datetime

import pytest
import pytest_asyncio

import reports_year_over_year
from kpi_helpers import group_member, kpi_group
from models import (
    AccountCatalog,
    Appointment,
    Company,
    FinancialTransaction,
    Group,
    Staff,
    Transaction,
)

WINDOW = (date(2025, 1, 1), date(2025, 12, 31))
NOW = datetime(2026, 1, 15, 12)
WAX_SERVICE, CAMOUFLAGE_SERVICE = 101, 102
FEBRUARY, MARCH = 2, 3


def _visit(visit_id, client_id, staff_id, month, day, services):
    """A completed visit and its service lines: `services` is `[(service_id, units)]`."""
    return [
        Appointment(
            id=visit_id, company_id=1, staff_id=staff_id, client_id=client_id, date=date(2025, month, day),
            datetime=datetime(2025, month, day, 12), attendance=1,
        ),
        *[
            Transaction(
                id=visit_id * 10 + index, appointment_id=visit_id, service_id=service_id, service_title='service',
                amount=units, company_id=1,
            )
            for index, (service_id, units) in enumerate(services)
        ],
    ]


def _payment(payment_id, month, day, amount, *, item_type='service', visit_id=None, master_id=1, account_id=1):
    return FinancialTransaction(
        id=payment_id, company_id=1, record_id=visit_id, date=datetime(2025, month, day, 15), amount=amount,
        sold_item_type=item_type, sold_item_id=WAX_SERVICE if item_type == 'service' else None, master_id=master_id,
        account_id=account_id,
    )


@pytest_asyncio.fixture
async def branch(async_session):
    """Client 1 comes in February (wax 2, camouflage 1) and March (wax 1); client 2 in March (wax 3)."""
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Salon', group_id=1),
        Staff(id=1, name='First', position='Барбер', company_id=1),
        Staff(id=2, name='Second', position='Барбер', company_id=1),
        kpi_group(1, 'wax_qty', counts_as_extra=True),
        kpi_group(2, 'camouflage_qty', counts_as_extra=False),
        group_member(1, WAX_SERVICE, 1),
        group_member(1, CAMOUFLAGE_SERVICE, 2),
        AccountCatalog(company_id=1, account_id=1, title='Наличные', updated_at=datetime(2025, 1, 1)),
        AccountCatalog(company_id=1, account_id=5, title='Бонусный счёт', updated_at=datetime(2025, 1, 1)),
    ])
    await async_session.flush()
    async_session.add_all([
        *_visit(1, 1, 1, 2, 10, [(WAX_SERVICE, 2), (CAMOUFLAGE_SERVICE, 1)]),
        *_visit(2, 1, 1, 3, 12, [(WAX_SERVICE, 1)]),
        *_visit(3, 2, 2, 3, 5, [(WAX_SERVICE, 3)]),
        _payment(1, 2, 10, 300.0, visit_id=1),
        _payment(2, 3, 12, 200.0, visit_id=2),
        # Not revenue: a bonus account pays for a visit.
        _payment(3, 3, 13, 999.0, visit_id=2, account_id=5),
        _payment(4, 2, 20, 50.0, item_type='goods_transaction'),
        _payment(5, 3, 20, 70.0, item_type='account_replenishment', master_id=2),
    ])
    await async_session.commit()


async def _facts(async_session, staff_id=None):
    return await reports_year_over_year.fetch_year_over_year_facts(
        async_session, *WINDOW, 1, staff_id, [1], factual_at=NOW
    )


@pytest.mark.asyncio
async def test_the_year_counts_each_visit_once_whatever_its_lines_and_only_the_extra_units(async_session, branch):
    """A visit with two service lines is one visit; camouflage is not an extra service."""
    annual = (await _facts(async_session))['annual'][2025]

    assert annual['appointments'] == 3
    assert annual['unique_clients'] == 2
    assert annual['extra_service_count'] == 6.0


@pytest.mark.asyncio
async def test_first_visits_of_the_year_are_the_sum_of_its_months(async_session, branch):
    """Client 1's first visit is in February and client 2's in March; client 1's March visit is a repeat."""
    facts = await _facts(async_session)

    assert facts['annual'][2025]['first_visits'] == 2
    assert [facts['monthly'][2025][month]['first_visits'] for month in (FEBRUARY, MARCH)] == [1, 1]
    assert [facts['monthly'][2025][month]['appointments'] for month in (FEBRUARY, MARCH)] == [1, 2]


@pytest.mark.asyncio
async def test_revenue_is_service_goods_and_top_up_payments_on_cash_accounts_by_month_and_year(async_session, branch):
    facts = await _facts(async_session)

    february, march, annual = facts['monthly'][2025][FEBRUARY], facts['monthly'][2025][MARCH], facts['annual'][2025]
    assert (february['service_revenue'], february['goods_revenue'], february['topup_revenue']) == (300.0, 50.0, 0.0)
    assert (march['service_revenue'], march['goods_revenue'], march['topup_revenue']) == (200.0, 0.0, 70.0)
    assert (annual['service_revenue'], annual['goods_revenue'], annual['topup_revenue']) == (500.0, 50.0, 70.0)
    assert (february['revenue'], march['revenue'], annual['revenue']) == (350.0, 270.0, 620.0)


@pytest.mark.asyncio
async def test_a_staff_filter_narrows_services_and_goods_and_top_ups_to_that_person(async_session, branch):
    """Barber 1 sold the services and the goods; the top-up belongs to barber 2 and must not reach his figures."""
    annual = (await _facts(async_session, staff_id=1))['annual'][2025]

    assert (annual['service_revenue'], annual['goods_revenue'], annual['topup_revenue']) == (500.0, 50.0, 0.0)
    assert annual['appointments'] == 2


@pytest.mark.asyncio
async def test_a_month_and_a_year_with_payments_and_no_visits_still_report_their_revenue(async_session, branch):
    """July and December have goods payments and no visit at all: their revenue is real, their visits are zero."""
    async_session.add_all([
        _payment(10, 7, 3, 40.0, item_type='goods_transaction'),
        _payment(11, 12, 3, 60.0, item_type='goods_transaction'),
        FinancialTransaction(
            id=12, company_id=1, date=datetime(2024, 5, 3, 15), amount=25.0, sold_item_type='goods_transaction',
            master_id=1, account_id=1,
        ),
    ])
    await async_session.commit()

    facts = await reports_year_over_year.fetch_year_over_year_facts(
        async_session, date(2024, 1, 1), date(2025, 12, 31), 1, None, [1], factual_at=NOW
    )

    assert (facts['monthly'][2025][7]['goods_revenue'], facts['monthly'][2025][7]['appointments']) == (40.0, 0)
    assert facts['annual'][2025]['goods_revenue'] == 150.0
    assert (facts['annual'][2024]['goods_revenue'], facts['monthly'][2024][5]['goods_revenue']) == (25.0, 25.0)


@pytest.mark.asyncio
async def test_monthly_visits_count_only_completed_ones(async_session, branch):
    async_session.add(Appointment(
        id=50, company_id=1, staff_id=1, client_id=9, date=date(2025, 2, 11), datetime=datetime(2025, 2, 11, 12),
        attendance=0,
    ))
    await async_session.commit()

    facts = await _facts(async_session)

    assert facts['monthly'][2025][FEBRUARY]['appointments'] == 1


def test_the_year_revenue_is_added_left_to_right_like_the_overview_adds_it():
    """`sum()` of floats is compensated: 501 + 33.33 + 33.33 differs from it in the last bit, and so would a year."""
    total = reports_year_over_year._with_revenue_total(
        {'service_revenue': 501.0, 'goods_revenue': 33.33, 'topup_revenue': 33.33},
    )

    assert total['revenue'] == 501.0 + 33.33 + 33.33
