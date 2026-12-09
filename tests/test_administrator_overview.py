"""The Overview of a selected administrator shows his own Plan/fact row, his OPZ by day, and the money gates hold."""
import logging
from datetime import date, datetime

import pytest
from httpx import ASGITransport, AsyncClient

import api
import auth_deps
import dashboard_filters
import dashboard_service
from api import app
from clock import utcnow
from conftest import issue_access_token, session_override
from helpers import cached_password_hash
from kpi_helpers import extra_service
from models import (
    Appointment,
    Company,
    Group,
    ManualFactMetric,
    PortalAccount,
    PortalBranch,
    PortalUser,
    PlanMetric,
    PlanStaffInput,
    PortalUserBranch,
    Staff,
    Transaction,
)
from plan_config import ADMIN_METRIC_CODES

NOW = datetime(2025, 12, 31, 12, 0)
MARCH = (date(2025, 3, 1), date(2025, 3, 31))
ADMIN_ID = 3


def _visit(id, client_id, day, *, staff_id=1, created=None, attendance=1):
    return Appointment(
        id=id, company_id=1, client_id=client_id, staff_id=staff_id, date=day,
        datetime=datetime.combine(day, datetime.min.time()).replace(hour=12),
        attendance=attendance, create_date=created or datetime(2024, 1, 1, 9),
    )


def _manual(month, value, code='opz_qty'):
    first = date(2025, month, 1)
    last = date(2025, month, 28 if month == 2 else 31)
    return ManualFactMetric(
        period_start=first, period_end=last, company_id=1, staff_id=ADMIN_ID,
        metric_code=code, value=value, updated_at=datetime(2025, month, 28, 10),
    )


async def _seed(async_session, *, manual):
    async_session.add_all([
        Group(id=1, title='Group'),
        Company(id=1, title='Salon', timezone='UTC', group_id=1, portal_account_id=1),
        Staff(id=1, name='Barber one', position='Барбер', company_id=1),
        Staff(id=2, name='Barber two', position='Барбер', company_id=1),
        Staff(id=ADMIN_ID, name='Admin', position='Администратор', company_id=1),
    ])
    await async_session.flush()
    async_session.add_all([
        # February: a repeat visit of client 2 (first seen in January), rebooked; the base of the deltas.
        _visit(102, 2, date(2025, 2, 10)),
        _visit(103, 2, date(2025, 3, 25), attendance=0, created=datetime(2025, 2, 10, 13)),
        # March: client 1 comes on the 3rd and again on the 20th, rebooked after each; clients 2 and 3 once.
        _visit(1, 1, date(2025, 3, 3)),
        _visit(2, 1, date(2025, 3, 20), staff_id=2, created=datetime(2025, 3, 3, 13)),
        _visit(3, 1, date(2025, 4, 10), attendance=0, created=datetime(2025, 3, 20, 13)),
        _visit(4, 2, date(2025, 1, 10)),
        _visit(5, 2, date(2025, 3, 5)),
        _visit(6, 3, date(2025, 3, 7)),
        *manual,
    ])
    await async_session.commit()


def _plan_fact_row(plan_fact):
    group = next(group for group in plan_fact['groups'] if group.get('staff_id') == ADMIN_ID)
    return {metric['code']: metric['fact'] for metric in group['metrics']}


async def _summary(async_session, **kwargs):
    async_session.info.clear()
    return await dashboard_service.fetch_summary(
        async_session, *MARCH, company_id=1, staff_id=ADMIN_ID, factual_at=NOW, period_preset='month', **kwargs,
    )


