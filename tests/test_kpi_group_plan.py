"""The plan side of KPI groups: the metric catalog, group percents, and the extras plan derived on read."""

from datetime import date, datetime

import pytest
from sqlalchemy import select

import dashboard_service
import kpi_groups
from dashboard_service import fetch_plan_fact
from plan_settings import fetch_plan_settings, save_plan_settings
from kpi_helpers import group_member, group_plan_pct, kpi_group
from models import (
    KPI_HISTORY_START,
    KPI_OPEN_END,
    Appointment,
    Company,
    Group,
    PlanBranchGroupSetting,
    PlanBranchSetting,
    PlanMetric,
    PlanStaffInput,
    Staff,
    Transaction,
)
from plan_history_helpers import archive_group_from, set_group_stretches

START, END = date(2025, 1, 1), date(2025, 1, 31)
MONTH = '2025-01'
# Group 1 and 2 count as extra services, group 3 does not; group 4 belongs to another tenant.
WAX, BEARD, BROWS = 'wax_qty', 'kpi_2', 'kpi_3'


async def _seed(db, *, with_facts=True):
    db.add_all([
        Group(id=1, title='G'),
        Company(id=1, title='One', group_id=1, portal_account_id=1),
        Company(id=2, title='Two', group_id=1, portal_account_id=1),
        Company(id=3, title='Other tenant', group_id=1, portal_account_id=2),
        Staff(id=10, name='Barber 1', position='Барбер', company_id=1),
        Staff(id=11, name='Barber 2', position='Барбер', company_id=2),
        Staff(id=20, name='Admin', position='Администратор', company_id=1),
        kpi_group(1, WAX, title='Воск'),
        kpi_group(2, BEARD, title='Борода'),
        kpi_group(3, BROWS, title='Брови', counts_as_extra=False),
        kpi_group(4, 'kpi_4', title='Чужая', tenant_id=2),
    ])
    await db.flush()
    if with_facts:
        for company_id, staff_id, appointment_id in ((1, 10, 1), (2, 11, 2)):
            db.add(Appointment(
                id=appointment_id, company_id=company_id, staff_id=staff_id, date=date(2025, 1, 10),
                datetime=datetime(2025, 1, 10, 12), attendance=1,
            ))
            await db.flush()
            for service_id, qty in ((10, 2), (11, 3), (12, 4)):
                db.add(Transaction(
                    appointment_id=appointment_id, company_id=company_id, service_id=service_id,
                    service_title='x', amount=qty,
                ))
            db.add_all([group_member(company_id, 10, 1), group_member(company_id, 11, 2),
                        group_member(company_id, 12, 3)])
    await db.commit()


def _branch(company_id, **pcts):
    return {'company_id': company_id, 'group_pcts': pcts}


def _staff_row(company_id, staff_id, category='barber', **values):
    return {'company_id': company_id, 'staff_id': staff_id, 'staff_category': category, **values}


async def _save(db, branches, staff, month=MONTH, **kwargs):
    return await save_plan_settings(
        db, month, branches, staff, actor_user_id=None, portal_account_id=None, **kwargs
    )


def _cells(group):
    return {cell['code']: cell for cell in group['metrics']}


async def _plan_fact(db, start=START, end=END, **kwargs):
    db.info.clear()
    return await fetch_plan_fact(db, start, end, **kwargs)


async def _save_standard_plan(db):
    return await _save(
        db,
        [_branch(1, **{'1': 10, '2': 20, '3': 50}), _branch(2, **{'2': 10})],
        [
            _staff_row(1, 10, clients=100, avg_check_total=1000),
            _staff_row(2, 11, clients=50, avg_check_total=1000),
            _staff_row(1, 20, 'administrator', clients=90, extra_services_qty=7, extra_services_pct=9),
        ],
    )


