"""One employee, one plan category per month: the same answer from every reader, in whatever order the rows come.

The category (administrator or barber) comes from the plan rows of the month, three readers ask for it
(`administrator_role_periods_by_company`, `admin_staff_ids_by_company`, the Plan/fact rows), and SQL gives the rows in
no order. Rows that disagree get there from outside the editor (the old sheet): the readers settle it by one order
(`plan_row_recency`), and a save never leaves such a disagreement behind.
"""

from datetime import date, datetime
from types import SimpleNamespace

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
        # Codes of the editor's inputs; the unit test below pins the tie for every order the rows can arrive in.
        async_session.add(_metric_row(10, category, at, ('avg_check_total', 'clients')[number]))
        await async_session.flush()
    await async_session.commit()

    _, inputs, _ = await plan_settings._plan_settings_snapshot(async_session, START, END, [1])

    assert inputs[10].staff_category == expected
    assert (await _readers_say_administrator(async_session, 10)) == _everyone(expected == 'administrator')


def _plan_row(identifier, category, at, *, staff_id=10, company_id=1):
    return SimpleNamespace(
        id=identifier, company_id=company_id, staff_id=staff_id, staff_category=category, updated_at=at
    )


@pytest.mark.parametrize('arrival', ['stored order', 'reversed'])
@pytest.mark.parametrize(
    ('metric_rows', 'input_rows', 'expected'),
    [
        # Newest `updated_at`, whatever the id.
        ([_plan_row(2, 'barber', OLDER), _plan_row(1, 'administrator', NEWER)], [], 'administrator'),
        # At one moment the higher id.
        ([_plan_row(1, 'administrator', NEWER), _plan_row(2, 'barber', NEWER)], [], 'barber'),
        # A plan row beats an input row, whichever is newer.
        ([_plan_row(1, 'barber', OLDER)], [_plan_row(9, 'administrator', NEWER)], 'barber'),
        # A row without a category, or with one the plan does not know, names nobody.
        ([_plan_row(3, None, NEWER), _plan_row(4, 'unknown', NEWER), _plan_row(1, 'barber', OLDER)], [], 'barber'),
    ],
    ids=['newest moment', 'later id on a tie', 'plan row over input row', 'rows without a category do not vote'],
)
def test_the_category_of_the_month_does_not_depend_on_the_order_the_rows_arrive_in(
    arrival, metric_rows, input_rows, expected
):
    """Catches a reader that takes the first or the last row it is handed: SQLite hands rows back in the order they
    were stored, so only a test that feeds the rows in both orders tells the id from the arrival."""
    if arrival == 'reversed':
        metric_rows, input_rows = metric_rows[::-1], input_rows[::-1]

    assert staff_roles.newest_plan_categories(input_rows, metric_rows) == {(1, 10): expected}


def test_a_plan_row_filed_under_another_branch_names_nobody_in_this_one():
    """Catches the category of an employee read from a row of another branch (a mis-filed sheet row): the roles key
    plan rows by branch too, and two readers must not disagree about whose row it is."""
    stray = _plan_row(1, 'administrator', NEWER, company_id=2)

    assert staff_roles.newest_plan_categories([], [stray, _plan_row(2, 'barber', OLDER)]) == {
        (1, 10): 'barber', (2, 10): 'administrator',
    }


@pytest.mark.asyncio
async def test_a_stray_row_of_another_branch_does_not_make_the_editors_see_an_administrator(async_session):
    """Catches the editors' administrator set counting a plan row filed under another branch: the monthly roles
    ignore it, so the same person would be an administrator in the editor and not in the report."""
    await _seed_people(async_session)
    async_session.add(Company(id=2, title='B', group_id=1, portal_account_id=1))
    await async_session.flush()
    async_session.add(PlanMetric(
        period_start=START, period_end=END, company_id=2, staff_id=10, staff_category='administrator',
        metric_code='clients', value=10.0, source=SHEET, updated_at=NEWER,
    ))
    await async_session.commit()

    editors = await staff_roles.admin_staff_ids_by_company(async_session, START, END, [1, 2])
    roles = await staff_roles.administrator_role_periods_by_company(async_session, START, END, [1, 2])

    assert 10 not in editors[1]
    assert 10 not in roles[1]


