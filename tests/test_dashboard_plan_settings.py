"""Dashboard JSON API: saving and reading plan settings, derived extra-service plans, the administrator OPZ plan."""

from datetime import date, datetime, time

import pytest
from sqlalchemy import select

import dashboard_service
import plan_settings
from dashboard_service import fetch_plan_fact
from kpi_helpers import four_groups, group_plan_pct
from models import (
    Company,
    Group,
    PlanBranchGroupSetting,
    PlanBranchSetting,
    PlanMetric,
    PlanStaffInput,
    Staff,
    StaffSchedule,
)


@pytest.mark.asyncio
async def test_plan_settings_empty_month_lists_branches_and_staff(async_session, client):
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1, portal_account_id=1))
    async_session.add_all(four_groups())
    async_session.add(Staff(id=10, name='Barber', position='Барбер', company_id=1, fired=0, user_id=100))
    async_session.add(Staff(id=20, name='Admin', position='Администратор', company_id=1, fired=0, user_id=200))
    await async_session.commit()

    response = await client.get('/dashboard/plan/settings', params={'month': '2025-05'})

    assert response.status_code == 200
    data = response.json()['data']
    assert data['period'] == {'start': '2025-05-01', 'end': '2025-05-31'}
    assert data['last_saved_at'] is None
    assert [(group['id'], group['code'], group['title'], group['counts_as_extra']) for group in data['groups']] == [
        (1, 'wax_qty', 'Воск', True), (2, 'camouflage_qty', 'Камуфляж', True),
        (3, 'face_care_qty', 'Уход лицо', True), (4, 'head_care_qty', 'Уход голова', True),
    ]
    assert [(row['company_id'], row['group_pcts']) for row in data['branches']] == [
        (1, {'1': None, '2': None, '3': None, '4': None}),
    ]
    assert all('wax_pct' not in row for row in data['branches'])
    assert [(row['staff_id'], row['staff_category'], row['clients']) for row in data['staff']] == [
        (20, 'administrator', None),
        (10, 'barber', None),
    ]


@pytest.mark.asyncio
async def test_plan_settings_last_saved_at_is_scoped_to_allowed_branches(async_session):
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Allowed', group_id=1),
        Company(id=2, title='Foreign', group_id=1),
        Staff(id=10, name='Allowed staff', position='Барбер', company_id=1),
        Staff(id=20, name='Foreign staff', position='Барбер', company_id=2),
        PlanBranchSetting(
            period_start=date(2025, 5, 1),
            period_end=date(2025, 5, 31),
            company_id=1,
            cosmo_pct=0.1,
            updated_at=datetime(2025, 5, 2),
        ),
        PlanBranchSetting(
            period_start=date(2025, 5, 1),
            period_end=date(2025, 5, 31),
            company_id=2,
            cosmo_pct=0.2,
            updated_at=datetime(2025, 5, 20),
        ),
        PlanStaffInput(
            period_start=date(2025, 5, 1),
            period_end=date(2025, 5, 31),
            company_id=2,
            staff_id=20,
            staff_category='barber',
            clients=50,
            updated_at=datetime(2025, 5, 25),
        ),
    ])
    await async_session.commit()

    data = await plan_settings.fetch_plan_settings(
        async_session,
        '2025-05',
        allowed_company_ids=[1],
        force_allowed=True,
    )

    assert data['last_saved_at'] == '2025-05-02T00:00:00'
    assert [row['company_id'] for row in data['branches']] == [1]
    assert [row['staff_id'] for row in data['staff']] == [10]


