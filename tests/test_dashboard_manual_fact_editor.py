"""Dashboard JSON API: the manual-fact editors (reviews, extra OPZ): roles, rows, conflicts, authorship, audit."""

from datetime import date, datetime

import pytest
from sqlalchemy import select, text

import dashboard_filters
import dashboard_routes
import dashboard_service
import manual_fact_editor
from auth_scope import AccessContext
from report_helpers import get_summary
from api import app
from models import (
    Appointment,
    Client,
    Company,
    Group,
    ManualFactMetric,
    PortalAccount,
    PortalAuditEvent,
    PortalBranch,
    PortalUser,
    PlanStaffInput,
    Staff,
)


@pytest.mark.asyncio
async def test_manual_opz_editor_column_matches_plan_fact_admin_row(async_session, client):
    """The baseline the editor offers must be the number it will be added to.

    A fired barber still belongs to the months he worked in, so his events reach the
    administrator rows there; an editor that spread them differently would show a baseline
    other than the administrator's own row.
    """
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    async_session.add_all([
        Staff(id=1, name='Left barber', position='Барбер', company_id=1, fired=1),
        Staff(id=2, name='Barber', position='Барбер', company_id=1, fired=0),
        Staff(id=3, name='Admin', position='Администратор', company_id=1, fired=0, user_id=500),
        Client(id=1, name='Client of the fired barber', company_id=1),
        Client(id=2, name='Client of the active barber', company_id=1),
    ])
    await async_session.flush()
    async_session.add_all([
        Appointment(
            id=1,
            company_id=1,
            staff_id=1,
            client_id=1,
            date=date(2025, 1, 10),
            datetime=datetime(2025, 1, 10, 10),
            attendance=1,
        ),
        Appointment(
            id=2,
            company_id=1,
            staff_id=1,
            client_id=1,
            date=date(2025, 2, 1),
            create_date=datetime(2025, 1, 10, 12),
            created_user_id=500,
            attendance=0,
        ),
        Appointment(
            id=3,
            company_id=1,
            staff_id=2,
            client_id=2,
            date=date(2025, 1, 11),
            datetime=datetime(2025, 1, 11, 10),
            attendance=1,
        ),
        Appointment(
            id=4,
            company_id=1,
            staff_id=2,
            client_id=2,
            date=date(2025, 2, 2),
            create_date=datetime(2025, 1, 11, 12),
            created_user_id=500,
            attendance=0,
        ),
    ])
    await async_session.commit()

    editor_by_day = {}
    plan_by_day = {}
    for day in ('2025-01-10', '2025-01-11'):
        editor_by_day[day] = await client.get(
            '/dashboard/plan/opz_fact',
            params={'day': day, 'company_id': 1},
        )
        plan_by_day[day] = await client.get(
            '/dashboard/widget/plan_fact',
            params={'start_date': day, 'end_date': day, 'company_id': 1},
        )

    # Day by day: the fired barber's event on the 10th reaches the administrator row like the active
    # barber's on the 11th — and the editor says exactly what Plan/fact says.
    expected = {'2025-01-10': 1.0, '2025-01-11': 1.0}
    for day, current in expected.items():
        editor_rows = editor_by_day[day].json()['data']['rows']
        assert [(row['staff_id'], row['current_value']) for row in editor_rows] == [(3, current)]
        admin_group = next(
            group for group in plan_by_day[day].json()['data']['groups']
            if group['category'] == 'administrator'
        )
        admin_cells = {cell['code']: cell for cell in admin_group['metrics']}
        assert admin_cells['opz_qty']['fact'] == editor_rows[0]['current_value']


@pytest.mark.asyncio
async def test_manual_opz_fact_write_is_scoped_to_the_user_branches(async_session, client):
    async_session.add(Group(id=1, title='G1'))
    async_session.add_all([
        Company(id=1, title='Salon', group_id=1),
        Company(id=2, title='Other salon', group_id=1),
    ])
    async_session.add_all([
        Staff(id=2, name='Admin', position='Администратор', company_id=1, fired=0),
        Staff(id=3, name='Other admin', position='Администратор', company_id=2, fired=0),
    ])
    await async_session.commit()

    contexts = {
        'branch_admin': AccessContext.from_user(
            user_id=10,
            role='branch_admin',
            portal_account_id=1,
            company_ids=[1],
        ),
        'manager': AccessContext.from_user(
            user_id=11,
            role='manager',
            portal_account_id=1,
            company_ids=[1],
        ),
    }
    active = {'role': 'branch_admin'}

    async def override_access():
        return contexts[active['role']]

    app.dependency_overrides[dashboard_routes.get_dashboard_access] = override_access
    foreign_branch = await client.post(
        '/dashboard/plan/opz_fact',
        json={
            'day': '2025-01-15',
            'company_id': 2,
            'items': [{'company_id': 2, 'staff_id': 3, 'value': 1}],
        },
    )
    active['role'] = 'manager'
    manager_read = await client.get(
        '/dashboard/plan/opz_fact',
        params={'day': '2025-01-15', 'company_id': 1},
    )
    manager_write = await client.post(
        '/dashboard/plan/opz_fact',
        json={
            'day': '2025-01-15',
            'company_id': 1,
            'items': [{'company_id': 1, 'staff_id': 2, 'value': 1}],
        },
    )
    manager_foreign_branch = await client.post(
        '/dashboard/plan/opz_fact',
        json={
            'day': '2025-01-15',
            'company_id': 2,
            'items': [{'company_id': 2, 'staff_id': 3, 'value': 1}],
        },
    )

    # A branch outside the user scope must not be writable through the payload.
    assert foreign_branch.status_code == 403
    assert manager_foreign_branch.status_code == 403
    # A branch manager controls the reporting of its own branch — that is the point of the tab.
    assert manager_read.status_code == 200
    assert [row['staff_id'] for row in manager_read.json()['data']['rows']] == [2]
    assert manager_write.status_code == 200

    stored = (
        await async_session.execute(
            select(ManualFactMetric).where(ManualFactMetric.metric_code == 'opz_qty')
        )
    ).scalars().all()
    assert [(row.company_id, row.staff_id, row.value) for row in stored] == [(1, 2, 1.0)]


@pytest.mark.asyncio
async def test_a_personal_role_without_a_staff_row_sees_nothing(async_session, client):
    """A stale login must fail closed, not fall back to the whole branch.

    YClients can fire an employee while the portal account stays active; the staff row is then
    filtered out and `AccessContext.staff_id` resolves to `None`. Passing that through would
    hand the branch aggregate — and any colleague's `staff_id` — to an account whose whole
    point is that it only ever sees itself.
    """
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    async_session.add(Staff(id=2, name='Colleague', position='Барбер', company_id=1, fired=0))
    await async_session.commit()

    async def override_access():
        return AccessContext.from_user(
            user_id=500,
            role='barber',
            portal_account_id=1,
            company_ids=[1],
            staff_id=None,
            staff_keys=(),
        )

    app.dependency_overrides[dashboard_routes.get_dashboard_access] = override_access
    params = {'start_date': '2025-01-01', 'end_date': '2025-01-31'}
    branch_wide = await get_summary(client, params=params)
    colleague = await get_summary(client, params={**params, 'staff_id': 2})
    editor = await client.get('/dashboard/plan/reviews_fact', params={'day': '2025-01-15'})

    assert branch_wide.status_code == 403
    assert colleague.status_code == 403
    # The manual-fact editors already refused this context; now the rest of the dashboard agrees.
    assert editor.status_code == 403


