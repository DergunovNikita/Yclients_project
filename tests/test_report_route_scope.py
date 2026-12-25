"""`GET /dashboard/reports/data`: who and which branch a report may be asked about, and in what order it refuses.

The route resolves its branch and staff filters like every widget does, and checks the compared person on its own.
The order of refusals is a contract: a bad list, then the report itself, then its branch and people.
"""

from datetime import datetime

import pytest
import pytest_asyncio

import dashboard_routes
from api import app
from auth_scope import FINANCIALS_DENIED_DETAIL, AccessContext
from models import Company, Group, PortalAccount, Staff

PATH = '/dashboard/reports/data'
PERIOD = {'start_date': '2026-03-01', 'end_date': '2026-03-31'}
REPORT = {'report_id': 'bookings_dynamics', **PERIOD}
OWN, COLLEAGUE, OTHER_BRANCH, NOT_ASSIGNED, NOBODY = 5, 6, 9, 12, 999


@pytest_asyncio.fixture
async def world(async_session):
    """Branch 1 with two barbers, branches 2 and 3 of the same tenant with one barber each."""
    async_session.add_all([
        Group(id=1, title='G'),
        PortalAccount(id=1, label='Tenant', created_at=datetime(2026, 1, 1)),
        Company(id=1, title='Alpha', group_id=1),
        Company(id=2, title='Beta', group_id=1),
        Company(id=3, title='Gamma', group_id=1),
    ])
    await async_session.flush()
    async_session.add_all([
        Staff(id=OWN, name='Own', position='Барбер', company_id=1),
        Staff(id=COLLEAGUE, name='Colleague', position='Барбер', company_id=1),
        Staff(id=OTHER_BRANCH, name='Elsewhere', position='Барбер', company_id=2),
        Staff(id=NOT_ASSIGNED, name='Unassigned', position='Барбер', company_id=3),
    ])
    await async_session.commit()
    return async_session


def _login(role='manager', company_ids=(1,), **extra):
    ctx = AccessContext.from_user(
        user_id=1, role=role, portal_account_id=1, company_ids=list(company_ids), **extra
    )
    app.dependency_overrides[dashboard_routes.get_dashboard_access] = lambda: ctx


def _barber():
    _login('barber', staff_id=OWN, staff_keys=((1, OWN),))


@pytest.mark.asyncio
@pytest.mark.parametrize('login, extra, person, status', [
    (lambda: _login('manager'), {}, OTHER_BRANCH, 400),
    (lambda: _login('manager', (1, 2)), {}, NOT_ASSIGNED, 400),
    (lambda: _login('manager', (1, 2, 3)), {'company_ids': '1,2'}, NOT_ASSIGNED, 400),
    (lambda: _login('owner', (1, 2)), {'company_id': 1}, OTHER_BRANCH, 400),
    (lambda: _login('owner', (1, 2)), {'company_ids': '1,2'}, NOBODY, 400),
    (_barber, {}, COLLEAGUE, 403),
], ids=[
    'outside_the_only_branch', 'outside_the_branches_of_the_role', 'outside_the_chosen_group',
    'outside_the_chosen_branch', 'unknown_person', 'colleague_of_a_personal_role',
])
async def test_a_compared_person_is_refused_exactly_like_a_selected_one(world, client, login, extra, person, status):
    login()

    selected = await client.get(PATH, params={**REPORT, **extra, 'staff_id': person})
    compared = await client.get(PATH, params={**REPORT, **extra, 'compare_staff_id': person})

    assert (selected.status_code, compared.status_code) == (status, status)


@pytest.mark.asyncio
async def test_a_person_inside_the_scope_can_be_compared_with(world, client):
    _login('owner', (1, 2))

    one_branch = await client.get(PATH, params={**REPORT, 'company_id': 1, 'compare_staff_id': COLLEAGUE})
    both = await client.get(PATH, params={**REPORT, 'company_ids': '1,2', 'compare_staff_id': OTHER_BRANCH})
    _barber()
    oneself = await client.get(PATH, params={**REPORT, 'compare_staff_id': OWN})

    assert [response.status_code for response in (one_branch, both, oneself)] == [200, 200, 200]


@pytest.mark.asyncio
@pytest.mark.parametrize('broken', [
    {'company_ids': 'abc'},
    {'staff_id': OWN, 'staff_ids': f'{OWN},{COLLEAGUE}'},
    {'company_id': 1, 'company_ids': '1,2'},
], ids=['not_a_list', 'staff_twice', 'branch_twice'])
@pytest.mark.parametrize('report_id', ['bookings_dynamics', 'no_such_report', 'report_usage'])
async def test_a_broken_filter_list_is_refused_before_the_report_is_looked_at(world, client, broken, report_id):
    """A malformed list is a 400 whatever the report: an unknown one, and the usage log that reads no branches."""
    _login('platform_admin', (1, 2))

    response = await client.get(PATH, params={**PERIOD, 'report_id': report_id, **broken})

    assert response.status_code == 400
    assert response.json()['detail'] != 'unknown report_id'


@pytest.mark.asyncio
async def test_the_report_is_judged_before_the_branch_and_the_people_it_is_asked_about(world, client):
    foreign = {'company_id': 2, 'staff_id': NOBODY}
    _login('manager', money_metrics=frozenset())

    unknown = await client.get(PATH, params={**PERIOD, 'report_id': 'no_such_report', **foreign})
    closed = await client.get(PATH, params={**PERIOD, 'report_id': 'financial_overview', **foreign})
    granularity = await client.get(PATH, params={**REPORT, 'granularity': 'quarter', **foreign})
    branch = await client.get(PATH, params={**REPORT, **foreign})

    assert (unknown.status_code, unknown.json()['detail']) == (400, 'unknown report_id')
    assert (closed.status_code, closed.json()['detail']) == (403, FINANCIALS_DENIED_DETAIL)
    assert granularity.status_code == 400
    assert (branch.status_code, branch.json()['detail']) == (403, 'Branch not allowed')


@pytest.mark.asyncio
async def test_the_usage_log_reads_no_branches_so_it_refuses_none(world, client):
    _login('platform_admin', (1, 2))

    response = await client.get(PATH, params={**PERIOD, 'report_id': 'report_usage', 'company_id': 777})

    assert response.status_code == 200


@pytest.mark.asyncio
async def test_a_branch_outside_the_scope_is_refused_before_the_comparison_window_is_judged(world, client):
    _login('manager')
    half_a_window = {'compare_start_date': '2026-02-01'}

    foreign = await client.get(PATH, params={**REPORT, 'company_id': 2, **half_a_window})
    own = await client.get(PATH, params={**REPORT, **half_a_window})

    assert (foreign.status_code, own.status_code) == (403, 400)


@pytest.mark.asyncio
@pytest.mark.parametrize('person', ['staff_id', 'compare_staff_id'])
async def test_an_unknown_person_is_named_before_a_broken_comparison_window(world, client, person):
    """Two mistakes in one request: the person is named first, because the shared resolver runs before the window."""
    _login('manager')

    response = await client.get(PATH, params={**REPORT, person: NOBODY, 'compare_start_date': '2026-02-01'})

    assert (response.status_code, response.json()['detail']) == (400, f'unknown {person}')