@pytest.mark.asyncio
async def test_plan_settings_copy_from_month_does_not_write(async_session, client):
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1, portal_account_id=1))
    async_session.add_all(four_groups())
    async_session.add(Staff(id=10, name='Barber', position='Барбер', company_id=1, fired=0, user_id=100))
    await async_session.commit()

    save_response = await client.post(
        '/dashboard/plan/settings',
        json={
            'month': '2025-05',
            'branches': [{'company_id': 1, 'group_pcts': {'1': '20'}, 'cosmo_price': 2000}],
            'staff': [{
                'company_id': 1,
                'staff_id': 10,
                'staff_category': 'barber',
                'clients': 100,
                'avg_check_total': 3000,
            }],
        },
    )
    copy_response = await client.get(
        '/dashboard/plan/settings',
        params={'month': '2025-06', 'copy_from': '2025-05'},
    )

    assert save_response.status_code == 200
    assert copy_response.status_code == 200
    data = copy_response.json()['data']
    assert data['month'] == '2025-06'
    assert data['copy_from'] == '2025-05'
    assert data['last_saved_at'] is None
    assert data['branches'][0]['group_pcts'] == {'1': 20.0, '2': None, '3': None, '4': None}
    assert data['staff'][0]['clients'] == 100.0

    june_branch_settings = (
        await async_session.execute(
            select(PlanBranchSetting).where(PlanBranchSetting.period_start == date(2025, 6, 1))
        )
    ).scalars().all()
    assert (
        await async_session.execute(
            select(PlanBranchGroupSetting).where(PlanBranchGroupSetting.period_start == date(2025, 6, 1))
        )
    ).scalars().all() == []
    june_staff_inputs = (
        await async_session.execute(
            select(PlanStaffInput).where(PlanStaffInput.period_start == date(2025, 6, 1))
        )
    ).scalars().all()
    assert june_branch_settings == []
    assert june_staff_inputs == []


@pytest.mark.asyncio
async def test_plan_settings_copy_excludes_fired_staff_and_recalculates(async_session, client):
    august_start = date(2025, 8, 1)
    august_end = date(2025, 8, 31)
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Salon', group_id=1, portal_account_id=1),
        *four_groups(),
        group_plan_pct(1, 1, 0.2, august_start, august_end),
        Staff(id=10, name='Active barber', position='Барбер', company_id=1, fired=0),
        Staff(id=20, name='Former admin', position='Администратор', company_id=1, fired=1),
        PlanBranchSetting(
            period_start=august_start,
            period_end=august_end,
            company_id=1,
            cosmo_pct=0.2,
            updated_at=datetime(2025, 8, 1),
        ),
        PlanStaffInput(
            period_start=august_start,
            period_end=august_end,
            company_id=1,
            staff_id=10,
            staff_category='barber',
            clients=100,
            avg_check_total=3000,
            updated_at=datetime(2025, 8, 1),
        ),
        PlanStaffInput(
            period_start=august_start,
            period_end=august_end,
            company_id=1,
            staff_id=20,
            staff_category='administrator',
            reviews_qty=12,
            updated_at=datetime(2025, 8, 1),
        ),
        PlanStaffInput(
            period_start=date(2025, 9, 1),
            period_end=date(2025, 9, 30),
            company_id=1,
            staff_id=20,
            staff_category='administrator',
            reviews_qty=50,
            updated_at=datetime(2025, 9, 1),
        ),
        PlanMetric(
            period_start=date(2025, 9, 1),
            period_end=date(2025, 9, 30),
            company_id=1,
            staff_id=20,
            staff_category='administrator',
            metric_code='reviews_qty',
            value=50,
            source='legacy_sheet',
            updated_at=datetime(2025, 9, 1),
        ),
        PlanMetric(
            period_start=date(2025, 9, 1),
            period_end=date(2025, 9, 30),
            company_id=1,
            staff_id=None,
            metric_code='reviews_qty',
            value=50,
            source='legacy_sheet',
            updated_at=datetime(2025, 9, 1),
        ),
        PlanMetric(
            period_start=date(2025, 9, 1),
            period_end=date(2025, 9, 30),
            company_id=1,
            staff_id=10,
            staff_category='barber',
            metric_code='clients',
            value=999,
            source='legacy_sheet',
            updated_at=datetime(2025, 9, 1),
        ),
        PlanMetric(
            period_start=date(2025, 9, 1),
            period_end=date(2025, 9, 30),
            company_id=1,
            staff_id=None,
            metric_code='clients',
            value=999,
            source='legacy_sheet',
            updated_at=datetime(2025, 9, 1),
        ),
    ])
    await async_session.commit()

    copy_response = await client.get(
        '/dashboard/plan/settings',
        params={'month': '2025-09', 'copy_from': '2025-08'},
    )
    copied = copy_response.json()['data']
    save_response = await client.post(
        '/dashboard/plan/settings',
        json={
            'month': copied['month'],
            'copy_from': copied['copy_from'],
            'branches': copied['branches'],
            'staff': copied['staff'],
        },
    )

    assert copy_response.status_code == 200
    assert [row['staff_id'] for row in copied['staff']] == [10]
    preview = {cell['code']: cell['value'] for cell in copied['branches'][0]['preview']}
    assert preview['clients'] == 100
    assert preview['revenue'] == 300000.0
    assert preview['wax_qty'] == 20
    assert next(cell for cell in copied['branches'][0]['preview'] if cell['code'] == 'wax_qty')['kpi_group'] is True
    assert 'kpi_group' not in next(cell for cell in copied['branches'][0]['preview'] if cell['code'] == 'clients')
    assert 'reviews_qty' not in preview
    assert save_response.status_code == 200

    september_staff_ids = (
        await async_session.execute(
            select(PlanStaffInput.staff_id).where(
                PlanStaffInput.period_start == date(2025, 9, 1),
            )
        )
    ).scalars().all()
    assert september_staff_ids == [10]
    september_metrics = (
        await async_session.execute(
            select(PlanMetric.staff_id, PlanMetric.metric_code, PlanMetric.value).where(
                PlanMetric.period_start == date(2025, 9, 1),
                PlanMetric.metric_code.in_({'clients', 'reviews_qty'}),
            )
        )
    ).all()
    assert {
        (row.staff_id, row.metric_code): row.value
        for row in september_metrics
    } == {
        (None, 'clients'): 100.0,
        (10, 'clients'): 100.0,
    }