@pytest.mark.asyncio
async def test_a_new_group_is_a_column_everywhere_the_four_used_to_be(async_session):
    await _seed(async_session)
    await _save_standard_plan(async_session)

    data = await _plan_fact(async_session, company_id=1)

    codes = [metric['code'] for metric in data['metrics']]
    assert codes[codes.index('clients') + 1:codes.index('cosmo_qty')] == [WAX, BEARD, BROWS]
    assert {metric['code']: metric.get('kpi_group') for metric in data['metrics']}[BEARD] is True
    assert 'kpi_group' not in next(metric for metric in data['metrics'] if metric['code'] == 'clients')
    assert next(m for m in data['metrics'] if m['code'] == BEARD)['label'] == 'Борода, шт'
    assert [m['code'] for m in data['metric_sets']['barber'] if m.get('kpi_group')] == [WAX, BEARD, BROWS]
    assert [m['code'] for m in data['metric_sets']['branch'] if m.get('kpi_group')] == [WAX, BEARD, BROWS]
    # Administrators have no group columns.
    assert not [m for m in data['metric_sets']['administrator'] if m['code'] in (WAX, BEARD, BROWS)]
    branch = _cells(data['parent_group'])
    barber = _cells(next(group for group in data['groups'] if group['staff_id'] == 10))
    admin = _cells(next(group for group in data['groups'] if group['staff_id'] == 20))
    assert (branch[BEARD]['plan'], branch[BEARD]['fact']) == (20.0, 3.0)
    assert (barber[BEARD]['plan'], barber[BEARD]['fact']) == (20.0, 3.0)
    assert (barber[WAX]['plan'], barber[BROWS]['plan']) == (10.0, 50.0)
    assert BEARD not in admin
    assert admin['extra_services_qty']['plan'] == 7.0  # the manual plan of an administrator is kept
    tile = {row['code']: row for row in data['goods_kpi_execution']}
    assert [(code, tile[code]['label']) for code in tile] == [
        (WAX, 'Воск, шт'), (BEARD, 'Борода, шт'), (BROWS, 'Брови, шт'),
    ]
    assert (tile[BEARD]['plan'], tile[BEARD]['fact']) == (20.0, 3.0)
    assert data['plan_rules'] == {WAX: 10.0, BEARD: 20.0, BROWS: 50.0}


@pytest.mark.asyncio
async def test_network_totals_sum_the_group_codes_of_the_branches(async_session):
    await _seed(async_session)
    await _save_standard_plan(async_session)

    data = await _plan_fact(async_session)

    network = _cells(next(group for group in data['groups'] if group['scope'] == 'network'))
    assert (network[BEARD]['plan'], network[BEARD]['fact']) == (20.0 + 5.0, 6.0)
    assert (network[BROWS]['plan'], network[BROWS]['fact']) == (50.0, 8.0)


@pytest.mark.asyncio
async def test_the_extras_plan_is_the_sum_of_the_plans_of_the_groups_counting_as_extra(async_session):
    await _seed(async_session)
    await _save_standard_plan(async_session)

    data = await _plan_fact(async_session, company_id=1)

    barber = _cells(next(group for group in data['groups'] if group['staff_id'] == 10))
    branch = _cells(data['parent_group'])
    # Wax 10 + beard 20; the 50 of the group that does not count as extra stays out of plan and fact alike.
    for cells in (barber, branch):
        assert cells['extra_services_qty']['plan'] == 30.0
        assert cells['extra_services_qty']['fact'] == 5.0
        assert cells['extra_services_pct']['plan'] == 30.0


@pytest.mark.asyncio
async def test_the_extras_plan_follows_the_flag_of_its_own_month_whatever_was_stored(async_session):
    await _seed(async_session)
    await _save_standard_plan(async_session)
    await _save(
        async_session, [_branch(1, **{'1': 10, '2': 20, '3': 50}), _branch(2, **{'2': 10})],
        [_staff_row(1, 10, clients=100, avg_check_total=1000), _staff_row(2, 11, clients=50, avg_check_total=1000)],
        month='2024-12',
    )
    # A stored extras plan that disagrees is not read.
    stored = await async_session.scalar(select(PlanMetric).where(
        PlanMetric.company_id == 1, PlanMetric.staff_id.is_(None), PlanMetric.metric_code == 'extra_services_qty',
        PlanMetric.period_start == START,
    ))
    stored.value = 999
    await async_session.commit()
    # Brows count as extra from January on; December was planned and is read with its own flag.
    await set_group_stretches(async_session, 3, [
        (KPI_HISTORY_START, START, False, True),
        (START, KPI_OPEN_END, True, True),
    ])

    january = await _plan_fact(async_session, company_id=1)
    december = await _plan_fact(async_session, date(2024, 12, 1), date(2024, 12, 31), company_id=1)

    assert _cells(january['parent_group'])['extra_services_qty']['plan'] == 80.0
    assert _cells(january['parent_group'])['extra_services_qty']['fact'] == 9.0
    assert _cells(december['parent_group'])['extra_services_qty']['plan'] == 30.0


