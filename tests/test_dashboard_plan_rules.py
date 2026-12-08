"""Dashboard JSON API: the `plan_rules` block of the Plan/fact response."""

from calendar import monthrange
from datetime import date, datetime

import pytest
from sqlalchemy import delete

from clock import utcnow
import auth_deps
from conftest import issue_access_token
from dashboard_service import fetch_plan_fact
from helpers import cached_password_hash
from kpi_helpers import FOUR_GROUP_ID_BY_CODE, four_groups, group_plan_pct
from models import (
    Company,
    Group,
    PortalAccount,
    PortalBranch,
    PortalUser,
    PortalUserBranch,
    PlanBranchGroupSetting,
    PlanBranchSetting,
    PlanMetric,
    Staff,
)


async def _seed_plan_rules_branch(async_session, *, settings=None, reporting_end_date=None, month=(2025, 1)):
    """One branch with a saved month plan; `settings` are the stored fractions of its rule row.

    The `wax_pct`-style keys are the four seeded groups' percents, stored per group.
    """
    year, month_number = month
    month_start = date(year, month_number, 1)
    month_end = date(year, month_number, monthrange(year, month_number)[1])
    settings = dict(settings) if settings is not None else None
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Salon', group_id=1, portal_account_id=1, reporting_end_date=reporting_end_date),
        Staff(id=1, name='Master', position='Барбер', company_id=1),
        *four_groups(),
    ])
    await async_session.flush()
    async_session.add(PlanMetric(
        period_start=month_start,
        period_end=month_end,
        company_id=1,
        metric_code='revenue',
        value=1000.0,
        updated_at=datetime(2025, 1, 1),
    ))
    if settings is not None:
        for code, group_id in FOUR_GROUP_ID_BY_CODE.items():
            field = {'wax_qty': 'wax_pct', 'camouflage_qty': 'camouflage_pct', 'face_care_qty': 'face_care_pct',
                     'head_care_qty': 'head_care_pct'}[code]
            if (fraction := settings.pop(field, None)) is not None:
                async_session.add(group_plan_pct(1, group_id, fraction, month_start, month_end))
        async_session.add(PlanBranchSetting(
            period_start=month_start,
            period_end=month_end,
            company_id=1,
            updated_at=datetime(2025, 1, 1),
            **settings,
        ))
    await async_session.commit()


FULL_PLAN_RULES = {
    'wax_pct': 0.3,
    'head_care_pct': 0.1,
    'face_care_pct': 0.1,
    'camouflage_pct': 0.08,
    'cosmo_pct': 0.09,
    'opz_pct': 0.3,
    'cosmo_price': 450.0,
}


@pytest.mark.asyncio
async def test_plan_fact_single_branch_returns_plan_rules_in_percent(async_session):
    await _seed_plan_rules_branch(async_session, settings=FULL_PLAN_RULES)

    result = await fetch_plan_fact(async_session, date(2025, 1, 1), date(2025, 1, 31), company_id=1)

    # The price is money and is not a rule.
    assert result['plan_rules'] == {
        'wax_qty': 30.0,
        'head_care_qty': 10.0,
        'face_care_qty': 10.0,
        'camouflage_qty': 8.0,
        'cosmo_qty': 9.0,
        'opz_qty': 30.0,
    }


@pytest.mark.asyncio
async def test_plan_fact_plan_rules_omit_null_fields_and_collapse_to_none(async_session):
    await _seed_plan_rules_branch(async_session, settings={'wax_pct': 0.25, 'cosmo_price': 450.0})

    partial = await fetch_plan_fact(async_session, date(2025, 1, 1), date(2025, 1, 31), company_id=1)

    assert partial['plan_rules'] == {'wax_qty': 25.0}

    await async_session.execute(delete(PlanBranchGroupSetting))
    await async_session.commit()
    async_session.info.clear()

    empty = await fetch_plan_fact(async_session, date(2025, 1, 1), date(2025, 1, 31), company_id=1)

    assert empty['plan_rules'] is None


@pytest.mark.asyncio
async def test_plan_fact_plan_rules_are_none_without_a_row_for_the_plan_period(async_session):
    await _seed_plan_rules_branch(async_session, settings=FULL_PLAN_RULES)

    spans_two_months = await fetch_plan_fact(async_session, date(2025, 1, 15), date(2025, 2, 10), company_id=1)
    mid_month = await fetch_plan_fact(async_session, date(2025, 1, 10), date(2025, 1, 20), company_id=1)
    other_month = await fetch_plan_fact(async_session, date(2025, 3, 1), date(2025, 3, 31), company_id=1)

    # A window over two months resolves to itself, so no rule row matches it.
    assert spans_two_months['plan_period'] == {'start': '2025-01-15', 'end': '2025-02-10'}
    assert spans_two_months['plan_rules'] is None
    # A window inside the saved month resolves to the whole month, and the month's rules apply.
    assert mid_month['plan_period'] == {'start': '2025-01-01', 'end': '2025-01-31'}
    assert mid_month['plan_rules']['wax_qty'] == 30.0
    assert other_month['plan_rules'] is None