@pytest.mark.asyncio
async def test_the_block_is_the_administrators_plan_fact_row_manual_top_up_included(async_session):
    await _seed(async_session, manual=[_manual(3, 3.0), _manual(3, 2.0, 'reviews_qty')])

    summary = await _summary(async_session)

    assert summary['service_attribution']['mode'] == 'administrator_schedule'
    async_session.info.clear()
    row = _plan_fact_row(
        await dashboard_service.fetch_plan_fact(async_session, *MARCH, company_id=1, staff_id=ADMIN_ID, factual_at=NOW),
    )
    metrics = summary['administrator_personal']['metrics']
    assert set(metrics) == set(ADMIN_METRIC_CODES)
    assert {code: metric['value'] for code, metric in metrics.items()} == row
    # Two calculated events and three added by hand, over the four visits credited to him.
    assert (row['opz_qty'], row['clients'], row['reviews_qty']) == (5.0, 4.0, 2.0)
    assert summary['administrator_personal']['opz_manual_qty'] == 3.0
    # The OPZ cards and the block are one number.
    assert summary['visit_metrics']['opz_qty'] == metrics['opz_qty']['value']
    assert summary['visit_metrics']['opz_pct'] == pytest.approx(metrics['opz_pct']['value'], abs=0.01)
    calculated = summary['visit_metrics']['opz_first_visit_qty'] + summary['visit_metrics']['opz_repeat_visit_qty']
    assert calculated + summary['administrator_personal']['opz_manual_qty'] == metrics['opz_qty']['value']


@pytest.mark.asyncio
async def test_the_block_carries_the_extra_services_of_the_visits_credited_to_him(async_session):
    await _seed(async_session, manual=[])
    async_session.add_all(extra_service(1, 10))
    await async_session.flush()
    # March's four visits are all credited to the only administrator, whoever the master was.
    async_session.add_all([
        Transaction(id=1, appointment_id=1, company_id=1, service_id=10, service_title='Extra', amount=2),
        Transaction(id=2, appointment_id=2, company_id=1, service_id=10, service_title='Extra', amount=4),
        Transaction(id=3, appointment_id=6, company_id=1, service_id=10, service_title='Extra', amount=1),
    ])
    await async_session.commit()

    summary = await _summary(async_session)

    metrics = summary['administrator_personal']['metrics']
    assert metrics['extra_services_qty']['value'] == 7.0
    assert metrics['extra_services_pct']['value'] == 175.0
    async_session.info.clear()
    plan_fact = await dashboard_service.fetch_plan_fact(async_session, *MARCH, company_id=1, factual_at=NOW)
    branch = {metric['code']: metric['fact'] for metric in plan_fact['parent_group']['metrics']}
    assert branch['extra_services_qty'] == metrics['extra_services_qty']['value']


@pytest.mark.asyncio
async def test_the_block_compares_with_the_previous_window_and_its_own_manual_top_up(async_session):
    await _seed(async_session, manual=[_manual(3, 3.0), _manual(2, 2.0)])

    summary = await _summary(async_session)

    metrics = summary['administrator_personal']['metrics']
    # February: one repeat event and the manual 2 over one visit credited to him.
    assert metrics['opz_qty']['previous_value'] == 3.0
    assert metrics['opz_qty']['change_pct'] == pytest.approx(66.67, abs=0.01)
    assert metrics['clients']['previous_value'] == 1.0
    assert metrics['clients']['change_pct'] == 300.0
    assert metrics['opz_pct']['previous_value'] == 300.0
    assert summary['visit_metrics']['opz_qty_change_pct'] == pytest.approx(66.67, abs=0.01)
    # The cards cannot tell "no such visits last month" from 0 % without the previous values: the summary carries them.
    visit_metrics = summary['visit_metrics']
    # The split of the previous window is read for its own days: February had a repeat event and no first visits.
    assert visit_metrics['opz_first_visit_pct_previous'] is None
    assert visit_metrics['opz_repeat_visit_pct_previous'] == 100.0
    assert visit_metrics['opz_repeat_visit_qty_change_pct'] == 0.0