@pytest.mark.asyncio
async def test_manual_facts_are_self_scoped_for_a_staff_member(async_session, client):
    """A staff member reports for themselves and sees nobody else."""
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    async_session.add_all([
        Staff(id=2, name='Admin', position='Администратор', company_id=1, fired=0, portal_user_id=2),
        Staff(id=3, name='Colleague', position='Администратор', company_id=1, fired=0),
    ])
    await async_session.commit()

    async def override_access():
        return AccessContext.from_user(
            user_id=2,
            role='barber',
            portal_account_id=1,
            company_ids=[1],
            staff_id=2,
            staff_keys=((1, 2),),
        )

    app.dependency_overrides[dashboard_routes.get_dashboard_access] = override_access
    own_rows = await client.get('/dashboard/plan/reviews_fact', params={'day': '2025-01-15'})
    colleague_rows = await client.get(
        '/dashboard/plan/reviews_fact',
        params={'day': '2025-01-15', 'staff_id': 3},
    )
    own_write = await client.post(
        '/dashboard/plan/reviews_fact',
        json={
            'day': '2025-01-15',
            'company_id': 1,
            'items': [{'company_id': 1, 'staff_id': 2, 'value': 4}],
        },
    )
    colleague_write = await client.post(
        '/dashboard/plan/reviews_fact',
        json={
            'day': '2025-01-15',
            'company_id': 1,
            'items': [{'company_id': 1, 'staff_id': 3, 'value': 9}],
        },
    )
    # The staff filter of the payload is checked too, not only the rows it carries.
    colleague_filter_write = await client.post(
        '/dashboard/plan/reviews_fact',
        json={
            'day': '2025-01-15',
            'company_id': 1,
            'staff_id': 3,
            'items': [{'company_id': 1, 'staff_id': 3, 'value': 9}],
        },
    )
    # The additional-OPZ editor runs its own enrichment over the same filtered rows.
    own_opz_rows = await client.get('/dashboard/plan/opz_fact', params={'day': '2025-01-15'})
    own_opz_write = await client.post(
        '/dashboard/plan/opz_fact',
        json={
            'day': '2025-01-15',
            'company_id': 1,
            'items': [{'company_id': 1, 'staff_id': 2, 'value': 2}],
        },
    )
    colleague_opz_write = await client.post(
        '/dashboard/plan/opz_fact',
        json={
            'day': '2025-01-15',
            'company_id': 1,
            'items': [{'company_id': 1, 'staff_id': 3, 'value': 2}],
        },
    )

    assert own_rows.status_code == 200
    assert [row['staff_id'] for row in own_rows.json()['data']['rows']] == [2]
    assert colleague_rows.status_code == 403
    assert own_write.status_code == 200
    assert colleague_write.status_code == 403
    assert colleague_filter_write.status_code == 403
    assert own_opz_rows.status_code == 200
    assert [row['staff_id'] for row in own_opz_rows.json()['data']['rows']] == [2]
    assert own_opz_write.status_code == 200
    assert own_opz_write.json()['data']['rows'][0]['staff_id'] == 2
    assert colleague_opz_write.status_code == 403

    stored = {
        (row.metric_code, row.staff_id): row.value
        for row in (await async_session.execute(select(ManualFactMetric))).scalars().all()
    }
    assert stored == {('reviews_qty', 2): 4.0, ('opz_qty', 2): 2.0}


@pytest.mark.asyncio
async def test_manual_facts_cover_every_branch_a_staff_member_works_in(async_session, client):
    """One staff row per branch, so someone working in two points owns two rows."""
    async_session.add(Group(id=1, title='G1'))
    async_session.add_all([
        Company(id=1, title='A salon', group_id=1),
        Company(id=2, title='B salon', group_id=1),
    ])
    async_session.add_all([
        Staff(id=2, name='Admin', position='Администратор', company_id=1, fired=0, portal_user_id=2),
        Staff(id=5, name='Admin', position='Администратор', company_id=2, fired=0, portal_user_id=2),
    ])
    await async_session.commit()

    async def override_access():
        return AccessContext.from_user(
            user_id=2,
            role='barber',
            portal_account_id=1,
            company_ids=[1, 2],
            staff_id=2,
            staff_keys=((1, 2), (2, 5)),
        )

    app.dependency_overrides[dashboard_routes.get_dashboard_access] = override_access
    rows = await client.get('/dashboard/plan/reviews_fact', params={'day': '2025-01-15'})

    assert rows.status_code == 200
    assert sorted(
        (row['company_id'], row['staff_id']) for row in rows.json()['data']['rows']
    ) == [(1, 2), (2, 5)]


@pytest.mark.asyncio
async def test_manual_fact_write_records_the_author(async_session, client):
    """Who entered the value is the whole point of letting two people edit one row."""
    async_session.add(PortalAccount(id=1, label='tenant', created_at=datetime(2025, 1, 1)))
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    async_session.add(PortalBranch(id=1, portal_account_id=1, company_id=1))
    async_session.add(
        PortalUser(
            id=10,
            portal_account_id=1,
            email='manager@example.com',
            password_hash='x',
            full_name='Branch manager',
            role='manager',
            is_active=True,
            created_at=datetime(2025, 1, 1),
        )
    )
    async_session.add(Staff(id=2, name='Admin', position='Администратор', company_id=1, fired=0))
    await async_session.commit()

    async def override_access():
        return AccessContext.from_user(
            user_id=10,
            role='manager',
            portal_account_id=1,
            company_ids=[1],
        )

    app.dependency_overrides[dashboard_routes.get_dashboard_access] = override_access
    saved = await client.post(
        '/dashboard/plan/reviews_fact',
        json={
            'day': '2025-01-15',
            'company_id': 1,
            'items': [{'company_id': 1, 'staff_id': 2, 'value': 6}],
        },
    )

    assert saved.status_code == 200
    row = saved.json()['data']['rows'][0]
    assert row['updated_by'] == 10
    assert row['updated_by_name'] == 'Branch manager'

    stored = (
        await async_session.execute(select(ManualFactMetric))
    ).scalars().all()
    assert [item.updated_by_user_id for item in stored] == [10]

    events = (
        await async_session.execute(
            select(PortalAuditEvent).where(PortalAuditEvent.action == 'manual_fact.updated')
        )
    ).scalars().all()
    assert len(events) == 1
    assert events[0].actor_user_id == 10
    assert events[0].target_type == 'manual_fact'
    assert events[0].target_id == '2025-01-15'
    assert events[0].metadata_json['day'] == '2025-01-15'
    assert events[0].metadata_json['metric_code'] == 'reviews_qty'
    assert events[0].metadata_json['rows'] == [[1, 2]]
    assert events[0].metadata_json['cleared'] == []


async def _seed_two_admins_with_a_value(async_session, value=5.0):
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    async_session.add_all([
        Staff(id=2, name='Anna', position='Администратор', company_id=1, fired=0),
        Staff(id=3, name='Bella', position='Администратор', company_id=1, fired=0),
    ])
    await async_session.flush()
    async_session.add(ManualFactMetric(
        period_start=date(2025, 1, 15),
        period_end=date(2025, 1, 15),
        company_id=1,
        staff_id=2,
        metric_code='reviews_qty',
        value=value,
        updated_at=datetime(2025, 1, 20, 10, 0, 0),
        updated_by_user_id=100,
    ))
    await async_session.commit()


async def _manual_fact_audit_rows(async_session):
    events = (
        await async_session.execute(
            select(PortalAuditEvent)
            .where(PortalAuditEvent.action == 'manual_fact.updated')
            .order_by(PortalAuditEvent.id.asc())
        )
    ).scalars().all()
    return [(event.actor_user_id, event.metadata_json['rows']) for event in events]


