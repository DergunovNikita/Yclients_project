"""A role without revenue must not get a ruble amount from a report, the Overview or Plan/fact, wherever it is hiding.

The shape-only check on an empty database (test_dashboard_reports_registry) cannot see a leaked *value*: a note such as
"revenue N" or a bare number in a card only exists once there is data. These tests seed payments with amounts
that are unlikely to be counts and search every numeric and text leaf of the payload for them.
"""
import re
from datetime import date, datetime

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

import api
import dashboard_reports
import dashboard_routes
from api import app
from auth_scope import AccessContext
from models import (
    AccountCatalog,
    Appointment,
    Client,
    Comment,
    Company,
    FinancialTransaction,
    GoodTransaction,
    Group,
    PlanMetric,
    PortalAccount,
    PortalBranch,
    Staff,
    Transaction,
)
from conftest import session_override

PERIOD = {'start_date': '2026-06-01', 'end_date': '2026-06-30'}
FROZEN_NOW = datetime(2026, 9, 15, 12, 0)
SERVICE_PAYMENTS = (1234.5, 678.25, 9876.5)
GOODS_PAYMENT = 4321.75
SERVICE_LINES = (1555.5, 1666.25)
# What the reports derive from them: totals, each barber's revenue and average check.
DERIVED_AMOUNTS = (sum(SERVICE_PAYMENTS), sum(SERVICE_PAYMENTS) + GOODS_PAYMENT, 1912.75, 14198.25, 637.58, 7099.12)
# Service line costs are seeded for the visits but no report shows them (revenue is read from payments), so they
# are not watched: `test_every_forbidden_amount_is_visible_to_the_owner_somewhere` keeps this list honest.
FORBIDDEN_AMOUNTS = (*SERVICE_PAYMENTS, GOODS_PAYMENT, *DERIVED_AMOUNTS)
# Reports whose own gate is a money code other than `revenue`; a role without it gets a 403, not a payload.
OWN_MONEY_GATE = set(dashboard_reports.YANDEX_PAY_REPORTS)
# Built by the route (report_usage) or stripped by it (staff_leaderboard): tested separately.
ROUTE_HANDLED = {'staff_leaderboard', dashboard_reports.REPORT_USAGE_ID}


def _numbers_in(text: str) -> list[float]:
    squeezed = re.sub(r'\s', '', text).replace(',', '.')
    return [float(token) for token in re.findall(r'\d+(?:\.\d+)?', squeezed)]


def leaked_amounts(node, amounts=FORBIDDEN_AMOUNTS) -> list:
    """Every seeded amount that shows up as a number or inside a text, however it is formatted.

    Blind to rounded (`9877`) and abbreviated (`9,9 тыс.`) renderings: no report writes money that way today.
    """
    if isinstance(node, dict):
        return [hit for value in node.values() for hit in leaked_amounts(value, amounts)]
    if isinstance(node, list):
        return [hit for value in node for hit in leaked_amounts(value, amounts)]
    if isinstance(node, bool) or node is None:
        return []
    values = _numbers_in(node) if isinstance(node, str) else [float(node)] if isinstance(node, (int, float)) else []
    return [amount for amount in amounts if any(abs(value - amount) < 0.01 for value in values)]