@pytest.mark.asyncio
async def test_plan_settings_save_generates_historical_plan_metrics(async_session, client):
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1, portal_account_id=1))
    async_session.add_all(four_groups())
    async_session.add(Staff(id=10, name='Barber', position='Барбер', company_id=1, fired=0, user_id=100))
    async_session.add(Staff(id=20, name='Admin', position='Администратор', company_id=1, fired=0, user_id=200))
    await async_session.commit()

    def settings_payload(month, wax_pct, reviews_qty):
        return {
            'month': month,
            'branches': [{
                'company_id': 1,
                'group_pcts': {'1': wax_pct, '4': 10, '3': 5, '2': 5},
                'cosmo_pct': 10,
                'opz_pct': 25,
                'cosmo_price': 2000,
            }],
            'staff': [
                {
                    'company_id': 1,
                    'staff_id': 10,
                    'staff_category': 'barber',
                    'clients': 100,
                    'avg_check_total': 3000,
                },
                {
                    'company_id': 1,
                    'staff_id': 20,
                    'staff_category': 'administrator',
                    'clients': 90,
                    'reviews_qty': reviews_qty,
                    'cosmo_qty': 4,
                    'extra_services_qty': 12,
                    'extra_services_pct': 35,
                },
            ],
        }

    may_save = await client.post('/dashboard/plan/settings', json=settings_payload('2025-05', '20', 12))
    june_save = await client.post('/dashboard/plan/settings', json=settings_payload('2025-06', 30, 20))
    may_plan = await client.get(
        '/dashboard/widget/plan_fact',
        params={'start_date': '2025-05-10', 'end_date': '2025-05-20', 'company_id': 1},
    )
    june_plan = await client.get(
        '/dashboard/widget/plan_fact',
        params={'start_date': '2025-06-01', 'end_date': '2025-06-15', 'company_id': 1},
    )
    june_resave = await client.post('/dashboard/plan/settings', json=settings_payload('2025-06', 40, 25))
    june_plan_after_resave = await client.get(
        '/dashboard/widget/plan_fact',
        params={'start_date': '2025-06-01', 'end_date': '2025-06-15', 'company_id': 1},
    )
    may_plan_after_resave = await client.get(
        '/dashboard/widget/plan_fact',
        params={'start_date': '2025-05-10', 'end_date': '2025-05-20', 'company_id': 1},
    )

    assert may_save.status_code == 200
    assert june_save.status_code == 200
    assert june_resave.status_code == 200

    may_data = may_plan.json()['data']
    assert may_data['plan_period'] == {'start': '2025-05-01', 'end': '2025-05-31'}
    may_parent_cells = {cell['code']: cell for cell in may_data['parent_group']['metrics']}
    assert may_parent_cells['clients']['plan'] == 100.0
    assert may_parent_cells['wax_qty']['plan'] == 20.0
    assert may_parent_cells['extra_services_qty']['plan'] == 40.0
    assert may_parent_cells['extra_services_pct']['plan'] == 40.0
    assert may_parent_cells['reviews_qty']['plan'] == 12.0
    assert may_parent_cells['cosmo_qty']['plan'] == 10.0

    may_admin = next(group for group in may_data['groups'] if group['category'] == 'administrator')
    may_admin_cells = {cell['code']: cell for cell in may_admin['metrics']}
    assert may_admin_cells['clients']['plan'] == 90.0
    assert may_admin_cells['reviews_qty']['plan'] == 12.0
    assert may_admin_cells['cosmo_qty']['plan'] == 4.0
    assert may_admin_cells['extra_services_qty']['plan'] == 12.0
    assert may_admin_cells['extra_services_pct']['plan'] == 35.0

    june_cells = {cell['code']: cell for cell in june_plan.json()['data']['parent_group']['metrics']}
    assert june_cells['wax_qty']['plan'] == 30.0
    assert june_cells['reviews_qty']['plan'] == 20.0

    june_after_cells = {
        cell['code']: cell
        for cell in june_plan_after_resave.json()['data']['parent_group']['metrics']
    }
    assert june_after_cells['wax_qty']['plan'] == 40.0
    assert june_after_cells['reviews_qty']['plan'] == 25.0

    may_after_cells = {
        cell['code']: cell
        for cell in may_plan_after_resave.json()['data']['parent_group']['metrics']
    }
    assert may_after_cells['wax_qty']['plan'] == 20.0
    assert may_after_cells['reviews_qty']['plan'] == 12.0