@pytest.mark.asyncio
async def test_manual_fact_stale_editor_does_not_undo_a_concurrent_save(async_session, client):
    """A saves an unrelated row after B changed Anna's value: B's value must survive.

    Before the fix A's payload still carried the 5 it had loaded, which differed from B's 7,
    and was taken for an edit — B's value was silently reverted and re-signed to A.
    """
    await _seed_two_admins_with_a_value(async_session)
    contexts = {
        user_id: AccessContext.from_user(
            user_id=user_id, role='manager', portal_account_id=None, company_ids=[1],
        )
        for user_id in (300, 400)
    }
    active = {'user': 300}

    async def override_access():
        return contexts[active['user']]

    app.dependency_overrides[dashboard_routes.get_dashboard_access] = override_access
    loaded_by_a = await client.get('/dashboard/plan/reviews_fact', params={'day': '2025-01-15', 'company_id': 1})
    rows_a = loaded_by_a.json()['data']['rows']

    active['user'] = 400
    b_save = await client.post(
        '/dashboard/plan/reviews_fact',
        json={
            'day': '2025-01-15',
            'company_id': 1,
            'items': [{'company_id': 1, 'staff_id': 2, 'value': 7, 'previous_value': 5}],
        },
    )

    active['user'] = 300
    # Exactly what the SPA builds: every rendered row, previous_value from A's own GET.
    typed = {2: rows_a[0]['value'], 3: 9}
    a_unrelated = await client.post(
        '/dashboard/plan/reviews_fact',
        json={
            'day': '2025-01-15',
            'company_id': 1,
            'items': [
                {
                    'company_id': row['company_id'],
                    'staff_id': row['staff_id'],
                    'value': typed[row['staff_id']],
                    'previous_value': row['value'],
                }
                for row in rows_a
            ],
        },
    )
    # Now A does edit Anna's row from the stale 5: the whole batch is refused.
    a_stale_edit = await client.post(
        '/dashboard/plan/reviews_fact',
        json={
            'day': '2025-01-15',
            'company_id': 1,
            'items': [
                {'company_id': 1, 'staff_id': 2, 'value': 6, 'previous_value': 5},
                {'company_id': 1, 'staff_id': 3, 'value': 1, 'previous_value': 9},
            ],
        },
    )

    assert [row['staff_id'] for row in rows_a] == [2, 3]
    assert b_save.status_code == 200
    assert a_unrelated.status_code == 200
    assert a_stale_edit.status_code == 409
    assert a_stale_edit.json()['detail'] == manual_fact_editor.MANUAL_FACT_CONFLICT_DETAIL

    stored = {
        row.staff_id: (row.value, row.updated_by_user_id)
        for row in (await async_session.execute(select(ManualFactMetric))).scalars().all()
    }
    # B's value and signature survive A's save; the refused batch wrote neither of its rows.
    assert stored == {2: (7.0, 400), 3: (9.0, 300)}
    assert await _manual_fact_audit_rows(async_session) == [(400, [[1, 2]]), (300, [[1, 3]])]


@pytest.mark.asyncio
async def test_manual_fact_batch_writes_rows_in_key_order(async_session, client):
    """Two saves over the same rows must lock them in the same order, or PostgreSQL deadlocks.

    The unique index makes the second inserter of a key wait for the first; payload order
    (the DOM order of the editor, which differs between users' sorting) would cross the waits.
    """
    await _seed_two_admins_with_a_value(async_session)
    async_session.add(Staff(id=4, name='Clara', position='Администратор', company_id=1, fired=0))
    await async_session.commit()

    response = await client.post(
        '/dashboard/plan/reviews_fact',
        json={
            'day': '2025-01-15',
            'company_id': 1,
            'items': [
                {'company_id': 1, 'staff_id': 4, 'value': 1, 'previous_value': None},
                {'company_id': 1, 'staff_id': 3, 'value': 2, 'previous_value': None},
                {'company_id': 1, 'staff_id': 2, 'value': 6, 'previous_value': 5},
            ],
        },
    )

    assert response.status_code == 200
    written = (await async_session.execute(select(ManualFactMetric).order_by(ManualFactMetric.id))).scalars().all()
    assert [row.staff_id for row in written] == [2, 3, 4]


@pytest.mark.asyncio
@pytest.mark.parametrize('race', ['first_insert', 'changed_after_read', 'cleared_after_read'])
async def test_manual_fact_save_racing_a_concurrent_write_is_a_conflict(async_session, monkeypatch, race, client):
    """The race the stale-value check cannot see: another save lands between our read and write.

    `first_insert`: both editors start from an empty cell and the other insert wins the unique
    index — formerly a 500. `changed_after_read`: the guarded DELETE finds the row changed.
    `cleared_after_read`: the same with a clear, where no insert follows to trip the unique index —
    only the DELETE guard stands between the clear and the other save.
    """
    await _seed_two_admins_with_a_value(async_session)
    original = manual_fact_editor._stored_manual_facts

    async def stored_then_concurrent_write(db, *args, **kwargs):
        stored = await original(db, *args, **kwargs)
        if race == 'first_insert':
            db.add(ManualFactMetric(
                period_start=date(2025, 1, 15),
                period_end=date(2025, 1, 15),
                company_id=1,
                staff_id=3,
                metric_code='reviews_qty',
                value=4.0,
                updated_at=datetime(2025, 1, 21),
                updated_by_user_id=400,
            ))
        else:
            await db.execute(
                text('UPDATE manual_fact_metrics SET value = 8, updated_by_user_id = 400 WHERE staff_id = 2')
            )
        await db.commit()
        return stored

    monkeypatch.setattr(manual_fact_editor, '_stored_manual_facts', stored_then_concurrent_write)
    item = (
        {'company_id': 1, 'staff_id': 3, 'value': 9, 'previous_value': None}
        if race == 'first_insert'
        else {'company_id': 1, 'staff_id': 2, 'value': 6 if race == 'changed_after_read' else None, 'previous_value': 5}
    )

    response = await client.post(
        '/dashboard/plan/reviews_fact',
        json={'day': '2025-01-15', 'company_id': 1, 'items': [item]},
    )
    monkeypatch.undo()

    assert response.status_code == 409
    stored = {
        row.staff_id: (row.value, row.updated_by_user_id)
        for row in (await async_session.execute(select(ManualFactMetric))).scalars().all()
    }
    # The concurrent write is what stays, and our refused save left no audit event behind.
    expected = {2: (5.0, 100), 3: (4.0, 400)} if race == 'first_insert' else {2: (8.0, 400)}
    assert stored == expected
    assert await _manual_fact_audit_rows(async_session) == []


@pytest.mark.asyncio
async def test_manual_fact_conflict_on_insert_undoes_the_delete_of_the_same_batch(async_session, monkeypatch, client):
    """Anna's guarded DELETE has already run when Bella's insert loses the unique index.

    The refusal must take Anna's row back with it: nothing of a refused batch survives.
    """
    await _seed_two_admins_with_a_value(async_session)
    original = manual_fact_editor._stored_manual_facts

    async def stored_then_concurrent_insert(db, *args, **kwargs):
        stored = await original(db, *args, **kwargs)
        db.add(ManualFactMetric(
            period_start=date(2025, 1, 15),
            period_end=date(2025, 1, 15),
            company_id=1,
            staff_id=3,
            metric_code='reviews_qty',
            value=4.0,
            updated_at=datetime(2025, 1, 21),
            updated_by_user_id=400,
        ))
        await db.commit()
        return stored

    monkeypatch.setattr(manual_fact_editor, '_stored_manual_facts', stored_then_concurrent_insert)

    response = await client.post(
        '/dashboard/plan/reviews_fact',
        json={
            'day': '2025-01-15',
            'company_id': 1,
            'items': [
                {'company_id': 1, 'staff_id': 2, 'value': 6, 'previous_value': 5},
                {'company_id': 1, 'staff_id': 3, 'value': 9, 'previous_value': None},
            ],
        },
    )
    monkeypatch.undo()

    assert response.status_code == 409
    stored = {
        row.staff_id: (row.value, row.updated_by_user_id)
        for row in (await async_session.execute(select(ManualFactMetric))).scalars().all()
    }
    assert stored == {2: (5.0, 100), 3: (4.0, 400)}
    assert await _manual_fact_audit_rows(async_session) == []


