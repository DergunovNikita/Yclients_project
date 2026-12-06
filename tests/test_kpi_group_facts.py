"""KPI facts follow the group of the (branch, service) pair: not the title, not a label, and only active groups."""

from datetime import date, datetime

import pytest
from sqlalchemy import select

import dashboard_service
from dashboard_service import fetch_plan_fact, fetch_summary, fetch_top_services
from kpi_helpers import group_member, group_plan_pct, kpi_group
from models import (
    Appointment, Company, FinancialTransaction, Group, KpiGroupService, PlanBranchGroupSetting, PortalBranch, Staff,
    Transaction,
)
from portal_tenant_ownership import reassign_branch_from_admin_only_tenant

START, END = date(2025, 1, 1), date(2025, 1, 31)


async def _seed(db, *, groups, members):
    """One barber and one administrator; services 10 / 11 / 12 each sold twice by the barber, at 100 apiece."""
    db.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Salon', group_id=1, portal_account_id=1),
        Staff(id=1, name='Barber', position='Барбер', company_id=1),
        Staff(id=2, name='Admin', position='Администратор', company_id=1),
        *groups,
        *members,
    ])
    await db.flush()
    db.add(Appointment(
        id=1, company_id=1, staff_id=1, date=date(2025, 1, 10), datetime=datetime(2025, 1, 10, 12), attendance=1,
    ))
    await db.flush()
    for service_id, title in ((10, 'Стрижка'), (11, 'воск бровей'), (12, 'Прочее')):
        db.add(Transaction(
            id=service_id, appointment_id=1, company_id=1, service_id=service_id, service_title=title, amount=2,
        ))
        db.add(FinancialTransaction(
            id=service_id, company_id=1, record_id=1, date=datetime(2025, 1, 10, 13), amount=100.0,
            sold_item_id=service_id, sold_item_type='service', master_id=1,
        ))
    await db.commit()


async def _facts(db):
    db.info.clear()
    result = await fetch_plan_fact(db, START, END, company_id=1, for_ratings=True)
    branch = {cell['code']: cell['fact'] for cell in result['parent_group']['metrics']}
    staff = {
        group['staff_id']: {cell['code']: cell['fact'] for cell in group['metrics']}
        for group in result['groups']
        if group.get('staff_id') is not None
    }
    return branch, staff


@pytest.mark.asyncio
async def test_a_service_counts_in_the_group_of_its_pair_whatever_its_title_says(async_session):
    await _seed(
        async_session,
        groups=[kpi_group(1, 'wax_qty')],
        members=[group_member(1, 10, 1)],  # «Стрижка» in the wax group; «воск бровей» (11) in no group
    )

    branch, staff = await _facts(async_session)

    assert branch['wax_qty'] == 2.0
    assert staff[1]['wax_qty'] == 2.0
    assert branch['extra_services_qty'] == 2.0


@pytest.mark.asyncio
async def test_pairs_without_a_membership_or_with_no_group_are_not_counted(async_session):
    await _seed(
        async_session,
        groups=[kpi_group(1, 'wax_qty')],
        members=[group_member(1, 11, None), group_member(2, 10, 1)],  # reviewed without a group; another branch
    )

    branch, _ = await _facts(async_session)

    assert branch['wax_qty'] == 0.0
    assert branch['extra_services_qty'] == 0.0


@pytest.mark.asyncio
async def test_an_archived_group_is_counted_nowhere(async_session):
    await _seed(
        async_session,
        groups=[kpi_group(1, 'wax_qty', is_active=False), kpi_group(2, 'camouflage_qty')],
        members=[group_member(1, 10, 1), group_member(1, 11, 2)],
    )

    branch, staff = await _facts(async_session)
    summary = await fetch_summary(async_session, START, END, company_id=1)
    top = await fetch_top_services(async_session, START, END, company_id=1, only_extra=True)

    assert 'wax_qty' not in branch and 'wax_qty' not in staff[1]  # an archived group has no column
    assert branch['camouflage_qty'] == 2.0
    assert branch['extra_services_qty'] == 2.0
    assert summary['revenue']['extra_service_count'] == 2.0
    assert summary['revenue']['extra_service_revenue'] == 100.0
    assert [row['title'] for row in top] == ['воск бровей']


@pytest.mark.asyncio
async def test_extra_services_are_the_sum_of_the_flagged_groups_only(async_session):
    await _seed(
        async_session,
        groups=[kpi_group(1, 'wax_qty'), kpi_group(2, 'camouflage_qty', counts_as_extra=False)],
        members=[group_member(1, 10, 1), group_member(1, 11, 2), group_member(1, 12, None)],
    )

    branch, staff = await _facts(async_session)
    summary = await fetch_summary(async_session, START, END, company_id=1)
    top = await fetch_top_services(async_session, START, END, company_id=1, only_extra=True)
    revenue_by_staff = await dashboard_service._extra_service_revenue_by_staff(async_session, START, END, [1])

    assert branch['wax_qty'] == 2.0
    assert branch['camouflage_qty'] == 2.0  # a KPI of its own, though not an extra service
    assert branch['extra_services_qty'] == 2.0
    assert staff[1]['extra_services_qty'] == 2.0
    assert summary['revenue']['extra_service_count'] == 2.0
    assert summary['revenue']['extra_service_revenue'] == 100.0
    assert [row['title'] for row in top] == ['Стрижка']
    assert revenue_by_staff == {1: 100.0}


@pytest.mark.asyncio
async def test_an_administrator_is_credited_only_with_the_flagged_groups(async_session):
    await _seed(
        async_session,
        groups=[kpi_group(1, 'wax_qty'), kpi_group(2, 'camouflage_qty', counts_as_extra=False)],
        members=[group_member(1, 10, 1), group_member(1, 11, 2)],
    )

    branch, staff = await _facts(async_session)

    assert staff[2]['extra_services_qty'] == 2.0
    assert staff[2]['extra_services_qty'] == branch['extra_services_qty']
    assert 'wax_qty' not in staff[2]


@pytest.mark.asyncio
async def test_a_branch_taken_over_by_another_tenant_keeps_none_of_the_old_groups_numbers(async_session):
    # The new tenant never made these groups: its first numbers come from services it reviews itself.
    await _seed(
        async_session,
        groups=[kpi_group(1, 'wax_qty'), kpi_group(2, 'wax_qty', tenant_id=2)],
        members=[group_member(1, 10, 1), group_member(2, 10, 2)],
    )
    async_session.add_all([
        PortalBranch(portal_account_id=1, company_id=1),
        PortalBranch(portal_account_id=1, company_id=2),
        group_plan_pct(1, 1, 0.1, START, END),
        group_plan_pct(2, 1, 0.1, START, END),
    ])
    await async_session.flush()
    branch = (await async_session.execute(select(PortalBranch).where(PortalBranch.company_id == 1))).scalar_one()

    assert await reassign_branch_from_admin_only_tenant(async_session, branch, 2)
    await async_session.commit()
    async_session.info.clear()
    facts, _ = await _facts(async_session)
    summary = await fetch_summary(async_session, START, END, company_id=1)
    top = await fetch_top_services(async_session, START, END, company_id=1, only_extra=True)
    memberships = (await async_session.execute(select(KpiGroupService.company_id))).scalars().all()
    pcts = (await async_session.execute(select(PlanBranchGroupSetting.company_id))).scalars().all()

    assert facts['extra_services_qty'] == 0.0
    assert summary['revenue']['extra_service_count'] == 0.0
    assert top == []
    assert memberships == [2] and pcts == [2]  # only the branch that stayed keeps its rows