@pytest.mark.asyncio
async def test_the_previous_week_inside_the_same_month_is_read_for_its_own_days(async_session):
    await _seed(async_session, manual=[])
    # A saved monthly plan makes both weeks share one plan period, so only the window tells them apart.
    async_session.add(PlanMetric(
        period_start=MARCH[0], period_end=MARCH[1], company_id=1, staff_id=ADMIN_ID,
        staff_category='administrator', metric_code='clients', value=5.0, updated_at=datetime(2025, 3, 1),
    ))
    await async_session.commit()

    summary = await dashboard_service.fetch_summary(
        async_session, date(2025, 3, 17), date(2025, 3, 23), company_id=1, staff_id=ADMIN_ID, factual_at=NOW,
        period_preset='week',
    )

    visit_metrics = summary['visit_metrics']
    # The 20th is a repeat visit that was rebooked; the week before it (10-16 March) has no visits at all.
    assert (visit_metrics['opz_repeat_visit_qty'], visit_metrics['opz_first_visit_qty']) == (1.0, 0.0)
    assert visit_metrics['opz_repeat_visit_pct_previous'] is None
    assert visit_metrics['opz_repeat_visit_qty_change_pct'] is None


@pytest.mark.asyncio
async def test_a_barber_overview_has_no_administrator_block(async_session):
    await _seed(async_session, manual=[])

    async_session.info.clear()
    summary = await dashboard_service.fetch_summary(
        async_session, *MARCH, company_id=1, staff_id=1, factual_at=NOW, period_preset='month',
    )

    assert summary['service_attribution']['mode'] == 'master'
    assert 'administrator_personal' not in summary


@pytest.mark.asyncio
async def test_the_daily_opz_series_sums_to_the_calculated_cards(async_session):
    await _seed(async_session, manual=[_manual(3, 3.0)])

    summary = await _summary(async_session)
    async_session.info.clear()
    daily = await dashboard_service.fetch_revenue_daily(
        async_session, *MARCH, company_id=1, staff_id=ADMIN_ID, factual_at=NOW, administrator_attribution=True,
    )
    async_session.info.clear()
    as_master = await dashboard_service.fetch_revenue_daily(
        async_session, *MARCH, company_id=1, staff_id=ADMIN_ID, factual_at=NOW,
    )

    visit_metrics = summary['visit_metrics']
    calculated = visit_metrics['opz_first_visit_qty'] + visit_metrics['opz_repeat_visit_qty']
    # The manual top-up is a month's number and cannot be spread over days.
    assert sum(row['opz_qty'] for row in daily) == calculated == 2
    assert sum(row['appointments'] for row in daily) == visit_metrics['first_visits'] + visit_metrics['repeat_visits']
    for row in daily:
        if row['appointments']:
            assert row['opz_pct'] == pytest.approx(100.0 * row['opz_qty'] / row['appointments'])
    # Without the Overview's flag the series stays the master's own: an administrator has no such visits.
    assert sum(row['opz_qty'] for row in as_master) == 0
    assert sum(row['appointments'] for row in as_master) == 0


async def _bundle_as(async_session, monkeypatch, role, *, user_id, linked_staff_id=None):
    monkeypatch.setattr(auth_deps, 'AUTH_REQUIRE_LOGIN', True)
    async_session.add(PortalAccount(id=1, label='Tenant', created_at=utcnow()))
    async_session.add(PortalBranch(portal_account_id=1, company_id=1))
    async_session.add(PortalUser(
        id=user_id, portal_account_id=1, email=f'{role}@example.com', password_hash=cached_password_hash('Passw0rd!x'),
        role=role, is_active=True, email_verified_at=utcnow(), created_at=utcnow(),
    ))
    await async_session.flush()
    async_session.add(PortalUserBranch(user_id=user_id, company_id=1))
    if linked_staff_id is not None:
        staff = await async_session.get(Staff, linked_staff_id)
        staff.portal_user_id = user_id
    await async_session.commit()
    token = await issue_access_token(async_session, user_id, role)

    override_db = session_override(async_session)

    app.dependency_overrides[api.get_async_db] = override_db
    params = {
        'start_date': '2025-03-01', 'end_date': '2025-03-31', 'company_id': 1, 'period_preset': 'month',
        'staff_id': ADMIN_ID,
    }
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
            response = await client.get(
                '/dashboard/bundle', params=params, headers={'Authorization': f'Bearer {token}'}
            )
    finally:
        app.dependency_overrides.clear()
        monkeypatch.setattr(auth_deps, 'AUTH_REQUIRE_LOGIN', False)
    assert response.status_code == 200, response.text
    return response.json()['data']