@pytest.mark.asyncio
async def test_manual_fact_save_without_previous_value_reads_as_an_empty_cell(async_session, client):
    """An older SPA that does not send previous_value may still fill an empty cell.

    It may not overwrite a stored value, though: that would be the lost update again.
    """
    await _seed_two_admins_with_a_value(async_session)

    overwrite = await client.post(
        '/dashboard/plan/reviews_fact',
        json={'day': '2025-01-15', 'company_id': 1, 'items': [{'company_id': 1, 'staff_id': 2, 'value': 1}]},
    )
    fill = await client.post(
        '/dashboard/plan/reviews_fact',
        json={'day': '2025-01-15', 'company_id': 1, 'items': [{'company_id': 1, 'staff_id': 3, 'value': 2}]},
    )

    assert overwrite.status_code == 409
    assert fill.status_code == 200
    assert {row['staff_id']: row['value'] for row in fill.json()['data']['rows']} == {2: 5.0, 3: 2.0}


@pytest.mark.asyncio
async def test_manual_fact_save_without_previous_value_ignores_untouched_stored_rows(async_session, client):
    """An older SPA posts every rendered row, stored ones included, and sends no `previous_value`.

    A row that merely repeats the stored value is not an edit; refusing it would make every save
    of a month that already holds a value a 409 until the tab is reloaded.
    """
    await _seed_two_admins_with_a_value(async_session)

    response = await client.post(
        '/dashboard/plan/reviews_fact',
        json={
            'day': '2025-01-15',
            'company_id': 1,
            'items': [
                {'company_id': 1, 'staff_id': 2, 'value': 5},
                {'company_id': 1, 'staff_id': 3, 'value': 2},
            ],
        },
    )

    assert response.status_code == 200, response.text
    assert {row['staff_id']: row['value'] for row in response.json()['data']['rows']} == {2: 5.0, 3: 2.0}
    stored = (await async_session.execute(select(ManualFactMetric))).scalars().all()
    # Anna's row was neither rewritten nor re-signed.
    assert {row.staff_id: row.updated_by_user_id for row in stored if row.staff_id == 2} == {2: 100}


@pytest.mark.asyncio
async def test_manual_fact_save_without_previous_value_cannot_silently_drop_a_clear(async_session, client):
    """An older SPA clearing a stored cell sends `value: null` and no `previous_value`.

    Null equals the missing previous value, so it used to read as "untouched": the save came
    back 200 with the value still there and no word about the lost edit.
    """
    await _seed_two_admins_with_a_value(async_session)

    response = await client.post(
        '/dashboard/plan/reviews_fact',
        json={'day': '2025-01-15', 'company_id': 1, 'items': [{'company_id': 1, 'staff_id': 2, 'value': None}]},
    )

    assert response.status_code == 409
    stored = (await async_session.execute(select(ManualFactMetric))).scalars().all()
    assert [(row.staff_id, row.value) for row in stored] == [(2, 5.0)]


@pytest.mark.asyncio
async def test_manual_fact_save_of_a_row_cleared_meanwhile_is_a_conflict_not_a_closed_row(async_session, client):
    """A row the editor showed with a value, cleared by someone else, is a stale editor.

    It used to read as "not open for entry" (400, no reload), so a save of an unrelated row
    failed with a phrase the SPA cannot recover from.
    """
    await _seed_two_admins_with_a_value(async_session)
    # Not an administrator any more: the row is open only while it holds a value.
    async_session.add(Staff(id=4, name='Gone', position='Барбер', company_id=1, fired=0))
    await async_session.flush()
    async_session.add(ManualFactMetric(
        period_start=date(2025, 1, 15),
        period_end=date(2025, 1, 15),
        company_id=1,
        staff_id=4,
        metric_code='reviews_qty',
        value=3.0,
        updated_at=datetime(2025, 1, 20, 10, 0, 0),
        updated_by_user_id=100,
    ))
    await async_session.commit()

    loaded = await client.get('/dashboard/plan/reviews_fact', params={'day': '2025-01-15', 'company_id': 1})
    rows = loaded.json()['data']['rows']
    cleared = await client.post(
        '/dashboard/plan/reviews_fact',
        json={
            'day': '2025-01-15',
            'company_id': 1,
            'items': [{'company_id': 1, 'staff_id': 4, 'value': None, 'previous_value': 3}],
        },
    )
    stale = await client.post(
        '/dashboard/plan/reviews_fact',
        json={
            'day': '2025-01-15',
            'company_id': 1,
            'items': [
                {
                    'company_id': row['company_id'],
                    'staff_id': row['staff_id'],
                    'value': 9 if row['staff_id'] == 3 else row['value'],
                    'previous_value': row['value'],
                }
                for row in rows
            ],
        },
    )

    assert sorted(row['staff_id'] for row in rows) == [2, 3, 4]
    assert cleared.status_code == 200
    assert stale.status_code == 409
    stored = (await async_session.execute(select(ManualFactMetric))).scalars().all()
    assert [(row.staff_id, row.value) for row in stored] == [(2, 5.0)]


@pytest.mark.asyncio
async def test_manual_fact_untouched_empty_row_that_closed_meanwhile_does_not_fail_the_save(async_session, client):
    """An empty row the editor still shows, closed since (the sync fired the staff member), is untouched.

    Nothing is written for it, so refusing the whole batch as "not open" would leave the user
    with a 400 no reload can explain; only an actual entry into a closed row is refused.
    """
    await _seed_two_admins_with_a_value(async_session)
    async_session.add(Staff(id=4, name='Closed', position='Барбер', company_id=1, fired=0))
    await async_session.commit()

    untouched = await client.post(
        '/dashboard/plan/reviews_fact',
        json={
            'day': '2025-01-15',
            'company_id': 1,
            'items': [
                {'company_id': 1, 'staff_id': 3, 'value': 2, 'previous_value': None},
                {'company_id': 1, 'staff_id': 4, 'value': None, 'previous_value': None},
            ],
        },
    )
    entered = await client.post(
        '/dashboard/plan/reviews_fact',
        json={
            'day': '2025-01-15',
            'company_id': 1,
            'items': [{'company_id': 1, 'staff_id': 4, 'value': 1, 'previous_value': None}],
        },
    )

    assert untouched.status_code == 200
    assert entered.status_code == 400
    stored = (await async_session.execute(select(ManualFactMetric).order_by(ManualFactMetric.staff_id))).scalars().all()
    assert [(row.staff_id, row.value) for row in stored] == [(2, 5.0), (3, 2.0)]


@pytest.mark.asyncio
@pytest.mark.parametrize('field', ['value', 'previous_value'])
@pytest.mark.parametrize('endpoint', ['reviews_fact', 'opz_fact'])
async def test_manual_fact_save_refuses_a_boolean_as_a_number(async_session, field, endpoint, client):
    """`true` is not one review: lax float parsing would store it as 1, as the Yandex Pay editor already forbids."""
    await _seed_two_admins_with_a_value(async_session)

    item = {'company_id': 1, 'staff_id': 3, 'value': 2, 'previous_value': None}
    item[field] = True
    response = await client.post(
        f'/dashboard/plan/{endpoint}',
        json={'month': '2025-01', 'company_id': 1, 'items': [item]},
    )

    assert response.status_code == 422
    stored = (await async_session.execute(select(ManualFactMetric))).scalars().all()
    assert [(row.staff_id, row.value) for row in stored] == [(2, 5.0)]