@pytest.mark.asyncio
async def test_archiving_a_group_removes_its_column_plan_and_fact_but_keeps_its_percent(async_session):
    await _seed(async_session)
    await _save_standard_plan(async_session)
    await archive_group_from(async_session, 2, START)

    data = await _plan_fact(async_session, company_id=1)

    assert BEARD not in [metric['code'] for metric in data['metrics']]
    assert BEARD not in _cells(data['parent_group'])
    assert BEARD not in {row['code'] for row in data['goods_kpi_execution']}
    assert BEARD not in data['plan_rules']
    assert _cells(data['parent_group'])['extra_services_qty']['plan'] == 10.0
    assert _cells(data['parent_group'])['extra_services_qty']['fact'] == 2.0

    # A save while archived keeps the archived percent, and the group returns whole once restored.
    settings = await fetch_plan_settings(async_session, MONTH, allowed_company_ids=[1, 2], force_allowed=True)
    assert [g['id'] for g in settings['groups']] == [1, 3]
    await _save(
        async_session,
        [_branch(1, **{'1': 10, '3': 50}), _branch(2)],
        [_staff_row(1, 10, clients=100, avg_check_total=1000), _staff_row(2, 11, clients=50, avg_check_total=1000)],
    )
    kept = {
        (row.company_id, row.group_id): row.pct
        for row in (await async_session.execute(select(PlanBranchGroupSetting))).scalars()
    }
    assert kept[(1, 2)] == pytest.approx(0.2)
    await set_group_stretches(async_session, 2, [(KPI_HISTORY_START, KPI_OPEN_END, True, True)])
    restored = await _plan_fact(async_session, company_id=1)
    assert _cells(restored['parent_group'])[BEARD]['plan'] == 20.0
    assert _cells(restored['parent_group'])['extra_services_qty']['plan'] == 30.0


@pytest.mark.asyncio
async def test_group_percents_are_saved_loaded_and_copied(async_session):
    await _seed(async_session)
    saved = await _save_standard_plan(async_session)

    assert saved['branches'][0]['group_pcts'] == {'1': 10.0, '2': 20.0, '3': 50.0}
    assert saved['branches'][1]['group_pcts'] == {'1': None, '2': 10.0, '3': None}
    assert all('wax_pct' not in row for row in saved['branches'])
    preview = {cell['code']: cell for cell in saved['branches'][0]['preview']}
    assert preview[BEARD]['value'] == 20.0 and preview[BEARD]['kpi_group'] is True
    assert preview['extra_services_qty']['value'] == 30.0

    copied = await fetch_plan_settings(async_session, '2025-02', copy_from=MONTH)

    assert copied['branches'][0]['group_pcts'] == {'1': 10.0, '2': 20.0, '3': 50.0}
    rows = (await async_session.execute(select(PlanBranchGroupSetting))).scalars().all()
    assert len(rows) == 4 and {row.period_start for row in rows} == {START}

    # Clearing a percent (an explicit null) deletes its row; the other months are not touched.
    await _save(
        async_session, [_branch(1, **{'1': 10, '2': None, '3': None}), _branch(2, **{'2': None})],
        [_staff_row(1, 10, clients=100, avg_check_total=1000)],
    )
    assert {(row.company_id, row.group_id) for row in (await async_session.execute(
        select(PlanBranchGroupSetting))).scalars()} == {(1, 1)}


@pytest.mark.asyncio
async def test_a_group_that_is_unknown_archived_or_of_another_tenant_is_refused(async_session):
    await _seed(async_session)
    await archive_group_from(async_session, 3, START)

    for key in ('999', '4', '3', 'wax'):
        with pytest.raises(ValueError, match='KPI group|group id'):
            await _save(async_session, [_branch(1, **{key: 10})], [])
    assert (await async_session.execute(select(PlanBranchSetting))).scalars().all() == []
    assert (await async_session.execute(select(PlanBranchGroupSetting))).scalars().all() == []


@pytest.mark.asyncio
async def test_empty_cells_of_gone_groups_do_not_block_the_save(async_session):
    await _seed(async_session)
    await _save(async_session, [_branch(1, **{'3': 50})], [_staff_row(1, 10, clients=100, avg_check_total=1000)])
    await archive_group_from(async_session, 3, START)

    await _save(
        async_session, [_branch(1, **{'1': 10, '3': None, '999': None})],
        [_staff_row(1, 10, clients=100, avg_check_total=1000)],
    )

    saved = {(row.group_id, row.pct) for row in (await async_session.execute(select(PlanBranchGroupSetting))).scalars()}
    assert saved == {(1, 0.1), (3, 0.5)}  # the archived group keeps its percent for a restore