@pytest.mark.asyncio
@pytest.mark.parametrize('sheet', ['administrator', 'barber'])
async def test_a_new_staff_row_with_nothing_typed_keeps_the_category_the_sheet_gave(async_session, freeze_now, sheet):
    """Catches a save turning a person into the other category because the editor offered the default of his
    position: with no input saved there is no decision of the dashboard to override the sheet with, and every report
    would change who is an administrator."""
    person = STAFF_PAYLOAD[OTHER[sheet]]  # the position says the opposite of the sheet
    staff_id = person['staff_id']
    await _seed_people(async_session)
    async_session.add(_metric_row(staff_id, sheet, OLDER, code='revenue'))
    await async_session.commit()
    before = await _readers_say_administrator(async_session, staff_id)
    assert before == _everyone(sheet == 'administrator')
    freeze_now(SAVED_AT)

    await save_plan_settings(async_session, MONTH, [BRANCH], [person], actor_user_id=None, portal_account_id=None)

    async_session.expire_all()
    saved_input = (await async_session.execute(
        select(PlanStaffInput.staff_category).where(PlanStaffInput.staff_id == staff_id)
    )).scalar_one()
    sheet_row = (await async_session.execute(
        select(PlanMetric.staff_category, PlanMetric.value).where(
            PlanMetric.staff_id == staff_id, PlanMetric.metric_code == 'revenue'
        )
    )).one()
    assert saved_input == sheet_row.staff_category == sheet
    assert await _readers_say_administrator(async_session, staff_id) == before


@pytest.mark.asyncio
async def test_a_new_staff_row_with_values_typed_decides_the_category_itself(async_session, freeze_now):
    """Catches the sheet category overriding a row the save writes values for: that row replaces the sheet rows
    of the person, so the category typed with it is the one every reader sees afterwards."""
    typed = {**STAFF_PAYLOAD['barber'], 'clients': 100, 'avg_check_total': 1000}
    await _seed_people(async_session)
    async_session.add(_metric_row(10, 'administrator', OLDER, code='revenue'))
    await async_session.commit()
    freeze_now(SAVED_AT)

    await save_plan_settings(async_session, MONTH, [BRANCH], [typed], actor_user_id=None, portal_account_id=None)

    async_session.expire_all()
    categories = await async_session.execute(select(PlanMetric.staff_category).where(PlanMetric.staff_id == 10))
    assert set(categories.scalars()) == {'barber'}
    assert await _readers_say_administrator(async_session, 10) == _everyone(False)


@pytest.mark.asyncio
async def test_the_editor_ignores_a_sheet_row_without_a_category_when_it_picks_one(async_session):
    """Catches a newer sheet row that names no category hiding the one that does: the roles and the editors skip
    it, so the editor would show the position's default where the reports say otherwise."""
    await _seed_people(async_session)
    async_session.add_all([
        _metric_row(10, 'administrator', OLDER, code='avg_check_total'),
        _metric_row(10, None, NEWER, code='clients'),
    ])
    await async_session.commit()

    _, inputs, _ = await plan_settings._plan_settings_snapshot(async_session, START, END, [1])

    assert inputs[10].staff_category == 'administrator'
    assert await _readers_say_administrator(async_session, 10) == _everyone(True)


@pytest.mark.asyncio
async def test_a_new_staff_row_with_nothing_typed_takes_the_newest_sheet_category(async_session, freeze_now):
    """Catches the oldest of the sheet rows deciding: the readers go by the newest, and the save must leave the
    month as they read it, every row under that one category."""
    person = STAFF_PAYLOAD['administrator']  # the default of the position, against the newest sheet row
    await _seed_people(async_session)
    async_session.add_all([
        _metric_row(20, 'administrator', OLDER, code='revenue'),
        _metric_row(20, 'barber', NEWER, code='opz_qty'),
    ])
    await async_session.commit()
    freeze_now(SAVED_AT)

    await save_plan_settings(async_session, MONTH, [BRANCH], [person], actor_user_id=None, portal_account_id=None)

    async_session.expire_all()
    rows = (await async_session.execute(
        select(PlanMetric.staff_category).where(PlanMetric.staff_id == 20)
    )).scalars().all()
    saved_input = (await async_session.execute(
        select(PlanStaffInput.staff_category).where(PlanStaffInput.staff_id == 20)
    )).scalar_one()
    assert set(rows) == {saved_input} == {'barber'}
    assert await _readers_say_administrator(async_session, 20) == _everyone(False)