@pytest.mark.asyncio
async def test_manual_fact_save_keeps_the_author_of_an_untouched_row(async_session, client):
    """The editor posts every row it renders, so an untouched one must not change hands.

    Otherwise the branch manager's first save relabels everybody's value as their own and the
    author column stops answering the question it exists for.
    """
    async_session.add(PortalAccount(id=1, label='tenant', created_at=datetime(2025, 1, 1)))
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    async_session.add(PortalBranch(id=1, portal_account_id=1, company_id=1))
    async_session.add_all([
        PortalUser(
            id=100,
            portal_account_id=1,
            email='anna@example.com',
            password_hash='x',
            full_name='Anna',
            role='barber',
            is_active=True,
            created_at=datetime(2025, 1, 1),
        ),
        PortalUser(
            id=300,
            portal_account_id=1,
            email='boss@example.com',
            password_hash='x',
            full_name='Boss',
            role='manager',
            is_active=True,
            created_at=datetime(2025, 1, 1),
        ),
    ])
    async_session.add_all([
        Staff(id=2, name='Anna', position='Администратор', company_id=1, fired=0, portal_user_id=100),
        Staff(id=3, name='Bella', position='Администратор', company_id=1, fired=0),
        # Nobody ever entered anything for Clara — her cell is the one a blind re-save claims.
        Staff(id=4, name='Clara', position='Администратор', company_id=1, fired=0),
    ])
    await async_session.commit()

    contexts = {
        'anna': AccessContext.from_user(
            user_id=100,
            role='barber',
            portal_account_id=1,
            company_ids=[1],
            staff_id=2,
            staff_keys=((1, 2),),
        ),
        'boss': AccessContext.from_user(
            user_id=300,
            role='manager',
            portal_account_id=1,
            company_ids=[1],
        ),
    }
    active = {'who': 'anna'}

    async def override_access():
        return contexts[active['who']]

    app.dependency_overrides[dashboard_routes.get_dashboard_access] = override_access
    own = await client.post(
        '/dashboard/plan/reviews_fact',
        json={
            'day': '2025-01-15',
            'company_id': 1,
            'items': [{'company_id': 1, 'staff_id': 2, 'value': 5}],
        },
    )
    assert own.status_code == 200
    stored_before = (
        await async_session.execute(
            select(ManualFactMetric).where(ManualFactMetric.staff_id == 2)
        )
    ).scalars().one()
    written_at = stored_before.updated_at

    active['who'] = 'boss'
    # The whole branch editor comes back, Anna's row among it — she is not being edited.
    branch_save = await client.post(
        '/dashboard/plan/reviews_fact',
        json={
            'day': '2025-01-15',
            'company_id': 1,
            'items': [
                {'company_id': 1, 'staff_id': 2, 'value': 5, 'previous_value': 5},
                {'company_id': 1, 'staff_id': 3, 'value': 9, 'previous_value': None},
            ],
        },
    )
    # Press Save again with exactly what the editor renders — the payload the SPA builds
    # from every row it drew, untouched cells included. Nothing may reach the journal.
    reloaded = await client.get(
        '/dashboard/plan/reviews_fact', params={'day': '2025-01-15', 'company_id': 1}
    )
    noop_save = await client.post(
        '/dashboard/plan/reviews_fact',
        json={
            'day': '2025-01-15',
            'company_id': 1,
            'items': [
                {
                    'company_id': row['company_id'],
                    'staff_id': row['staff_id'],
                    'value': row['value'],
                    'previous_value': row['value'],
                }
                for row in reloaded.json()['data']['rows']
            ],
        },
    )
    # Clearing is a change, and the journal says which row lost its value.
    clear_save = await client.post(
        '/dashboard/plan/reviews_fact',
        json={
            'day': '2025-01-15',
            'company_id': 1,
            'items': [
                {'company_id': 1, 'staff_id': 2, 'value': 5, 'previous_value': 5},
                {'company_id': 1, 'staff_id': 3, 'value': None, 'previous_value': 9},
            ],
        },
    )

    assert branch_save.status_code == 200
    assert noop_save.status_code == 200
    assert clear_save.status_code == 200
    authors = {
        row['staff_id']: (row['updated_by'], row['updated_by_name'])
        for row in branch_save.json()['data']['rows']
    }
    assert authors[2] == (100, 'Anna')
    assert authors[3] == (300, 'Boss')
    # Never filled in, so nothing to sign and nothing stored.
    assert authors[4] == (None, None)
    assert reloaded.status_code == 200
    assert {row['staff_id']: row['value'] for row in reloaded.json()['data']['rows']} == {
        2: 5.0, 3: 9.0, 4: None,
    }

    stored = {
        row.staff_id: row
        for row in (await async_session.execute(select(ManualFactMetric))).scalars().all()
    }
    assert stored[2].updated_by_user_id == 100
    assert stored[2].updated_at == written_at
    assert 3 not in stored  # cleared by the last save
    assert 4 not in stored  # a blind re-save must not invent a row for an empty cell

    events = (
        await async_session.execute(
            select(PortalAuditEvent)
            .where(PortalAuditEvent.action == 'manual_fact.updated')
            .order_by(PortalAuditEvent.id.asc())
        )
    ).scalars().all()
    # Three saves reached the journal, not four: the one that changed nothing is not an edit.
    assert [(event.actor_user_id, event.metadata_json['rows'], event.metadata_json['cleared'])
            for event in events] == [
        (100, [[1, 2]], []),
        (300, [[1, 3]], []),
        (300, [[1, 3]], [[1, 3]]),
    ]


@pytest.mark.asyncio
async def test_manual_facts_are_closed_to_a_user_without_a_staff_row(async_session, client):
    """The fail-closed side of the scope: no own row, no editors at all."""
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    async_session.add(Staff(id=2, name='Admin', position='Администратор', company_id=1, fired=0))
    await async_session.commit()

    async def override_access():
        return AccessContext.from_user(
            user_id=42,
            role='barber',
            portal_account_id=1,
            company_ids=[1],
            staff_keys=(),
        )

    app.dependency_overrides[dashboard_routes.get_dashboard_access] = override_access
    responses = {}
    for metric in ('reviews_fact', 'opz_fact'):
        responses[f'get {metric}'] = await client.get(
            f'/dashboard/plan/{metric}', params={'day': '2025-01-15'}
        )
        responses[f'post {metric}'] = await client.post(
            f'/dashboard/plan/{metric}',
            json={
                'day': '2025-01-15',
                'company_id': 1,
                'items': [{'company_id': 1, 'staff_id': 2, 'value': 1}],
            },
        )

    assert {name: response.status_code for name, response in responses.items()} == {
        'get reviews_fact': 403,
        'post reviews_fact': 403,
        'get opz_fact': 403,
        'post opz_fact': 403,
    }
    assert (await async_session.execute(select(ManualFactMetric))).scalars().all() == []