@pytest.mark.asyncio
async def test_plan_settings_preserve_period_plan_for_fired_administrator(async_session):
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Salon', group_id=1),
        Staff(id=20, name='Former admin', position='Администратор', company_id=1, fired=1),
        PlanMetric(
            period_start=date(2025, 5, 1),
            period_end=date(2025, 5, 31),
            company_id=1,
            staff_id=20,
            staff_category='administrator',
            metric_code='extra_services_qty',
            value=12,
            source=dashboard_service.PLAN_SETTINGS_SOURCE,
            updated_at=datetime(2025, 5, 1),
        ),
        PlanMetric(
            period_start=date(2025, 5, 1),
            period_end=date(2025, 5, 31),
            company_id=1,
            staff_id=20,
            staff_category='administrator',
            metric_code='extra_services_pct',
            value=35,
            source='legacy_sheet',
            updated_at=datetime(2025, 5, 1),
        ),
        *[
            PlanMetric(
                period_start=date(2025, 5, 1),
                period_end=date(2025, 5, 31),
                company_id=1,
                staff_id=staff_id,
                staff_category='administrator' if staff_id is not None else None,
                metric_code=metric_code,
                value=value,
                source='google_sheet',
                updated_at=datetime(2025, 5, 1),
            )
            for staff_id in (None, 20)
            for metric_code, value in (
                ('revenue', 1001),
                ('wax_qty', 2),
                ('camouflage_qty', 3),
                ('face_care_qty', 4),
                ('head_care_qty', 5),
                ('cosmo_qty', 6),
                ('cosmo_sum', 600),
                ('opz_qty', 7),
            )
        ],
    ])
    await async_session.commit()

    settings = await plan_settings.fetch_plan_settings(async_session, '2025-05')
    former = next(row for row in settings['staff'] if row['staff_id'] == 20)
    assert former['is_active'] is False
    assert former['extra_services_qty'] == 12.0

    await plan_settings.save_plan_settings(
        async_session,
        '2025-05',
        [{'company_id': 1}],
        [],
        actor_user_id=None,
        portal_account_id=None,
    )

    preserved_input = await async_session.scalar(
        select(PlanStaffInput).where(
            PlanStaffInput.period_start == date(2025, 5, 1),
            PlanStaffInput.staff_id == 20,
        )
    )
    preserved_metric = await async_session.scalar(
        select(PlanMetric).where(
            PlanMetric.period_start == date(2025, 5, 1),
            PlanMetric.staff_id == 20,
            PlanMetric.metric_code == 'extra_services_qty',
        )
    )
    assert preserved_input.extra_services_qty == 12.0
    assert preserved_metric.value == 12.0
    legacy_rows = (
        await async_session.execute(
            select(PlanMetric).where(
                PlanMetric.period_start == date(2025, 5, 1),
                PlanMetric.metric_code.in_({
                    'revenue',
                    'wax_qty',
                    'camouflage_qty',
                    'face_care_qty',
                    'head_care_qty',
                    'cosmo_qty',
                    'cosmo_sum',
                    'opz_qty',
                }),
            )
        )
    ).scalars().all()
    preserved_by_scope = {
        (row.staff_id, row.metric_code): row.value
        for row in legacy_rows
    }
    assert len(preserved_by_scope) == 16
    assert preserved_by_scope[(None, 'revenue')] == 1001.0
    assert preserved_by_scope[(20, 'opz_qty')] == 7.0
    assert preserved_by_scope[(20, 'cosmo_sum')] == 600.0