@pytest_asyncio.fixture
async def seeded(async_session, freeze_now):
    freeze_now(FROZEN_NOW)
    async_session.add_all([
        Group(id=1, title='G'),
        PortalAccount(id=1, label='Tenant', created_at=datetime(2026, 1, 1)),
        Company(id=1, title='Alpha', group_id=1),
    ])
    await async_session.flush()
    async_session.add_all([
        PortalBranch(portal_account_id=1, company_id=1),
        Staff(id=1, name='Barber', position='Барбер', company_id=1),
        Staff(id=2, name='Other barber', position='Барбер', company_id=1),
        AccountCatalog(company_id=1, account_id=10, title='Cash', type=0, updated_at=FROZEN_NOW),
        AccountCatalog(company_id=1, account_id=11, title='Card', type=1, updated_at=FROZEN_NOW),
        *[Client(id=n, name=f'Client {n}', company_id=1, visits_count=2) for n in (1, 2, 3)],
    ])
    await async_session.flush()
    visits = [(101, 1, 1, 2), (102, 2, 1, 9), (103, 3, 2, 16), (104, 1, 2, 23), (105, 2, 1, 27)]
    async_session.add_all([
        Appointment(
            id=visit_id, external_id=visit_id, company_id=1, staff_id=staff, client_id=client,
            date=date(2026, 6, day), datetime=datetime(2026, 6, day, 11), attendance=1,
        )
        for visit_id, client, staff, day in visits
    ])
    await async_session.flush()
    async_session.add_all([
        Transaction(appointment_id=101, service_id=1, service_title='Cut', cost=SERVICE_LINES[0], company_id=1),
        Transaction(appointment_id=102, service_id=1, service_title='Cut', cost=SERVICE_LINES[1], company_id=1),
        Transaction(appointment_id=103, service_id=2, service_title='Beard', cost=SERVICE_LINES[0], company_id=1),
        Transaction(appointment_id=103, service_id=1, service_title='Cut', cost=SERVICE_LINES[1], company_id=1),
        FinancialTransaction(
            id=1, company_id=1, date=datetime(2026, 6, 2, 12), amount=SERVICE_PAYMENTS[0], account_id=10,
            record_id=101, sold_item_type='service', master_id=1,
        ),
        FinancialTransaction(
            id=2, company_id=1, date=datetime(2026, 6, 9, 12), amount=SERVICE_PAYMENTS[1], account_id=10,
            record_id=102, sold_item_type='service', master_id=1,
        ),
        FinancialTransaction(
            id=3, company_id=1, date=datetime(2026, 6, 16, 12), amount=SERVICE_PAYMENTS[2], account_id=11,
            record_id=103, sold_item_type='service', master_id=2,
        ),
        FinancialTransaction(
            id=4, company_id=1, date=datetime(2026, 6, 23, 12), amount=GOODS_PAYMENT, account_id=11,
            record_id=104, sold_item_type='goods_transaction', master_id=2,
        ),
        Comment(id=1, company_id=1, master_id=1, date=datetime(2026, 6, 3, 12), rating=3, text='Slow', record_id=101),
        Comment(id=2, company_id=1, master_id=2, date=datetime(2026, 6, 17, 12), rating=5, text='Great', record_id=103),
    ])
    await async_session.commit()
    return async_session


def _context(role, money_metrics):
    return AccessContext.from_user(
        user_id=11, role=role, portal_account_id=1, company_ids=[1], money_metrics=money_metrics
    )


async def _get(seeded, ctx, report_id, **extra):
    return await _get_path(
        seeded, ctx, '/dashboard/reports/data', report_id=report_id, compare_previous=True, **extra
    )


async def _get_path(seeded, ctx, path, **params):
    override_db = session_override(seeded)

    app.dependency_overrides[api.get_async_db] = override_db
    app.dependency_overrides[dashboard_routes.get_dashboard_access] = lambda: ctx
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
            return await client.get(path, params={**PERIOD, **params})
    finally:
        app.dependency_overrides.clear()


def test_the_detector_finds_an_amount_in_every_shape_a_leak_can_take():
    assert leaked_amounts({'cards': [{'value': 1234.5}]})
    assert leaked_amounts({'rows': [[1, '1 234,50 ₽']]})
    assert leaked_amounts({'notes': [{'text': 'Revenue was 9 876.5 for the month'}]})
    assert leaked_amounts({'series': {'data': [3, 4321.75]}})


def test_the_detector_ignores_counts_and_dates():
    assert leaked_amounts({'cards': [{'value': 5}], 'period': '2026-06-01', 'share': '12,5%'}) == []


@pytest.mark.asyncio
async def test_every_forbidden_amount_is_visible_to_the_owner_somewhere(seeded):
    # A watched amount that no report ever shows would guard nothing: it must be findable for a role with revenue.
    shown = set()
    for report_id in dashboard_reports.REPORT_REGISTRY:
        if report_id == dashboard_reports.REPORT_USAGE_ID:
            continue
        response = await _get(seeded, _context('owner', None), report_id)
        if response.status_code == 200:
            shown.update(leaked_amounts(response.json()))

    assert set(FORBIDDEN_AMOUNTS) - shown == set()


@pytest.mark.asyncio
async def test_a_report_declared_money_free_carries_no_seeded_amount_to_a_role_without_revenue(seeded):
    ctx = _context('manager', frozenset())
    checked = []
    for report_id, definition in dashboard_reports.REPORT_REGISTRY.items():
        if definition.requires_financials or report_id in ROUTE_HANDLED:
            continue
        response = await _get(seeded, ctx, report_id)
        if report_id in OWN_MONEY_GATE:
            assert response.status_code == 403, report_id
            continue
        assert response.status_code == 200, (report_id, response.text)
        assert leaked_amounts(response.json()) == [], report_id
        checked.append(report_id)
    assert {'peak_load', 'bookings_dynamics', 'nps_dashboard', 'new_clients_by_master'} <= set(checked)