@pytest.mark.asyncio
async def test_manual_fact_write_matches_the_branch_of_the_owned_row(async_session, client):
    """Own rows are pairs: an owned staff id under another branch is still not own."""
    async_session.add(Group(id=1, title='G1'))
    async_session.add_all([
        Company(id=1, title='A salon', group_id=1),
        Company(id=2, title='B salon', group_id=1),
    ])
    async_session.add_all([
        Staff(id=2, name='Admin', position='Администратор', company_id=1, fired=0, portal_user_id=2),
        Staff(id=5, name='Admin', position='Администратор', company_id=2, fired=0, portal_user_id=2),
    ])
    await async_session.commit()

    async def override_access():
        return AccessContext.from_user(
            user_id=2,
            role='barber',
            portal_account_id=1,
            company_ids=[1, 2],
            staff_id=2,
            staff_keys=((1, 2), (2, 5)),
        )

    app.dependency_overrides[dashboard_routes.get_dashboard_access] = override_access
    crossed = await client.post(
        '/dashboard/plan/reviews_fact',
        json={
            'day': '2025-01-15',
            'company_id': 1,
            'items': [{'company_id': 1, 'staff_id': 5, 'value': 3}],
        },
    )
    own = await client.post(
        '/dashboard/plan/reviews_fact',
        json={
            'day': '2025-01-15',
            'company_id': 2,
            'items': [{'company_id': 2, 'staff_id': 5, 'value': 3}],
        },
    )

    assert crossed.status_code == 403
    assert own.status_code == 200
    stored = (await async_session.execute(select(ManualFactMetric))).scalars().all()
    assert [(row.company_id, row.staff_id, row.value) for row in stored] == [(2, 5, 3.0)]


@pytest.mark.asyncio
async def test_manual_fact_write_without_a_portal_user_keeps_the_branch_scope(async_session, client):
    """The API-key principal owns no staff row, so it writes the whole branch and signs nothing."""
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    async_session.add(Staff(id=2, name='Admin', position='Администратор', company_id=1, fired=0))
    await async_session.commit()

    async def override_access():
        return AccessContext.api_key()

    app.dependency_overrides[dashboard_routes.get_dashboard_access] = override_access
    saved = await client.post(
        '/dashboard/plan/reviews_fact',
        json={
            'day': '2025-01-15',
            'company_id': 1,
            'items': [{'company_id': 1, 'staff_id': 2, 'value': 3}],
        },
    )

    assert saved.status_code == 200
    row = saved.json()['data']['rows'][0]
    assert (row['staff_id'], row['value'], row['updated_by'], row['updated_by_name']) == (2, 3, None, None)

    stored = (await async_session.execute(select(ManualFactMetric))).scalars().one()
    assert stored.updated_by_user_id is None
    event = (
        await async_session.execute(
            select(PortalAuditEvent).where(PortalAuditEvent.action == 'manual_fact.updated')
        )
    ).scalars().one()
    assert event.actor_user_id is None
    assert event.metadata_json['rows'] == [[1, 2]]


@pytest.mark.asyncio
async def test_manual_fact_entry_keys_follow_the_branch_month(async_session, freeze_now):
    """Tab visibility turns over at the branch's midnight, not at UTC midnight.

    `factual_now()` is UTC, so between 00:00 and 03:00 MSK on the 1st a UTC date still reads
    as the previous month and the tabs would advertise its row set for three hours.
    """
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    # Not an administrator by position — only the October plan makes them one.
    async_session.add(Staff(id=9, name='October admin', position='Барбер', company_id=1, fired=0))
    async_session.add(
        PlanStaffInput(
            period_start=date(2025, 10, 1),
            period_end=date(2025, 10, 31),
            company_id=1,
            staff_id=9,
            staff_category='administrator',
            updated_at=datetime(2025, 9, 1),
        )
    )
    await async_session.commit()

    # 23:30 Moscow on 30 September: still September everywhere.
    freeze_now(datetime(2025, 9, 30, 20, 30))
    assert dashboard_filters.factual_branch_date() == date(2025, 9, 30)
    assert await manual_fact_editor.manual_fact_entry_keys(async_session, ((1, 9),)) == frozenset()

    # 01:30 Moscow on 1 October, which UTC still calls 30 September.
    freeze_now(datetime(2025, 9, 30, 22, 30))
    assert dashboard_filters.factual_branch_date() == date(2025, 10, 1)
    assert await manual_fact_editor.manual_fact_entry_keys(async_session, ((1, 9),)) == frozenset({(1, 9)})


@pytest.mark.asyncio
async def test_manual_fact_author_of_another_tenant_stays_anonymous(async_session):
    """`updated_by_user_id` is a bare integer with no FK — the tenant filter is the only guard."""
    async_session.add_all([
        PortalAccount(id=1, label='ours', created_at=datetime(2025, 1, 1)),
        PortalAccount(id=2, label='theirs', created_at=datetime(2025, 1, 1)),
    ])
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    async_session.add(PortalBranch(id=1, portal_account_id=1, company_id=1))
    async_session.add(
        PortalUser(
            id=500,
            portal_account_id=2,
            email='stranger@example.com',
            password_hash='x',
            full_name='Foreign tenant user',
            role='manager',
            is_active=True,
            created_at=datetime(2025, 1, 1),
        )
    )
    async_session.add(Staff(id=2, name='Admin', position='Администратор', company_id=1, fired=0))
    async_session.add(
        ManualFactMetric(
            period_start=date(2025, 1, 15),
            period_end=date(2025, 1, 15),
            company_id=1,
            staff_id=2,
            metric_code='reviews_qty',
            value=3.0,
            source='dashboard',
            updated_at=datetime(2025, 2, 1),
            updated_by_user_id=500,
        )
    )
    await async_session.commit()

    scoped = await manual_fact_editor.fetch_manual_review_facts(
        async_session, '2025-01-15', company_id=1, portal_account_id=1
    )
    assert [(row['updated_by'], row['updated_by_name']) for row in scoped['rows']] == [(500, None)]


@pytest.mark.asyncio
async def test_manual_fact_author_resolves_for_a_platform_admin(async_session, client):
    """A platform admin holds no tenant of their own, so the tenant filter must still find them."""
    async_session.add(PortalAccount(id=1, label='tenant', created_at=datetime(2025, 1, 1)))
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    async_session.add(PortalBranch(id=1, portal_account_id=1, company_id=1))
    async_session.add(
        PortalUser(
            id=7,
            portal_account_id=None,
            email='platform@example.com',
            password_hash='x',
            full_name='Platform admin',
            role='platform_admin',
            is_active=True,
            created_at=datetime(2025, 1, 1),
        )
    )
    async_session.add(Staff(id=2, name='Admin', position='Администратор', company_id=1, fired=0))
    await async_session.commit()

    async def override_access():
        return AccessContext.from_user(
            user_id=7,
            role='platform_admin',
            portal_account_id=1,
            company_ids=[1],
        )

    app.dependency_overrides[dashboard_routes.get_dashboard_access] = override_access
    saved = await client.post(
        '/dashboard/plan/reviews_fact',
        json={
            'day': '2025-01-15',
            'company_id': 1,
            'items': [{'company_id': 1, 'staff_id': 2, 'value': 4}],
        },
    )

    assert saved.status_code == 200
    row = saved.json()['data']['rows'][0]
    assert (row['updated_by'], row['updated_by_name']) == (7, 'Platform admin')


