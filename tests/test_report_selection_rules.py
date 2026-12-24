"""Reports that sum service revenue or pick a client's visits must agree with the Overview on one world.

The rule "which visit and which payment count" lives in `dashboard_filters`; a report that rebuilds it by hand
drifts from the Overview the next time the rule changes. The world below holds every kind of row the rule turns
away, so a copy that loses one condition shows up as a different total.
"""

from datetime import date, datetime

import pytest
import pytest_asyncio

import dashboard_reports
import dashboard_service
from models import AccountCatalog, Appointment, Client, Company, FinancialTransaction, Group, Staff
from report_helpers import table_rows

NOW = datetime(2026, 4, 15, 12, 0)
START, END = date(2026, 2, 20), date(2026, 3, 31)
WINDOW_START = date(2026, 3, 1)
BRANCHES = [1, 2]


def _visit(visit_id, external_id, client_id, staff_id, day, *, company_id=1, attendance=1):
    return Appointment(
        id=visit_id, company_id=company_id, external_id=external_id, client_id=client_id, staff_id=staff_id,
        date=day, datetime=datetime(day.year, day.month, day.day, 10), attendance=attendance,
    )


def _payment(payment_id, record_id, amount, moment, *, company_id=1, account_id=None):
    return FinancialTransaction(
        id=payment_id, company_id=company_id, record_id=record_id, sold_item_id=10, sold_item_type='service',
        amount=amount, date=moment, account_id=account_id,
    )


@pytest_asyncio.fixture
async def world(async_session, freeze_now):
    """Five payments count (206 in all); every other one is turned away by a different condition of the rule."""
    freeze_now(NOW)
    async_session.add_all([
        Group(id=1, title='G'),
        Company(id=1, title='Windowed', group_id=1, reporting_start_date=WINDOW_START),
        Company(id=2, title='Second', group_id=1),
    ])
    await async_session.flush()
    async_session.add_all([
        Staff(id=1, name='Alpha', position='Барбер', company_id=1),
        Staff(id=2, name='Beta', position='Барбер', company_id=1),
        Staff(id=3, name='Gamma', position='Барбер', company_id=2),
        *[Client(id=client_id, name=f'Client {client_id}', company_id=1) for client_id in (1, 2, 3)],
        Client(id=4, name='Client 4', company_id=2),
        AccountCatalog(company_id=1, account_id=77, title='Бонусный счёт', type=1, updated_at=NOW),
        # Counted: matched by the visit's YClients id.
        _visit(500, 900, 1, 1, date(2026, 3, 10)),
        _payment(1, 900, 100.0, datetime(2026, 3, 10, 12)),
        # Counted: the visit has no YClients id, so the payment finds it by the internal one (the fallback branch).
        _visit(501, None, 2, 2, date(2026, 3, 11)),
        _payment(2, 501, 50.0, datetime(2026, 3, 11, 12)),
        # Counted: the last minute of the period's last day.
        _visit(504, 904, 2, 2, date(2026, 3, 31)),
        _payment(5, 904, 11.0, datetime(2026, 3, 31, 23, 59)),
        # Counted: a visit without a client card.
        _visit(506, 906, None, 1, date(2026, 3, 20)),
        _payment(7, 906, 5.0, datetime(2026, 3, 20, 12)),
        # Counted, and the only trace of this person in the period: the visit itself was before it.
        _visit(600, 960, 4, 3, date(2026, 2, 10), company_id=2),
        _payment(20, 960, 40.0, datetime(2026, 2, 22, 12), company_id=2),
        # Not counted: the visit did not take place.
        _visit(502, 902, 3, 1, date(2026, 3, 12), attendance=0),
        _payment(3, 902, 70.0, datetime(2026, 3, 12, 12)),
        # Not counted: the visit is before the branch's reporting window, the payment inside it.
        _visit(503, 903, 1, 1, date(2026, 2, 25)),
        _payment(4, 903, 30.0, datetime(2026, 3, 15, 12)),
        # Not counted: the payment is before the window, the visit inside it.
        _visit(505, 905, 1, 1, date(2026, 3, 2)),
        _payment(6, 905, 17.0, datetime(2026, 2, 27, 12)),
        # Not counted: the first minute after the period.
        _payment(8, 904, 13.0, datetime(2026, 4, 1, 0, 0)),
        # Not counted: paid from a bonus account.
        _payment(9, 900, 999.0, datetime(2026, 3, 10, 13), account_id=77),
    ])
    await async_session.commit()
    return async_session


async def _overview_service_revenue(session):
    summary = await dashboard_service.fetch_summary(session, START, END, allowed_company_ids=BRANCHES)
    return summary['revenue']['service_revenue']


async def _report(session, report_id):
    return await dashboard_reports.fetch_report_data(session, report_id, START, END, allowed_company_ids=BRANCHES)


@pytest.mark.asyncio
async def test_staff_efficiency_revenue_is_the_overviews_service_revenue_split_by_person(world):
    rows = {row['staff_id']: row for row in table_rows(await _report(world, 'staff_efficiency'), 'staff')}

    assert {staff_id: row['revenue'] for staff_id, row in rows.items()} == {1: 105.0, 2: 61.0, 3: 40.0}
    assert sum(row['revenue'] for row in rows.values()) == await _overview_service_revenue(world) == 206.0
    # Paid in the period for an earlier visit: the row comes from the payment alone and still names the person.
    assert (rows[3]['completed'], rows[3]['staff_name'], rows[3]['company_title']) == (0, 'Gamma', 'Second')


@pytest.mark.asyncio
async def test_client_revenue_is_the_overviews_service_revenue_split_by_client(world):
    report = await _report(world, 'top_clients_pareto')
    buckets = table_rows(report, 'client_pareto')

    assert sum(row['revenue'] for row in buckets) == await _overview_service_revenue(world) == 206.0
    # The payment of the visit without a client card is the residual line, not a client.
    assert [row['revenue'] for row in buckets if row['clients'] is None] == [5.0]
    assert sum(row['clients'] for row in buckets if row['clients'] is not None) == 3
