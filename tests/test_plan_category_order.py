"""One employee, one plan category per month: the same answer from every reader, in whatever order the rows come.

The category (administrator or barber) comes from the plan rows of the month, three readers ask for it
(`administrator_role_periods_by_company`, `admin_staff_ids_by_company`, the Plan/fact rows), and SQL gives the rows in
no order. Rows that disagree get there from outside the editor (the old sheet): the readers settle it by one order
(`plan_row_recency`), and a save never leaves such a disagreement behind.
"""

from datetime import date, datetime

import pytest
from sqlalchemy import select

import dashboard_service
import plan_settings
import staff_roles
from models import Company, Group, PlanMetric, PlanStaffInput, Staff
from plan_settings import save_plan_settings

MONTH = '2025-01'
START, END = date(2025, 1, 1), date(2025, 1, 31)
OLDER, NEWER = datetime(2025, 1, 5, 12), datetime(2025, 1, 6, 12)
SAVED_AT = datetime(2025, 3, 1, 9, 0)
BRANCH = {'company_id': 1, 'cosmo_pct': 5, 'opz_pct': 20, 'cosmo_price': 300, 'group_pcts': {}}
# Nothing typed: the saved input is the same, so the employee is not edited and the sheet rows stay.
STAFF_PAYLOAD = {
    'barber': {'company_id': 1, 'staff_id': 10, 'staff_category': 'barber'},
    'administrator': {'company_id': 1, 'staff_id': 20, 'staff_category': 'administrator'},
}
OTHER = {'barber': 'administrator', 'administrator': 'barber'}
SHEET = 'google_sheet'


async def _seed_people(db):
    db.add_all([
        Group(id=1, title='G'),
        Company(id=1, title='A', group_id=1, portal_account_id=1),
        # The position says the opposite of the plan rows of the tests below, so only the plan decides.
        Staff(id=10, name='Barber 10', position='Барбер', company_id=1),
        Staff(id=20, name='Admin 20', position='Администратор', company_id=1),
    ])
    await db.flush()


def _metric_row(staff_id, category, at, code='clients', source=SHEET):
    return PlanMetric(
        period_start=START, period_end=END, company_id=1, staff_id=staff_id, staff_category=category,
        metric_code=code, value=10.0, source=source, updated_at=at,
    )


def _input_row(staff_id, category, at):
    return PlanStaffInput(
        period_start=START, period_end=END, company_id=1, staff_id=staff_id, staff_category=category, updated_at=at,
    )


async def _readers_say_administrator(db, staff_id: int) -> dict[str, bool]:
    """Each reader's verdict on one employee, the monthly roles and the plan rows asked afresh."""
    db.info.clear()
    roles = await staff_roles.administrator_role_periods_by_company(db, START, END, [1])
    editors = await staff_roles.admin_staff_ids_by_company(db, START, END, [1])
    _, plan_categories = await dashboard_service._plan_metric_components_by_staff(db, START, END, 1, [staff_id])
    return {
        'monthly roles': staff_id in roles[1],
        'editors': staff_id in editors[1],
        'plan/fact rows': plan_categories.get(staff_id) == 'administrator',
    }


def _everyone(verdict: bool) -> dict[str, bool]:
    return {'monthly roles': verdict, 'editors': verdict, 'plan/fact rows': verdict}


# (kind, category, moment) in the order the rows are stored, so the later one has the higher id.
ORDER_CASES = {
    'the newest row wins though it was stored first': (
        [('metric', 'administrator', NEWER), ('metric', 'barber', OLDER)], True,
    ),
    'the newest row wins though it was stored first (the other way round)': (
        [('metric', 'barber', NEWER), ('metric', 'administrator', OLDER)], False,
    ),
    'at one moment the row stored later wins': (
        [('metric', 'administrator', NEWER), ('metric', 'barber', NEWER)], False,
    ),
    'at one moment the row stored later wins (the other way round)': (
        [('metric', 'barber', NEWER), ('metric', 'administrator', NEWER)], True,
    ),
    'a saved plan row beats an input row, newer or not': (
        [('input', 'administrator', NEWER), ('metric', 'barber', OLDER)], False,
    ),
    'a saved plan row beats an input row, newer or not (the other way round)': (
        [('input', 'barber', NEWER), ('metric', 'administrator', OLDER)], True,
    ),
}