@pytest.mark.asyncio
async def test_the_save_endpoint_rejects_retired_percent_fields_and_foreign_groups(async_session, client):

    await _seed(async_session)

    retired = await client.post(
        '/dashboard/plan/settings', json={'month': MONTH, 'branches': [{'company_id': 1, 'wax_pct': 10}],
                                         'staff': []})
    foreign = await client.post(
        '/dashboard/plan/settings', json={'month': MONTH,
                                         'branches': [{'company_id': 1, 'group_pcts': {'4': 10}}],
                                         'staff': []})
    fine = await client.post(
        '/dashboard/plan/settings', json={'month': MONTH,
                                         'branches': [{'company_id': 1, 'group_pcts': {'2': 10}}],
                                         'staff': []})

    assert retired.status_code == 422
    assert foreign.status_code == 400
    assert foreign.json()['detail'] == kpi_groups.PLAN_KPI_GROUP_GONE_DETAIL.format(group_id=4, company_id=1)
    assert fine.status_code == 200 and fine.json()['data']['branches'][0]['group_pcts']['2'] == 10.0


@pytest.mark.asyncio
async def test_a_group_without_a_percent_has_no_plan_and_stored_plan_rows_of_archived_groups_are_ignored(
    async_session,
):
    await _seed(async_session, with_facts=False)
    async_session.add_all([
        group_plan_pct(1, 3, 0.5, START, END),
        PlanStaffInput(period_start=START, period_end=END, company_id=1, staff_id=10, staff_category='barber',
                       clients=10, avg_check_total=100, updated_at=datetime(2025, 1, 1)),
        PlanMetric(period_start=START, period_end=END, company_id=1, staff_id=10, staff_category='barber',
                   metric_code='kpi_9', value=77, source=dashboard_service.PLAN_SETTINGS_SOURCE,
                   updated_at=datetime(2025, 1, 1)),
    ])
    await async_session.commit()

    data = await _plan_fact(async_session, company_id=1)

    barber = _cells(next(group for group in data['groups'] if group['staff_id'] == 10))
    assert (barber[WAX]['plan'], barber[BROWS]['plan']) == (None, 5.0)
    assert 'kpi_9' not in barber
    # The only planned group does not count as extra: no group of extras has a plan, so extras have none.
    assert barber['extra_services_qty']['plan'] is None


@pytest.mark.asyncio
async def test_groups_without_a_percent_have_no_plan_for_barbers_and_branch_alike(async_session):
    await _seed(async_session)
    await _save(
        async_session,
        [_branch(1, **{'2': 20, '3': 50})],
        [_staff_row(1, 10, clients=100, avg_check_total=1000)],
    )

    data = await _plan_fact(async_session, company_id=1)

    for cells in (_cells(next(group for group in data['groups'] if group['staff_id'] == 10)),
                  _cells(data['parent_group'])):
        assert cells[WAX]['plan'] is None
        assert cells[BEARD]['plan'] == 20.0
        # Only the group with a plan adds to the extras plan.
        assert cells['extra_services_qty']['plan'] == 20.0


@pytest.mark.asyncio
async def test_no_percent_on_any_extra_group_leaves_the_extras_plan_empty_at_save_time_too(async_session):
    await _seed(async_session)
    await _save(
        async_session,
        [_branch(1, **{'3': 50})],
        [_staff_row(1, 10, clients=100, avg_check_total=1000)],
    )

    plan = await fetch_plan_settings(async_session, MONTH, allowed_company_ids=[1, 2])

    barber = next(row for row in plan['staff'] if row['staff_id'] == 10)
    codes = {cell['code'] for cell in barber['preview']}
    assert BROWS in codes
    assert not codes & {WAX, BEARD, 'extra_services_qty', 'extra_services_pct'}


@pytest.mark.asyncio
async def test_a_save_from_a_stale_editor_keeps_the_percents_of_groups_it_never_listed(async_session):
    await _seed(async_session)
    staff = [_staff_row(1, 10, clients=100, avg_check_total=1000)]
    await _save(async_session, [_branch(1, **{'1': 10, '2': 20})], staff)

    # The editor was loaded before group 2 existed: it lists only group 1 (changed) and group 3 (cleared).
    await _save(async_session, [_branch(1, **{'1': 15, '3': None})], staff)

    saved = {(row.group_id, row.pct) for row in (await async_session.execute(select(PlanBranchGroupSetting))).scalars()}
    assert saved == {(1, 0.15), (2, 0.2)}
    data = await _plan_fact(async_session, company_id=1)
    assert _cells(data['parent_group'])[BEARD]['plan'] == 20.0

    # A group listed with null is cleared.
    await _save(async_session, [_branch(1, **{'1': 15, '2': None})], staff)
    saved = {(row.group_id, row.pct) for row in (await async_session.execute(select(PlanBranchGroupSetting))).scalars()}
    assert saved == {(1, 0.15)}