MONEY_CODES = {'revenue', 'avg_check_total', 'cosmo_sum'}


@pytest.mark.asyncio
async def test_an_owner_sees_every_metric_of_the_block(async_session, monkeypatch):
    await _seed(async_session, manual=[_manual(3, 3.0)])

    data = await _bundle_as(async_session, monkeypatch, 'owner', user_id=500)

    assert set(data['summary']['administrator_personal']['metrics']) == set(ADMIN_METRIC_CODES)


@pytest.mark.asyncio
async def test_a_manager_loses_the_money_the_default_hides_and_keeps_the_rest(async_session, monkeypatch):
    await _seed(async_session, manual=[_manual(3, 3.0)])

    data = await _bundle_as(async_session, monkeypatch, 'manager', user_id=501)

    # The manager default opens the average check only.
    assert set(data['summary']['administrator_personal']['metrics']) == set(ADMIN_METRIC_CODES) - {
        'revenue', 'cosmo_sum',
    }


@pytest.mark.asyncio
async def test_the_administrator_himself_sees_only_the_cosmetics_money_by_default(async_session, monkeypatch):
    await _seed(async_session, manual=[_manual(3, 3.0)])

    data = await _bundle_as(async_session, monkeypatch, 'admin', user_id=502, linked_staff_id=ADMIN_ID)

    metrics = data['summary']['administrator_personal']['metrics']
    assert MONEY_CODES & set(metrics) == {'cosmo_sum'}
    assert metrics['opz_qty']['value'] == 5.0
    assert 'total' not in data['summary']['revenue']
    assert all('revenue' not in row for row in data['revenue_daily'])
    assert sum(row['opz_qty'] for row in data['revenue_daily']) == 2


FEB_TO_MARCH = (date(2025, 2, 1), date(2025, 3, 31))


def _role_in(month, category):
    last = date(2025, month, 28 if month == 2 else 31)
    return PlanStaffInput(
        period_start=date(2025, month, 1), period_end=last, company_id=1, staff_id=ADMIN_ID,
        staff_category=category, updated_at=datetime(2025, month, 1),
    )


async def _seed_role_change(async_session):
    """The staff member is a barber in February and the administrator in March; the window spans both."""
    await _seed(async_session, manual=[_manual(3, 1.0), _manual(2, 7.0)])
    async_session.add_all([
        _role_in(2, 'barber'),
        _role_in(3, 'administrator'),
        # February as a barber: client 10's first visit, rebooked the same day.
        _visit(20, 10, date(2025, 2, 5), staff_id=ADMIN_ID),
        _visit(21, 10, date(2025, 3, 20), attendance=0, created=datetime(2025, 2, 5, 13)),
        # A repeat visit without a rebooking.
        _visit(22, 11, date(2025, 2, 12), staff_id=ADMIN_ID),
        _visit(23, 11, date(2025, 1, 8)),
        # A repeat visit, rebooked the same day.
        _visit(24, 13, date(2025, 2, 18), staff_id=ADMIN_ID),
        _visit(25, 13, date(2025, 1, 15)),
        _visit(26, 13, date(2025, 3, 28), attendance=0, created=datetime(2025, 2, 18, 13)),
    ])
    await async_session.commit()


