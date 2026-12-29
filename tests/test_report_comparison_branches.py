"""Comparison of two windows names the branches whose facts do not span both.

The reporting window empties a branch's part of a window silently: a branch opened between the windows is then
"growth" of the network total, a branch that left is "decline". The comparison block lists such branches so the page
can say so.
"""

from datetime import date, datetime

import pytest
import pytest_asyncio

import dashboard_reports
from models import Appointment, Company, Group

NOW = datetime(2026, 9, 15, 12, 0)
AUGUST = (date(2026, 8, 1), date(2026, 8, 31))
JULY = (date(2026, 7, 1), date(2026, 7, 31))
AUGUST_2025 = (date(2025, 8, 1), date(2025, 8, 31))
OLD, NEW, LEFT, EMPTY = 1, 2, 3, 4


def _visit(visit_id, company_id, day, attendance=1):
    return Appointment(
        id=visit_id,
        external_id=9000 + visit_id,
        company_id=company_id,
        date=day,
        datetime=datetime.combine(day, datetime.min.time()).replace(hour=12),
        attendance=attendance,
    )


@pytest_asyncio.fixture
async def branches(async_session, freeze_now):
    """OLD works since 2024, NEW's first completed visit is 2026-07-20, LEFT ended 2026-08-10, EMPTY never worked."""
    freeze_now(NOW)
    async_session.add_all([
        Group(id=1, title='G'),
        Company(id=OLD, title='Old', group_id=1, reporting_start_date=date(2024, 1, 1)),
        # The window is configured earlier than the branch really started: the facts decide.
        Company(id=NEW, title='New', group_id=1, reporting_start_date=date(2026, 3, 1)),
        Company(id=LEFT, title='Left', group_id=1, reporting_end_date=date(2026, 8, 10)),
        Company(id=EMPTY, title='Empty', group_id=1),
    ])
    await async_session.flush()
    async_session.add_all([
        _visit(1, OLD, date(2024, 1, 5)),
        _visit(2, OLD, date(2026, 8, 5)),
        # Not facts of the branch: a booking that did not take place and a test record from before its window.
        _visit(3, NEW, date(2026, 6, 1), attendance=-1),
        _visit(6, NEW, date(2026, 1, 15)),
        _visit(4, NEW, date(2026, 7, 20)),
        _visit(5, LEFT, date(2023, 5, 5)),
    ])
    await async_session.commit()
    return async_session


async def _uneven(db, compare, **scope):
    scope.setdefault('allowed_company_ids', [OLD, NEW, LEFT, EMPTY])
    data = await dashboard_reports.fetch_report_data(
        db, 'service_combos', *AUGUST, compare_start=compare[0], compare_end=compare[1], **scope,
    )
    uneven = data['comparison'].get('uneven_branches', [])
    return {item['title']: (item['data_from'], item['data_to']) for item in uneven}


@pytest.mark.asyncio
async def test_branch_opened_inside_the_comparison_window_and_branch_that_left_are_named(branches):
    assert await _uneven(branches, JULY) == {'New': ('2026-07-20', None), 'Left': (None, '2026-08-10')}


@pytest.mark.asyncio
async def test_year_ago_names_the_branch_that_did_not_exist_then(branches):
    uneven = await _uneven(branches, AUGUST_2025)

    assert uneven['New'] == ('2026-07-20', None)
    assert 'Old' not in uneven and 'Empty' not in uneven


@pytest.mark.asyncio
async def test_branch_outside_both_windows_distorts_nothing_and_is_not_named(branches):
    """LEFT ended in August 2026: two windows of 2027 hold none of it on either side."""
    data = await dashboard_reports.fetch_report_data(
        branches, 'service_combos', date(2027, 2, 1), date(2027, 2, 28),
        compare_start=date(2027, 1, 1), compare_end=date(2027, 1, 31), allowed_company_ids=[OLD, LEFT],
    )

    assert 'uneven_branches' not in data['comparison']


@pytest.mark.asyncio
async def test_only_the_branches_of_the_request_are_named(branches):
    assert await _uneven(branches, JULY, company_id=OLD) == {}
    assert await _uneven(branches, JULY, allowed_company_ids=[OLD, NEW]) == {'New': ('2026-07-20', None)}