@pytest.mark.asyncio
async def test_plan_settings_percent_api_uses_one_to_hundred(async_session, client):
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1, portal_account_id=1))
    async_session.add_all(four_groups())
    await async_session.commit()

    def payload(value):
        return {
            'month': '2025-05',
            'branches': [{'company_id': 1, 'group_pcts': {'1': value}}],
            'staff': [],
        }

    zero = await client.post('/dashboard/plan/settings', json=payload(0))
    too_large = await client.post('/dashboard/plan/settings', json=payload(101))
    saved = await client.post('/dashboard/plan/settings', json=payload(7.5))

    assert zero.status_code == 400
    assert too_large.status_code == 400
    assert saved.status_code == 200
    assert saved.json()['data']['branches'][0]['group_pcts']['1'] == 7.5

    stored = await async_session.scalar(
        select(PlanBranchGroupSetting).where(
            PlanBranchGroupSetting.period_start == date(2025, 5, 1),
            PlanBranchGroupSetting.company_id == 1,
            PlanBranchGroupSetting.group_id == 1,
        )
    )
    assert stored.pct == pytest.approx(0.075)


@pytest.mark.asyncio
async def test_admin_extra_service_plans_are_independent_and_allow_zero_percent(async_session, client):
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Salon', group_id=1),
        Staff(id=20, name='Admin', position='Администратор', company_id=1, fired=0),
    ])
    await async_session.commit()

    def payload(percent):
        return {
            'month': '2025-05',
            'branches': [{'company_id': 1}],
            'staff': [{
                'company_id': 1,
                'staff_id': 20,
                'staff_category': 'administrator',
                'extra_services_qty': 15,
                'extra_services_pct': percent,
            }],
        }

    saved = await client.post('/dashboard/plan/settings', json=payload(0))
    rejected = await client.post('/dashboard/plan/settings', json=payload(101))

    assert saved.status_code == 200
    assert rejected.status_code == 400
    admin = saved.json()['data']['staff'][0]
    assert admin['extra_services_qty'] == 15.0
    assert admin['extra_services_pct'] == 0.0


@pytest.mark.asyncio
async def test_plan_settings_preserve_category_only_role_snapshots(async_session):
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Salon', group_id=1),
        Staff(id=20, name='Admin', position='Администратор', company_id=1, fired=0),
        Staff(id=30, name='Former admin', position='Барбер', company_id=1, fired=1),
        PlanStaffInput(
            period_start=date(2025, 5, 1),
            period_end=date(2025, 5, 31),
            company_id=1,
            staff_id=30,
            staff_category='administrator',
            updated_at=datetime(2025, 5, 1),
        ),
    ])
    await async_session.commit()

    await plan_settings.save_plan_settings(
        async_session,
        '2025-05',
        [{'company_id': 1}],
        [{
            'company_id': 1,
            'staff_id': 20,
            'staff_category': 'administrator',
        }],
        actor_user_id=None,
        portal_account_id=None,
    )

    rows = (
        await async_session.execute(
            select(PlanStaffInput).where(
                PlanStaffInput.period_start == date(2025, 5, 1),
                PlanStaffInput.company_id == 1,
            )
        )
    ).scalars().all()
    assert {
        int(row.staff_id): row.staff_category
        for row in rows
    } == {20: 'administrator', 30: 'administrator'}
    assert all(row.clients is None for row in rows)