@pytest.mark.asyncio
async def test_plan_fact_plan_rules_follow_the_reporting_window(async_session):
    await _seed_plan_rules_branch(
        async_session,
        settings=FULL_PLAN_RULES,
        reporting_end_date=date(2024, 12, 31),
    )

    result = await fetch_plan_fact(async_session, date(2025, 1, 1), date(2025, 1, 31), company_id=1)

    assert result['plan_rules'] is None


@pytest.mark.asyncio
async def test_plan_fact_plan_rules_are_none_for_a_month_before_the_branch_opened(async_session):
    await _seed_plan_rules_branch(async_session, settings=FULL_PLAN_RULES)
    company = await async_session.get(Company, 1)
    company.reporting_start_date = date(2025, 2, 1)
    await async_session.commit()

    result = await fetch_plan_fact(async_session, date(2025, 1, 1), date(2025, 1, 31), company_id=1)

    # The plan itself is cut by the same window, so the rules behind it go too.
    assert result['plan_rules'] is None


@pytest.mark.asyncio
async def test_plan_fact_plan_rules_survive_a_window_that_ends_on_the_last_day(async_session):
    await _seed_plan_rules_branch(
        async_session,
        settings=FULL_PLAN_RULES,
        reporting_end_date=date(2025, 1, 31),
    )

    result = await fetch_plan_fact(async_session, date(2025, 1, 1), date(2025, 1, 31), company_id=1)

    assert result['plan_rules']['opz_qty'] == 30.0


@pytest.mark.asyncio
async def test_plan_fact_plan_rules_are_not_computed_for_the_ratings_report(async_session):
    await _seed_plan_rules_branch(async_session, settings=FULL_PLAN_RULES)

    result = await fetch_plan_fact(
        async_session, date(2025, 1, 1), date(2025, 1, 31), company_id=1, for_ratings=True
    )

    assert result['plan_rules'] is None


@pytest.mark.asyncio
async def test_plan_fact_plan_rules_are_none_for_an_unknown_branch_and_absent_from_the_network(async_session):
    await _seed_plan_rules_branch(async_session, settings=FULL_PLAN_RULES)

    unknown = await fetch_plan_fact(async_session, date(2025, 1, 1), date(2025, 1, 31), company_id=999)
    network = await fetch_plan_fact(async_session, date(2025, 1, 1), date(2025, 1, 31))

    assert unknown['plan_rules'] is None
    assert 'plan_rules' not in network


@pytest.mark.asyncio
async def test_plan_rules_reach_roles_without_money_and_personal_roles(async_session, monkeypatch, client):
    monkeypatch.setattr(auth_deps, 'AUTH_REQUIRE_LOGIN', True)
    await _seed_plan_rules_branch(async_session, settings=FULL_PLAN_RULES)
    async_session.add_all([
        PortalAccount(id=1, label='Tenant', created_at=utcnow()),
        PortalBranch(portal_account_id=1, company_id=1),
        *(
            PortalUser(
                id=user_id,
                portal_account_id=1,
                email=f'{role}-rules@example.com',
                password_hash=cached_password_hash('Passw0rd12345!'),
                role=role,
                is_active=True,
                email_verified_at=utcnow(),
                created_at=utcnow(),
            )
            for user_id, role in ((300, 'manager'), (301, 'barber'))
        ),
        PortalUserBranch(user_id=300, company_id=1),
        PortalUserBranch(user_id=301, company_id=1),
    ])
    staff = await async_session.get(Staff, 1)
    staff.portal_user_id = 301
    await async_session.commit()

    manager_headers = {'Authorization': f'Bearer {await issue_access_token(async_session, 300, "manager")}'}
    barber_headers = {'Authorization': f'Bearer {await issue_access_token(async_session, 301, "barber")}'}
    params = {'start_date': '2025-01-01', 'end_date': '2025-01-31', 'company_id': 1}
    manager = await client.get('/dashboard/widget/plan_fact', params=params, headers=manager_headers)
    barber = await client.get('/dashboard/widget/plan_fact', params=params, headers=barber_headers)
    monkeypatch.setattr(auth_deps, 'AUTH_REQUIRE_LOGIN', False)

    expected = {
        'wax_qty': 30.0,
        'head_care_qty': 10.0,
        'face_care_qty': 10.0,
        'camouflage_qty': 8.0,
        'cosmo_qty': 9.0,
        'opz_qty': 30.0,
    }
    assert manager.status_code == 200
    assert manager.json()['data']['financials_hidden'] is True
    assert manager.json()['data']['plan_rules'] == expected
    assert barber.status_code == 200
    # The personal role gets no branch row, but the rules are not whole-branch totals.
    assert 'parent_group' not in barber.json()['data']
    assert barber.json()['data']['plan_rules'] == expected