@pytest.mark.asyncio
async def test_the_newest_sheet_category_is_the_one_adopted_whatever_order_the_rows_were_stored_in(
    async_session, freeze_now
):
    """Catches the foreign rows being read in no order: the adopted category would be the last row the database
    returned, not the newest, and the older row stored later is the one that wins on a plain read of the table."""
    person = STAFF_PAYLOAD['administrator']
    await _seed_people(async_session)
    async_session.add(_metric_row(20, 'barber', NEWER, code='revenue'))
    await async_session.flush()
    async_session.add(_metric_row(20, 'administrator', OLDER, code='opz_qty'))
    await async_session.commit()
    freeze_now(SAVED_AT)

    await save_plan_settings(async_session, MONTH, [BRANCH], [person], actor_user_id=None, portal_account_id=None)

    async_session.expire_all()
    saved_input = (await async_session.execute(
        select(PlanStaffInput.staff_category).where(PlanStaffInput.staff_id == 20)
    )).scalar_one()
    assert saved_input == 'barber'


@pytest.mark.asyncio
async def test_a_sheet_row_without_a_category_is_not_adopted(async_session, freeze_now):
    """Catches the newest sheet row naming no category being adopted as the category of the person: the column
    takes none, and the save would fail instead of keeping the category the older rows give."""
    person = STAFF_PAYLOAD['administrator']
    await _seed_people(async_session)
    async_session.add_all([
        _metric_row(20, 'barber', OLDER, code='revenue'),
        _metric_row(20, None, NEWER, code='opz_qty'),
    ])
    await async_session.commit()
    freeze_now(SAVED_AT)

    await save_plan_settings(async_session, MONTH, [BRANCH], [person], actor_user_id=None, portal_account_id=None)

    async_session.expire_all()
    saved_input = (await async_session.execute(
        select(PlanStaffInput.staff_category).where(PlanStaffInput.staff_id == 20)
    )).scalar_one()
    assert saved_input == 'barber'


@pytest.mark.asyncio
async def test_a_sheet_row_of_another_branch_is_not_adopted(async_session, freeze_now):
    """Catches a plan row filed under another branch deciding the category of an employee of this one: no reader
    counts it for him, so a new empty row must keep the default of his position."""
    person = STAFF_PAYLOAD['barber']
    await _seed_people(async_session)
    async_session.add(Company(id=2, title='B', group_id=1, portal_account_id=1))
    await async_session.flush()
    async_session.add(PlanMetric(
        period_start=START, period_end=END, company_id=2, staff_id=10, staff_category='administrator',
        metric_code='revenue', value=10.0, source=SHEET, updated_at=NEWER,
    ))
    await async_session.commit()
    freeze_now(SAVED_AT)

    await save_plan_settings(
        async_session, MONTH, [BRANCH, {'company_id': 2, 'group_pcts': {}}], [person],
        actor_user_id=None, portal_account_id=None,
    )

    async_session.expire_all()
    saved_input = (await async_session.execute(
        select(PlanStaffInput.staff_category).where(PlanStaffInput.staff_id == 10)
    )).scalar_one()
    assert saved_input == 'barber'


@pytest.mark.asyncio
async def test_an_input_built_from_sheet_rows_decides_nothing_against_the_sheet(async_session, freeze_now):
    """Catches a plain save turning a person into the other category when the editor's own category came from
    sheet rows that name none (the position's default instead): the roles and the editors go by the newest sheet row
    that does, and the save must leave them as they were."""
    await _seed_people(async_session)
    async_session.add_all([
        # An input code, but no category: the editor falls back to the position and offers a barber.
        _metric_row(10, None, OLDER, code='reviews_qty'),
        _metric_row(10, 'administrator', NEWER, code='revenue'),
    ])
    await async_session.commit()
    before = await _readers_say_administrator(async_session, 10)
    assert before == _everyone(True)
    freeze_now(SAVED_AT)
    _, inputs, _ = await plan_settings._plan_settings_snapshot(async_session, START, END, [1])
    shown = {
        'company_id': 1, 'staff_id': 10, 'staff_category': inputs[10].staff_category,
        'reviews_qty': inputs[10].reviews_qty,
    }
    assert shown['staff_category'] == 'barber'

    await save_plan_settings(async_session, MONTH, [BRANCH], [shown], actor_user_id=None, portal_account_id=None)

    async_session.expire_all()
    assert await _readers_say_administrator(async_session, 10) == before