@pytest.mark.asyncio
async def test_manual_fact_route_hides_the_reason_a_row_is_closed(async_session, client):
    """`ManualFactRowNotOpen` subclasses ValueError, so the handler order is load-bearing.

    Reorder the two `except` clauses and a barber pressing Save gets the internal sentence
    with staff and branch ids — the SPA prints `detail` verbatim.
    """
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    async_session.add(Staff(id=4, name='Barber', position='Барбер', company_id=1, fired=0, portal_user_id=4))
    await async_session.commit()

    async def override_access():
        return AccessContext.from_user(
            user_id=4,
            role='barber',
            portal_account_id=1,
            company_ids=[1],
            staff_id=4,
            staff_keys=((1, 4),),
        )

    app.dependency_overrides[dashboard_routes.get_dashboard_access] = override_access
    responses = {}
    for metric in ('reviews_fact', 'opz_fact'):
        responses[metric] = await client.post(
            f'/dashboard/plan/{metric}',
            json={
                'day': '2025-01-15',
                'company_id': 1,
                'items': [{'company_id': 1, 'staff_id': 4, 'value': 1}],
            },
        )

    for metric, response in responses.items():
        assert response.status_code == 400, metric
        assert response.json()['detail'] == 'Manual fact row is not open for entry', metric
        assert 'administrator' not in response.text, metric
    assert (await async_session.execute(select(ManualFactMetric))).scalars().all() == []


@pytest.mark.asyncio
async def test_manual_fact_service_refuses_a_foreign_row_without_the_router(async_session):
    """The service guard exists for callers that skip the router — so test it without one."""
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    async_session.add_all([
        Staff(id=2, name='Admin', position='Администратор', company_id=1, fired=0),
        Staff(id=3, name='Colleague', position='Администратор', company_id=1, fired=0),
    ])
    await async_session.commit()

    with pytest.raises(ValueError, match='not editable by this user'):
        await manual_fact_editor.save_manual_facts(
            async_session,
            '2025-01-15',
            dashboard_service.REVIEWS_QTY_CODE,
            1,
            None,
            [{'company_id': 1, 'staff_id': 3, 'value': 9}],
            allowed_company_ids=[1],
            force_allowed=True,
            allowed_staff_keys=frozenset({(1, 2)}),
            actor_user_id=100,
            portal_account_id=None,
        )
    assert (await async_session.execute(select(ManualFactMetric))).scalars().all() == []

    saved = await manual_fact_editor.save_manual_facts(
        async_session,
        '2025-01-15',
        dashboard_service.REVIEWS_QTY_CODE,
        1,
        None,
        [{'company_id': 1, 'staff_id': 2, 'value': 9}],
        allowed_company_ids=[1],
        force_allowed=True,
        allowed_staff_keys=frozenset({(1, 2)}),
        actor_user_id=100,
        portal_account_id=None,
    )
    assert [row['staff_id'] for row in saved['rows']] == [2]


@pytest.mark.asyncio
async def test_manual_fact_entry_keys_skip_a_barber(async_session):
    """Tab visibility: a barber has nothing to enter, both manual metrics are administrator ones."""
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    async_session.add_all([
        Staff(id=2, name='Admin', position='Администратор', company_id=1, fired=0, portal_user_id=2),
        Staff(id=3, name='Barber', position='Барбер', company_id=1, fired=0, portal_user_id=3),
    ])
    await async_session.commit()

    assert await manual_fact_editor.manual_fact_entry_keys(async_session, ((1, 2),)) == frozenset({(1, 2)})
    assert await manual_fact_editor.manual_fact_entry_keys(async_session, ((1, 3),)) == frozenset()
    assert await manual_fact_editor.manual_fact_entry_keys(async_session, ()) == frozenset()

    # A value left behind by someone who is no longer an administrator keeps the tabs open,
    # otherwise it could never be seen or cleared. Either metric counts — the flag is one.
    async_session.add(
        ManualFactMetric(
            period_start=date(2025, 1, 1),
            period_end=date(2025, 1, 31),
            company_id=1,
            staff_id=3,
            metric_code='opz_qty',
            value=2.0,
            source='dashboard',
            updated_at=datetime(2025, 2, 1),
        )
    )
    await async_session.commit()
    assert await manual_fact_editor.manual_fact_entry_keys(async_session, ((1, 3),)) == frozenset({(1, 3)})


@pytest.mark.asyncio
async def test_manual_opz_editor_totals_count_only_what_reports_count(async_session, client):
    """A value stored for a month the person was not an administrator stays editable.

    It must not be promised in the header total either — nothing else counts it.
    """
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    async_session.add_all([
        Staff(id=2, name='Admin', position='Администратор', company_id=1, fired=0),
        Staff(id=3, name='Barber', position='Барбер', company_id=1, fired=0),
        Staff(id=4, name='Barber without a value', position='Барбер', company_id=1, fired=0),
    ])
    await async_session.flush()
    async_session.add_all([
        ManualFactMetric(
            period_start=date(2025, 1, 15),
            period_end=date(2025, 1, 15),
            company_id=1,
            staff_id=2,
            metric_code='opz_qty',
            value=4.0,
            updated_at=datetime(2025, 1, 20, 10, 0, 0),
        ),
        ManualFactMetric(
            period_start=date(2025, 1, 15),
            period_end=date(2025, 1, 15),
            company_id=1,
            staff_id=3,
            metric_code='opz_qty',
            value=6.0,
            updated_at=datetime(2025, 1, 20, 10, 0, 0),
        ),
        ManualFactMetric(
            period_start=date(2025, 1, 15),
            period_end=date(2025, 1, 15),
            company_id=1,
            staff_id=4,
            metric_code='opz_qty',
            value=0.0,
            updated_at=datetime(2025, 1, 20, 10, 0, 0),
        ),
    ])
    await async_session.commit()

    editor_response = await client.get(
        '/dashboard/plan/opz_fact',
        params={'day': '2025-01-15', 'company_id': 1},
    )
    summary_response = await get_summary(
        client,
        params={'start_date': '2025-01-01', 'end_date': '2025-01-31', 'company_id': 1},
    )

    editor = editor_response.json()['data']
    rows = {row['staff_id']: row for row in editor['rows']}
    assert rows[2]['counted'] is True
    assert rows[3]['counted'] is False
    # The barber row keeps its stored value on screen so it can be cleared, but its
    # "total actual" cannot promise a number the reports drop.
    assert rows[3]['value'] == 6.0
    assert rows[3]['total_value'] == 0.0
    # The flag does not wait for a value: a row that could never count says so up front.
    assert rows[4]['value'] == 0.0
    assert rows[4]['counted'] is False
    assert editor['manual_total'] == 4.0
    assert editor['combined_total'] == 4.0
    assert editor['combined_total'] == summary_response.json()['data']['visit_metrics']['opz_qty']