@pytest.mark.asyncio
@pytest.mark.parametrize(('rows', 'administrator_wins'), ORDER_CASES.values(), ids=list(ORDER_CASES))
async def test_rows_that_disagree_on_the_category_are_settled_by_one_order_in_every_reader(
    async_session, rows, administrator_wins
):
    """Catches a reader that lets the row it happened to get last decide: the answer would follow the database
    (SQLite hands the rows back in storage order, PostgreSQL in none), and two screens could disagree about who is
    an administrator that month."""
    await _seed_people(async_session)
    for number, (kind, category, at) in enumerate(rows):
        # One row per code of an employee and month (a unique index), so each plan row gets a code of its own.
        code = ('clients', 'revenue')[number]
        async_session.add(_metric_row(10, category, at, code) if kind == 'metric' else _input_row(10, category, at))
        await async_session.flush()
    await async_session.commit()

    assert await _readers_say_administrator(async_session, 10) == _everyone(administrator_wins)


@pytest.mark.asyncio
@pytest.mark.parametrize('saved', ['administrator', 'barber'])
async def test_a_save_leaves_the_plan_naming_one_category_whatever_a_sheet_row_said(async_session, freeze_now, saved):
    """Catches a sheet row kept in another category than the one the save gives the employee: the month would name
    two, and which one a reader sees would depend on the order of its rows. The value of the sheet row stays."""
    person = STAFF_PAYLOAD[saved]
    staff_id = person['staff_id']
    await _seed_people(async_session)
    async_session.add_all([
        _input_row(staff_id, saved, OLDER),
        # A code the editor does not generate for this category, so nothing replaces the row.
        _metric_row(staff_id, OTHER[saved], OLDER, code='revenue'),
    ])
    await async_session.commit()
    assert await _readers_say_administrator(async_session, staff_id) == _everyone(saved == 'barber')
    freeze_now(SAVED_AT)

    await save_plan_settings(async_session, MONTH, [BRANCH], [person], actor_user_id=None, portal_account_id=None)

    async_session.expire_all()
    rows = (await async_session.execute(
        select(PlanMetric.staff_category, PlanMetric.metric_code, PlanMetric.source).where(
            PlanMetric.staff_id == staff_id
        )
    )).all()
    assert {row.staff_category for row in rows} == {saved}
    assert (saved, 'revenue', SHEET) in {tuple(row) for row in rows}
    assert await _readers_say_administrator(async_session, staff_id) == _everyone(saved == 'administrator')


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('rows', 'expected'),
    [
        ([('administrator', NEWER), ('barber', OLDER)], 'administrator'),
        ([('barber', NEWER), ('administrator', NEWER)], 'administrator'),
        ([('administrator', NEWER), ('barber', NEWER)], 'barber'),
    ],
    ids=['the newest row wins though it was stored first', 'at one moment the row stored later wins (administrator)',
         'at one moment the row stored later wins (barber)'],
)
async def test_the_editor_gives_a_sheet_only_month_the_category_of_the_same_winner(async_session, rows, expected):
    """Catches the editor choosing the category of a sheet-only month by the order the rows came in: it is what the
    save then pins on the employee, so it must be the category every reader sees for these rows."""
    await _seed_people(async_session)
    for number, (category, at) in enumerate(rows):
        # Codes of the editor's inputs, the later row's first in the index order: a tie must go by the id.
        async_session.add(_metric_row(10, category, at, ('avg_check_total', 'clients')[number]))
        await async_session.flush()
    await async_session.commit()

    _, inputs, _ = await plan_settings._plan_settings_snapshot(async_session, START, END, [1])

    assert inputs[10].staff_category == expected
    assert (await _readers_say_administrator(async_session, 10)) == _everyone(expected == 'administrator')