@pytest.mark.asyncio
async def test_role_change_inside_the_window_keeps_overview_and_plan_fact_in_agreement(async_session):
    """A barber month and an administrator month in one window: the Overview credits each the way Plan/fact does.

    Catches the barber half (his own visits and his own anchored events) being dropped, double counted or read
    differently from the administrator half, which would split the Overview cards from his Plan/fact row.
    """
    await _seed_role_change(async_session)

    async_session.info.clear()
    summary = await dashboard_service.fetch_summary(
        async_session, *FEB_TO_MARCH, company_id=1, staff_id=ADMIN_ID, factual_at=NOW,
    )
    async_session.info.clear()
    row = _plan_fact_row(await dashboard_service.fetch_plan_fact(
        async_session, *FEB_TO_MARCH, company_id=1, staff_id=ADMIN_ID, factual_at=NOW,
    ))
    async_session.info.clear()
    daily = await dashboard_service.fetch_revenue_daily(
        async_session, *FEB_TO_MARCH, company_id=1, staff_id=ADMIN_ID, factual_at=NOW,
        administrator_attribution=True,
    )

    assert summary['service_attribution']['mode'] == 'administrator_schedule'
    personal = summary['administrator_personal']
    metrics = personal['metrics']
    assert {code: metric['value'] for code, metric in metrics.items()} == row
    visit_metrics = summary['visit_metrics']
    first, repeat = visit_metrics['opz_first_visit_qty'], visit_metrics['opz_repeat_visit_qty']
    # February's barber month: client 10 (first visit) and client 13 (repeat). March's administrator month: the
    # two events of the shared seed. The events anchored on the other barbers' visits are nobody's here.
    assert (first, repeat) == (2.0, 2.0)
    # Only the administrator month takes the manual top-up: the 7 typed for February, when he was a barber, is out.
    assert personal['opz_manual_qty'] == 1.0
    assert first + repeat + personal['opz_manual_qty'] == metrics['opz_qty']['value'] == visit_metrics['opz_qty']
    # The visits the percentage divides by are the row's clients: three in February, four credited in March.
    assert visit_metrics['first_visits'] + visit_metrics['repeat_visits'] == metrics['clients']['value'] == 7.0
    # Of them the client's first in the branch: client 10 in February, clients 1 and 3 in March.
    assert visit_metrics['first_visits'] == 3.0
    assert visit_metrics['opz_first_visit_pct'] == pytest.approx(100.0 * first / 3.0)
    assert visit_metrics['opz_repeat_visit_pct'] == pytest.approx(100.0 * repeat / 4.0)
    assert visit_metrics['opz_pct'] == pytest.approx(metrics['opz_pct']['value'], abs=0.01)
    # The daily series is the calculated part, and its visits are the same base.
    assert sum(day['opz_qty'] for day in daily) == first + repeat
    assert sum(day['appointments'] for day in daily) == visit_metrics['first_visits'] + visit_metrics['repeat_visits']


FEBRUARY = (date(2025, 2, 1), date(2025, 2, 28))


def _plan_fact_with_opz(by_window_start):
    """A stand-in for the Plan/fact path: the administrator's row with only the `opz_qty` fact of the window."""

    async def groups(db, start, end, *args, **kwargs):
        return [{'metrics': [{'code': 'opz_qty', 'fact': by_window_start[start]}]}]

    return groups


async def _personal_block(async_session, monkeypatch, caplog, *, plan_fact, calculated):
    monkeypatch.setattr(dashboard_service, '_staff_plan_groups_for_branch', _plan_fact_with_opz(plan_fact))
    # The `yclients` logger does not propagate to root (see api.py), so attach the capture handler directly.
    logger = logging.getLogger('yclients.dashboard')
    logger.addHandler(caplog.handler)
    try:
        with caplog.at_level(logging.WARNING, logger='yclients.dashboard'):
            result = await dashboard_service._administrator_personal_block(
                async_session, dashboard_filters.DateRange(*MARCH), dashboard_filters.DateRange(*FEBRUARY),
                1, ADMIN_ID, NOW, calculated,
            )
    finally:
        logger.removeHandler(caplog.handler)
    warnings = [
        record for record in caplog.records if record.name == 'yclients.dashboard' and record.levelno == logging.WARNING
    ]
    return result, warnings