async def _planned_before_two_people_left(async_session, start, end):
    """A month planned for a working administrator and two people who then left: one with an empty row, one planned."""
    month = {'period_start': start, 'period_end': end, 'company_id': 1}
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Salon', group_id=1),
        Staff(id=10, name='Working', position='Администратор', company_id=1, fired=0),
        Staff(id=30, name='Left, nothing planned', position='Барбер', company_id=1, fired=1),
        Staff(id=40, name='Left, planned', position='Администратор', company_id=1, fired=1),
        *[
            PlanStaffInput(
                **month, staff_id=staff_id, staff_category=category, reviews_qty=reviews,
                updated_at=datetime(2026, 11, 20),
            )
            for staff_id, category, reviews in (
                (10, 'administrator', 20), (30, 'barber', None), (40, 'administrator', 30),
            )
        ],
        *[
            PlanMetric(
                **month, staff_id=staff_id, staff_category=category, metric_code='reviews_qty', value=reviews,
                source=dashboard_service.PLAN_SETTINGS_SOURCE, updated_at=datetime(2026, 11, 20),
            )
            for staff_id, category, reviews in ((None, None, 50), (10, 'administrator', 20), (40, 'administrator', 30))
        ],
    ])
    await async_session.commit()


async def _stored_plan(async_session, start):
    """`(typed reviews by person, planned reviews by person)`, the branch being None in the second."""
    inputs = await async_session.execute(
        select(PlanStaffInput.staff_id, PlanStaffInput.reviews_qty).where(PlanStaffInput.period_start == start)
    )
    metrics = await async_session.execute(
        select(PlanMetric.staff_id, PlanMetric.value).where(
            PlanMetric.period_start == start, PlanMetric.metric_code == 'reviews_qty'
        )
    )
    return dict(inputs.tuples().all()), dict(metrics.tuples().all())


def _plan_payload(month, *staff):
    return {
        'month': month,
        'branches': [{'company_id': 1}],
        'staff': [
            {'company_id': 1, 'staff_id': staff_id, 'staff_category': category, 'reviews_qty': reviews}
            for staff_id, category, reviews in staff
        ],
    }


JANUARY = (date(2027, 1, 1), date(2027, 1, 31))
JANUARY_WINDOW = {'start_date': '2027-01-01', 'end_date': '2027-01-31'}


@pytest.mark.asyncio
async def test_whoever_left_before_the_month_is_not_in_its_plan_and_loses_nothing(async_session, client):
    """Catches a dismissed person offered a plan for the months ahead, counted in the branch, or erased by the save."""
    await _planned_before_two_people_left(async_session, *JANUARY)

    loaded = (await client.get('/dashboard/plan/settings', params={'month': '2027-01'})).json()['data']
    assert [row['staff_id'] for row in loaded['staff']] == [10]
    saved = await client.post('/dashboard/plan/settings', json=_plan_payload('2027-01', (10, 'administrator', 20)))
    assert saved.status_code == 200

    inputs, metrics = await _stored_plan(async_session, JANUARY[0])
    assert inputs == {10: 20.0, 30: None, 40: 30.0}
    assert metrics == {None: 20.0, 10: 20.0, 40: 30.0}
    offered = (await client.get('/dashboard/staff', params=JANUARY_WINDOW)).json()['data']
    assert [row['id'] for row in offered] == [10]
    plan_fact = (await client.get('/dashboard/widget/plan_fact', params={**JANUARY_WINDOW, 'company_id': 1})).json()
    assert {group['staff_id'] for group in plan_fact['data']['groups'] if group.get('staff_id')} == {10}


@pytest.mark.asyncio
async def test_a_person_dismissed_by_mistake_comes_back_with_the_plan(async_session, client):
    """Catches the stored plan of a dismissed person being lost to a save made while the card was marked dismissed."""
    await _planned_before_two_people_left(async_session, *JANUARY)
    await client.post('/dashboard/plan/settings', json=_plan_payload('2027-01', (10, 'administrator', 20)))
    (await async_session.get(Staff, 40)).fired = 0
    await async_session.commit()

    loaded = (await client.get('/dashboard/plan/settings', params={'month': '2027-01'})).json()['data']

    assert {row['staff_id']: row['reviews_qty'] for row in loaded['staff']} == {10: 20, 40: 30}