@pytest.mark.asyncio
async def test_manual_review_facts_month_value_sums_the_daily_rows(async_session, client):
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    async_session.add(Staff(id=2, name='Admin', position='Администратор', company_id=1, fired=0))
    async_session.add_all([
        ManualFactMetric(
            period_start=day,
            period_end=day,
            company_id=1,
            staff_id=2,
            metric_code='reviews_qty',
            value=value,
            source='dashboard',
            updated_at=datetime(2025, 7, 5),
        )
        for day, value in (
            (date(2025, 5, 31), 50.0),
            (date(2025, 6, 1), 1.0),
            (date(2025, 6, 2), 2.0),
            (date(2025, 6, 3), 3.0),
            (date(2025, 6, 4), 4.0),
            (date(2025, 7, 1), 70.0),
        )
    ])
    await async_session.commit()

    before = await client.get('/dashboard/plan/reviews_fact', params={'day': '2025-06-03', 'company_id': 1})
    save_response = await client.post(
        '/dashboard/plan/reviews_fact',
        json={
            'day': '2025-06-03',
            'company_id': 1,
            'items': [{'company_id': 1, 'staff_id': 2, 'value': 7, 'previous_value': 3}],
        },
    )
    empty_day = await client.get('/dashboard/plan/reviews_fact', params={'day': '2025-06-10', 'company_id': 1})
    plan_by_window = {}
    for window in (('2025-06-03', '2025-06-03'), ('2025-06-04', '2025-06-04'), ('2025-06-01', '2025-06-30')):
        response = await client.get(
            '/dashboard/widget/plan_fact',
            params={'start_date': window[0], 'end_date': window[1], 'company_id': 1},
        )
        plan_by_window[window] = {
            cell['code']: cell['fact'] for cell in response.json()['data']['parent_group']['metrics']
        }

    before_data = before.json()['data']
    assert (before_data['day'], before_data['month'], before_data['period']) == (
        '2025-06-03', '2025-06', {'start': '2025-06-03', 'end': '2025-06-03'}
    )
    # The month sums June's daily rows only: neither 31 May nor 1 July.
    before_row = before_data['rows'][0]
    assert (before_row['value'], before_row['month_value'], before_row['legacy_month_value']) == (3.0, 10.0, None)
    assert (before_data['total_value'], before_data['month_total_value']) == (3.0, 10.0)

    assert save_response.status_code == 200
    saved_row = save_response.json()['data']['rows'][0]
    assert (saved_row['value'], saved_row['month_value']) == (7.0, 14.0)

    # A day nobody entered stays empty, not zero, while the month total still shows.
    empty_row = empty_day.json()['data']['rows'][0]
    assert (empty_row['value'], empty_row['month_value'], empty_row['editable']) == (None, 14.0, True)

    # Saving the 3rd rewrote that day only: the neighbours kept their values, the 3rd reaches Plan/fact.
    assert plan_by_window[('2025-06-03', '2025-06-03')]['reviews_qty'] == 7.0
    assert plan_by_window[('2025-06-04', '2025-06-04')]['reviews_qty'] == 4.0
    assert plan_by_window[('2025-06-01', '2025-06-30')]['reviews_qty'] == 14.0
    stored = (
        await async_session.execute(
            select(ManualFactMetric.period_start, ManualFactMetric.value)
            .where(ManualFactMetric.period_start >= date(2025, 6, 1), ManualFactMetric.period_start <= date(2025, 6, 4))
            .order_by(ManualFactMetric.period_start)
        )
    ).all()
    assert [(row.period_start, row.value) for row in stored] == [
        (date(2025, 6, 1), 1.0), (date(2025, 6, 2), 2.0), (date(2025, 6, 3), 7.0), (date(2025, 6, 4), 4.0)
    ]


@pytest.mark.asyncio
async def test_manual_review_facts_period_validation(async_session, client):
    async_session.add(Group(id=1, title='G1'))
    async_session.add(Company(id=1, title='Salon', group_id=1))
    async_session.add(Staff(id=2, name='Admin', position='Администратор', company_id=1, fired=0))
    await async_session.commit()

    invalid_day_response = await client.get(
        '/dashboard/plan/reviews_fact',
        params={'day': '2025-06', 'company_id': 1},
    )
    negative_response = await client.post(
        '/dashboard/plan/reviews_fact',
        json={
            'day': '2025-06-15',
            'company_id': 1,
            'items': [{'company_id': 1, 'staff_id': 2, 'value': -1}],
        },
    )
    zero_response = await client.post(
        '/dashboard/plan/reviews_fact',
        json={
            'day': '2025-06-15',
            'company_id': 1,
            'items': [{'company_id': 1, 'staff_id': 2, 'value': 0}],
        },
    )

    assert invalid_day_response.status_code == 400
    assert negative_response.status_code == 400
    assert zero_response.status_code == 200
    zero_row = zero_response.json()['data']['rows'][0]
    assert zero_row['value'] == 0.0
    assert 'values' not in zero_row


@pytest.mark.asyncio
@pytest.mark.parametrize('call, rows', [
    pytest.param({}, [{'company_id': 1, 'value': 9}], id='no_staff_id'),
    pytest.param({}, [{'company_id': 'x', 'staff_id': 2, 'value': 9}], id='company_id_not_a_number'),
    pytest.param(
        {'company_id': 1}, [{'company_id': 2, 'staff_id': 5, 'value': 9}], id='other_company_than_the_selected_one'
    ),
    pytest.param(
        {'allowed_company_ids': [1]}, [{'company_id': 2, 'staff_id': 5, 'value': 9}], id='company_outside_the_allowed'
    ),
])
async def test_manual_fact_service_refuses_a_row_outside_the_selection_without_the_router(async_session, call, rows):
    """The router's models and scope checks stop these; another caller of the service still gets the whole batch
    refused, including the valid row in front of the bad one."""
    async_session.add_all([Group(id=1, title='G1'), Company(id=1, title='Salon', group_id=1)])
    await async_session.flush()
    async_session.add_all([
        Company(id=2, title='Other', group_id=1),
        Staff(id=2, name='Admin', position='Администратор', company_id=1, fired=0),
        Staff(id=5, name='Elsewhere', position='Администратор', company_id=2, fired=0),
    ])
    await async_session.commit()

    with pytest.raises(ValueError):
        await manual_fact_editor.save_manual_facts(
            async_session,
            '2025-01-15',
            dashboard_service.REVIEWS_QTY_CODE,
            call.get('company_id'),
            None,
            [{'company_id': 1, 'staff_id': 2, 'value': 4}, *rows],
            allowed_company_ids=call.get('allowed_company_ids'),
            actor_user_id=100,
            portal_account_id=None,
        )

    assert (await async_session.execute(select(ManualFactMetric))).scalars().all() == []


@pytest.mark.asyncio
async def test_saving_no_manual_fact_rows_writes_nothing_and_returns_the_editor(async_session):
    """A smoke test of the empty batch: it cannot tell the early return from the full path (that is an optimisation).

    It catches an empty save that drops the editor from its answer or writes a value or an audit event.
    """
    async_session.add_all([Group(id=1, title='G1'), Company(id=1, title='Salon', group_id=1)])
    await async_session.flush()
    async_session.add(Staff(id=2, name='Admin', position='Администратор', company_id=1, fired=0))
    await async_session.commit()

    saved = await manual_fact_editor.save_manual_facts(
        async_session,
        '2025-01-15',
        dashboard_service.REVIEWS_QTY_CODE,
        1,
        None,
        [],
        allowed_company_ids=[1],
        force_allowed=True,
        actor_user_id=100,
        portal_account_id=None,
    )

    assert [(row['staff_id'], row['value']) for row in saved['rows']] == [(2, None)]
    assert (await async_session.execute(select(ManualFactMetric))).scalars().all() == []
    assert (await async_session.execute(
        select(PortalAuditEvent).where(PortalAuditEvent.action == 'manual_fact.updated')
    )).scalars().all() == []


@pytest.mark.asyncio
async def test_a_failing_audit_write_takes_the_manual_fact_with_it(async_session, monkeypatch):
    """The audit row and the value share one transaction: no value may stay without its audit trail."""
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Salon', group_id=1),
        Staff(id=20, name='Admin', position='Администратор', company_id=1, fired=0),
    ])
    await async_session.commit()

    async def broken_audit(*args, **kwargs):
        raise RuntimeError('audit is down')

    monkeypatch.setattr(manual_fact_editor, 'log_portal_audit', broken_audit)
    row = {'company_id': 1, 'staff_id': 20, 'value': 4, 'previous_value': None}
    with pytest.raises(RuntimeError):
        await manual_fact_editor.save_manual_facts(
            async_session, '2025-08-31', dashboard_service.OPZ_QTY_CODE, 1, None, [row],
            allowed_company_ids=[1], force_allowed=True, actor_user_id=None, portal_account_id=None,
        )
    await async_session.rollback()

    assert (await async_session.execute(select(ManualFactMetric))).scalars().all() == []