@pytest.mark.asyncio
async def test_negative_manual_top_up_is_clamped_and_logged(async_session, monkeypatch, caplog):
    """Plan/fact below the Overview's calculation never shows a negative top-up, and says the two diverged.

    Catches a lost clamp (a negative "extra OPZ" on the card, dragging the total under the calculation) and a lost
    warning (the attributions drift apart silently). February is the control: its top-up is a real, positive one.
    """
    (block, current_top_up, previous_top_up), warnings = await _personal_block(
        async_session, monkeypatch, caplog,
        plan_fact={MARCH[0]: 3.0, FEBRUARY[0]: 6.0}, calculated=(5.0, 4.0),
    )

    assert block['opz_manual_qty'] == 0.0
    assert (current_top_up, previous_top_up) == (0.0, 2.0)
    # Only the top-up is clamped: the block still shows what Plan/fact says.
    assert block['metrics']['opz_qty']['value'] == 3.0
    assert len(warnings) == 1


@pytest.mark.asyncio
async def test_non_negative_manual_top_up_is_kept_without_a_warning(async_session, monkeypatch, caplog):
    """A top-up of zero or more is the normal case: it passes through as is and nothing is logged.

    Catches a clamp that zeroes every top-up and a warning that fires on the boundary (calculation == Plan/fact).
    """
    (block, current_top_up, previous_top_up), warnings = await _personal_block(
        async_session, monkeypatch, caplog,
        plan_fact={MARCH[0]: 8.0, FEBRUARY[0]: 4.0}, calculated=(5.0, 4.0),
    )

    assert block['opz_manual_qty'] == 3.0
    assert (current_top_up, previous_top_up) == (3.0, 0.0)
    assert warnings == []


@pytest.mark.asyncio
@pytest.mark.parametrize('stranger', [7, 8], ids=['other_branch', 'portal_mirror'])
async def test_opz_facts_of_someone_outside_the_branch_roster_are_zero(async_session, stranger):
    """An id that is not in the branch's staff list gets no OPZ, even with visits and events filed under it.

    Catches the early return of `_compute_staff_opz_segments` being lost: the id would then be read as a barber of
    the branch and take the events of whatever visits carry it (a stale id of a transferred employee, a portal
    account's mirror row). The roster member is the control: the same window does hold events for him.
    """
    await _seed(async_session, manual=[])
    async_session.add_all([
        Company(id=2, title='Other salon', timezone='UTC', group_id=1, portal_account_id=1),
        Staff(id=7, name='Moved away', position='Барбер', company_id=2),
        Staff(id=8, name='Owner account', position='owner', company_id=1),
    ])
    await async_session.flush()
    async_session.add_all([
        # Client 5 comes to the stranger's id and is rebooked the same day: an event anchored on him.
        _visit(50, 5, date(2025, 3, 12), staff_id=stranger),
        _visit(51, 5, date(2025, 4, 20), attendance=0, created=datetime(2025, 3, 12, 13)),
    ])
    await async_session.commit()
    async_session.info.clear()

    args = (*MARCH, *MARCH, 1)
    segments = await dashboard_service._staff_opz_segments(async_session, *args, stranger, NOW)
    facts = await dashboard_service._staff_opz_window_facts(async_session, *args, stranger, NOW)
    member = await dashboard_service._staff_opz_window_facts(async_session, *args, ADMIN_ID, NOW)

    assert segments == ()
    assert facts == (0.0, 0.0, 0, 0)
    # (after first, after repeat, visits, first visits): the roster member's own seeded events and visits.
    assert member == (1.0, 1.0, 4, 2)