@pytest.mark.asyncio
async def test_a_page_opened_before_someone_left_does_not_plan_for_him(async_session, client):
    """Catches a page open since before the dismissal overwriting the stored row, or refusing the whole month."""
    await _planned_before_two_people_left(async_session, *JANUARY)

    saved = await client.post(
        '/dashboard/plan/settings',
        json=_plan_payload('2027-01', (10, 'administrator', 25), (30, 'barber', None), (40, 'administrator', 35)),
    )

    assert saved.status_code == 200
    inputs, metrics = await _stored_plan(async_session, JANUARY[0])
    assert inputs == {10: 25.0, 30: None, 40: 30.0}
    assert metrics[None] == 25.0


@pytest.mark.asyncio
async def test_a_dismissed_person_who_worked_in_the_month_stays_in_its_plan(async_session, client):
    """Catches a plan disappearing from the month the person left in: he worked there and his result belongs to it."""
    await _planned_before_two_people_left(async_session, *JANUARY)
    async_session.add(
        StaffSchedule(staff_id=40, company_id=1, date=date(2027, 1, 4), slot_from=time(9), slot_to=time(18))
    )
    await async_session.commit()

    saved = await client.post(
        '/dashboard/plan/settings', json=_plan_payload('2027-01', (10, 'administrator', 20), (40, 'administrator', 30))
    )

    assert saved.status_code == 200
    assert {row['staff_id'] for row in saved.json()['data']['staff']} == {10, 40}
    assert (await _stored_plan(async_session, JANUARY[0]))[1] == {None: 50.0, 10: 20.0, 40: 30.0}


@pytest.mark.asyncio
async def test_months_before_the_rule_keep_the_plans_of_dismissed_people(async_session, client):
    """Catches the history changing: a plan set in 2026 still counts; only an empty row is left out of the editor."""
    december = date(2026, 12, 1)
    await _planned_before_two_people_left(async_session, december, date(2026, 12, 31))

    saved = await client.post(
        '/dashboard/plan/settings', json=_plan_payload('2026-12', (10, 'administrator', 20), (40, 'administrator', 30))
    )

    assert saved.status_code == 200
    assert {row['staff_id'] for row in saved.json()['data']['staff']} == {10, 40}
    inputs, metrics = await _stored_plan(async_session, december)
    assert inputs == {10: 20.0, 30: None, 40: 30.0}
    assert metrics == {None: 50.0, 10: 20.0, 40: 30.0}


@pytest.mark.asyncio
async def test_plan_settings_edit_replaces_derived_legacy_metrics(async_session):
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Salon', group_id=1),
        Staff(id=10, name='Barber', position='Барбер', company_id=1),
        *[
            PlanMetric(
                period_start=date(2025, 5, 1),
                period_end=date(2025, 5, 31),
                company_id=1,
                staff_id=10,
                staff_category='barber',
                metric_code=metric_code,
                value=value,
                source='legacy_sheet',
                updated_at=datetime(2025, 5, 1),
            )
            for metric_code, value in (
                ('clients', 100),
                ('avg_check_total', 3000),
                ('revenue', 12345),
            )
        ],
        PlanMetric(
            period_start=date(2025, 5, 1),
            period_end=date(2025, 5, 31),
            company_id=1,
            staff_id=None,
            metric_code='revenue',
            value=12345,
            source='legacy_sheet',
            updated_at=datetime(2025, 5, 1),
        ),
    ])
    await async_session.commit()

    await plan_settings.save_plan_settings(
        async_session,
        '2025-05',
        [{'company_id': 1}],
        [{
            'company_id': 1,
            'staff_id': 10,
            'staff_category': 'barber',
            'clients': 120,
            'avg_check_total': 3000,
        }],
        actor_user_id=None,
        portal_account_id=None,
    )

    revenue_rows = (
        await async_session.execute(
            select(PlanMetric.staff_id, PlanMetric.value, PlanMetric.source).where(
                PlanMetric.period_start == date(2025, 5, 1),
                PlanMetric.company_id == 1,
                PlanMetric.metric_code == 'revenue',
            )
        )
    ).all()
    assert {
        row.staff_id: (row.value, row.source)
        for row in revenue_rows
    } == {
        None: (360000.0, dashboard_service.PLAN_SETTINGS_SOURCE),
        10: (360000.0, dashboard_service.PLAN_SETTINGS_SOURCE),
    }