@pytest.mark.asyncio
async def test_the_leaderboards_are_stripped_of_money_for_a_role_without_revenue(seeded):
    ctx = _context('manager', frozenset())

    response = await _get(seeded, ctx, 'staff_leaderboard')

    assert response.status_code == 200
    assert leaked_amounts(response.json()) == []


# ---------- the Overview, Plan/fact and the mixed ratings, right by right ----------

BUNDLE = '/dashboard/bundle'
PLAN_FACT = '/dashboard/widget/plan_fact'
RATINGS = '/dashboard/reports/data'
COSMETICS_SALE = 3456.75
ADMINISTRATOR_COSMETICS_SALE = 2468.25
REVENUE_PLAN = 87654.25
REVENUE = sum(SERVICE_PAYMENTS) + GOODS_PAYMENT
# What each money right opens. The amounts of a right a role lacks must not reach it on any page.
AMOUNTS_BY_RIGHT = {
    'revenue': (
        *SERVICE_PAYMENTS, GOODS_PAYMENT, sum(SERVICE_PAYMENTS), REVENUE, 1912.75, 14198.25,
        REVENUE_PLAN, REVENUE_PLAN - REVENUE,
    ),
    # Of the branch (all, services, goods), then of each barber.
    'avg_check': (3222.2, 2357.85, 864.35, 637.58, 7099.12),
    'cosmo_sum': (COSMETICS_SALE, ADMINISTRATOR_COSMETICS_SALE, COSMETICS_SALE + ADMINISTRATOR_COSMETICS_SALE),
}
ALL_AMOUNTS = tuple(amount for amounts in AMOUNTS_BY_RIGHT.values() for amount in amounts)


@pytest_asyncio.fixture
async def seeded_overview(seeded):
    """`seeded` plus what only these pages show: cosmetics sales, a revenue plan and an administrator."""
    seeded.add_all([
        Staff(id=3, name='Administrator', position='Администратор', company_id=1),
        GoodTransaction(
            id=1, type_id=1, amount=-3.0, cost=COSMETICS_SALE, master_id=1, company_id=1,
            date=datetime(2026, 6, 10, 12),
        ),
        GoodTransaction(
            id=2, type_id=1, amount=-2.0, cost=ADMINISTRATOR_COSMETICS_SALE, master_id=3, company_id=1,
            date=datetime(2026, 6, 11, 12),
        ),
        PlanMetric(
            period_start=date(2026, 6, 1), period_end=date(2026, 6, 30), company_id=1, metric_code='revenue',
            value=REVENUE_PLAN, updated_at=FROZEN_NOW,
        ),
    ])
    await seeded.commit()
    return seeded


async def _shown_amounts(seeded, ctx, path, **params) -> set:
    if path == RATINGS:
        params['report_id'] = 'staff_leaderboard'
    response = await _get_path(seeded, ctx, path, **params)
    assert response.status_code == 200, response.text
    return set(leaked_amounts(response.json(), ALL_AMOUNTS))


@pytest.mark.asyncio
async def test_the_owner_finds_every_watched_amount_on_the_overview_or_in_plan_fact(seeded_overview):
    # Without this the tests below would also pass on empty answers.
    owner = _context('owner', None)
    overview = await _shown_amounts(seeded_overview, owner, BUNDLE)
    plan_fact = await _shown_amounts(seeded_overview, owner, PLAN_FACT)

    assert set(ALL_AMOUNTS) - overview - plan_fact == set()


@pytest.mark.asyncio
@pytest.mark.parametrize('path', [BUNDLE, PLAN_FACT, RATINGS])
@pytest.mark.parametrize('rights', [(), ('avg_check',), ('cosmo_sum',), ('revenue',)])
async def test_a_page_carries_only_the_amounts_the_role_has_the_right_to(seeded_overview, path, rights):
    allowed = {amount for right in rights for amount in AMOUNTS_BY_RIGHT[right]}

    shown = await _shown_amounts(seeded_overview, _context('manager', frozenset(rights)), path)

    assert shown - allowed == set()


@pytest.mark.postgres_only
@pytest.mark.asyncio
@pytest.mark.parametrize(('rights', 'expected'), [
    ((), set()),
    (('cosmo_sum',), {ADMINISTRATOR_COSMETICS_SALE}),
])
async def test_the_overview_of_an_administrator_shows_their_cosmetics_sum_and_no_other_money(
    seeded_overview, rights, expected
):
    """One selected administrator is the only case where the Overview carries a plan metric: their own block."""
    ctx = _context('admin', frozenset(rights))

    assert await _shown_amounts(seeded_overview, ctx, BUNDLE, staff_id=3) == expected