async def _save_admin_opz_plan(async_session, *, branch_opz_pct, admin_clients):
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Salon', group_id=1),
        Staff(id=2, name='Admin', position='Администратор', company_id=1, fired=0),
        Staff(id=3, name='Barber', position='Барбер', company_id=1, fired=0),
    ])
    await async_session.commit()
    await plan_settings.save_plan_settings(
        async_session,
        '2025-01',
        [{'company_id': 1, 'opz_pct': branch_opz_pct}],
        [
            {'company_id': 1, 'staff_id': 2, 'staff_category': 'administrator', 'clients': admin_clients},
            {'company_id': 1, 'staff_id': 3, 'staff_category': 'barber', 'clients': 40, 'avg_check_total': 1000},
        ],
        actor_user_id=None,
        portal_account_id=None,
    )
    rows = await async_session.scalars(select(PlanMetric).where(PlanMetric.metric_code.in_(('opz_qty', 'opz_pct'))))
    return {(row.staff_id, row.metric_code): row.value for row in rows}


@pytest.mark.asyncio
async def test_administrator_opz_plan_is_clients_times_branch_rule_rounded_half_up(async_session):
    saved = await _save_admin_opz_plan(async_session, branch_opz_pct=30, admin_clients=45)

    assert saved[(2, 'opz_qty')] == 14.0  # 45 x 0.3 = 13.5
    assert saved[(2, 'opz_pct')] == pytest.approx(100.0 * 14 / 45)
    assert saved[(3, 'opz_qty')] == 12.0
    # The branch plan counts the barbers' OPZ only: the administrators' is the same events attributed a second time.
    assert saved[(None, 'opz_qty')] == 12.0

    result = await fetch_plan_fact(async_session, date(2025, 1, 1), date(2025, 1, 31), company_id=1)
    admin = next(group for group in result['groups'] if group['staff_id'] == 2)
    cell = next(cell for cell in admin['metrics'] if cell['code'] == 'opz_qty')
    assert cell['plan'] == 14.0
    assert cell['completion_pct'] == 0.0
    assert cell['status'] is not None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'branch_opz_pct, admin_clients',
    [(None, 45), (30, 0)],
    ids=['no_branch_rule', 'no_clients'],
)
async def test_administrator_has_no_opz_plan_without_a_rule_or_clients(async_session, branch_opz_pct, admin_clients):
    saved = await _save_admin_opz_plan(async_session, branch_opz_pct=branch_opz_pct, admin_clients=admin_clients)

    assert (2, 'opz_qty') not in saved
    assert (2, 'opz_pct') not in saved


@pytest.mark.asyncio
async def test_resaving_keeps_a_legacy_administrator_opz_plan_instead_of_adding_a_second_one(async_session):
    await _save_admin_opz_plan(async_session, branch_opz_pct=30, admin_clients=45)
    generated = await async_session.scalar(
        select(PlanMetric).where(PlanMetric.staff_id == 2, PlanMetric.metric_code == 'opz_qty')
    )
    generated.source = 'google_sheet'
    generated.value = 99.0
    await async_session.commit()

    await plan_settings.save_plan_settings(
        async_session,
        '2025-01',
        [{'company_id': 1, 'opz_pct': 30}],
        [
            {'company_id': 1, 'staff_id': 2, 'staff_category': 'administrator', 'clients': 45},
            {'company_id': 1, 'staff_id': 3, 'staff_category': 'barber', 'clients': 40, 'avg_check_total': 1000},
        ],
        actor_user_id=None,
        portal_account_id=None,
    )

    rows = await async_session.scalars(
        select(PlanMetric).where(PlanMetric.staff_id == 2, PlanMetric.metric_code == 'opz_qty')
    )
    assert [(row.source, row.value) for row in rows.all()] == [('google_sheet', 99.0)]
