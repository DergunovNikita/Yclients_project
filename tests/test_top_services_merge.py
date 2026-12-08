"""How the top-services list joins its two reads (units counted, revenue paid) and ranks the result.

The merge is pure: `_merge_top_services` gets rows with attributes and needs no database. The last two tests go through
`fetch_top_services` itself, so the wiring of the flags (`only_extra`, `group_by_staff`, `limit`) is held as well.
"""

from datetime import date, datetime
from types import SimpleNamespace

import pytest

import dashboard_service
from dashboard_service import _merge_top_services
from kpi_helpers import extra_service
from models import (
    AccountCatalog,
    Appointment,
    Company,
    FinancialTransaction,
    Group,
    Staff,
    Transaction,
)


def counted(group_key, title, sold, *, service_id=1, service_count=1, branch_count=1, **staff):
    return SimpleNamespace(
        group_key=group_key, service_id=service_id, service_title=title, sold=sold,
        service_count=service_count, branch_count=branch_count, **staff,
    )


def paid(group_key, title, revenue, *, service_id=1, service_count=1, branch_count=1, **staff):
    return SimpleNamespace(
        group_key=group_key, service_id=service_id, service_title=title, revenue=revenue,
        service_count=service_count, branch_count=branch_count, **staff,
    )


def merge(count_rows, paid_rows, *, group_by_staff=False, only_extra=False, limit=None):
    return _merge_top_services(
        count_rows, paid_rows, group_by_staff=group_by_staff, only_extra=only_extra, limit=limit
    )


def titles(rows):
    return [row['title'] for row in rows]


def test_a_service_only_counted_has_units_and_no_revenue():
    [row] = merge([counted('wax', 'Wax', 4, service_id=10)], [])

    assert (row['service_id'], row['title'], row['sold'], row['revenue']) == (10, 'Wax', 4, 0.0)


def test_a_service_only_paid_has_revenue_and_no_units():
    [row] = merge([], [paid('wax', 'Wax', 900.0, service_id=10)])

    assert (row['service_id'], row['title'], row['sold'], row['revenue']) == (10, 'Wax', 0, 900.0)


def test_a_service_in_both_reads_takes_the_title_from_the_count_and_the_larger_counts():
    [row] = merge(
        [counted('wax', 'From count', 4, service_id=10, service_count=2, branch_count=1)],
        [paid('wax', 'From payment', 900.0, service_id=99, service_count=3, branch_count=2)],
    )

    assert (row['service_id'], row['title']) == (10, 'From count')
    assert (row['sold'], row['revenue']) == (4, 900.0)
    # Either read may have seen more services or branches than the other: the larger is shown, not their sum.
    assert (row['service_count'], row['branch_count']) == (3, 2)


def test_a_missing_title_reads_as_empty_not_as_the_other_reads_title():
    [row] = merge([counted('wax', None, 4)], [paid('wax', 'Paid title', 900.0)])

    assert row['title'] == ''


def test_extra_only_lists_the_counted_keys_and_ignores_the_payment_counts():
    rows = merge(
        [counted('wax', 'Wax', 4, service_count=1, branch_count=1)],
        [
            paid('wax', 'Wax', 900.0, service_count=5, branch_count=4),
            paid('lonely', 'Paid only', 5000.0),
        ],
        only_extra=True,
    )

    assert titles(rows) == ['Wax']
    # The revenue still comes from the payments, the counts only from the counted rows.
    assert (rows[0]['revenue'], rows[0]['service_count'], rows[0]['branch_count']) == (900.0, 1, 1)


def test_the_plain_list_ranks_revenue_first_and_the_extra_list_units_first():
    count_rows = [counted('a', 'A', 1), counted('b', 'B', 9)]
    paid_rows = [paid('a', 'A', 500.0), paid('b', 'B', 100.0)]

    assert titles(merge(count_rows, paid_rows)) == ['A', 'B']
    assert titles(merge(count_rows, paid_rows, only_extra=True)) == ['B', 'A']


def test_services_tied_on_revenue_and_units_go_by_title_ascending_then_service_id():
    count_rows = [
        counted('z', 'Я', 1, service_id=1),
        counted('a', 'А', 1, service_id=2),
        counted('blank-high', '', 1, service_id=8),
        counted('blank-low', '', 1, service_id=3),
        counted('blank-none', '', 1, service_id=None),
    ]
    paid_rows = [paid(key, '', 100.0) for key in ('z', 'a', 'blank-high', 'blank-low', 'blank-none')]

    rows = merge(count_rows, paid_rows)

    # Blank titles first; a missing id reads as -1, so it leads the blanks.
    assert [(row['title'], row['service_id']) for row in rows] == [
        ('', None), ('', 3), ('', 8), ('А', 2), ('Я', 1),
    ]


def test_extra_services_tied_on_units_and_revenue_go_by_title_ascending():
    count_rows = [counted('z', 'Я', 2, service_id=1), counted('a', 'А', 2, service_id=2)]
    paid_rows = [paid('z', 'Я', 100.0), paid('a', 'А', 100.0)]

    assert titles(merge(count_rows, paid_rows, only_extra=True)) == ['А', 'Я']


def test_extra_services_tied_on_title_too_go_by_service_id():
    count_rows = [counted('b', 'Same', 2, service_id=7), counted('a', 'Same', 2, service_id=3)]
    paid_rows = [paid('b', 'Same', 100.0), paid('a', 'Same', 100.0)]

    rows = merge(count_rows, paid_rows, only_extra=True)

    assert [row['service_id'] for row in rows] == [3, 7]


def test_a_tie_on_the_primary_figure_is_broken_by_the_secondary_before_the_title():
    count_rows = [counted('a', 'А', 1), counted('z', 'Я', 5)]
    paid_rows = [paid('a', 'А', 100.0), paid('z', 'Я', 100.0)]

    assert titles(merge(count_rows, paid_rows)) == ['Я', 'А']


def test_the_limit_cuts_after_the_ranking_and_none_keeps_everything():
    count_rows = [counted(key, key, 1, service_id=index) for index, key in enumerate('abc')]
    paid_rows = [paid('a', 'a', 10.0), paid('b', 'b', 30.0), paid('c', 'c', 20.0)]

    assert titles(merge(count_rows, paid_rows, limit=2)) == ['b', 'c']
    assert titles(merge(count_rows, paid_rows, limit=None)) == ['b', 'c', 'a']
    assert merge(count_rows, paid_rows, limit=0) == []


def test_by_staff_a_service_of_two_masters_is_two_rows_each_with_its_own_figures():
    count_rows = [
        counted('wax', 'Wax', 2, staff_id=1, staff_name='Ann', company_title='Salon'),
        counted('wax', 'Wax', 5, staff_id=2, staff_name='Bob', company_title='Salon'),
    ]
    paid_rows = [
        paid('wax', 'Wax', 200.0, staff_id=1, staff_name='Ann', company_title='Salon'),
        paid('wax', 'Wax', 700.0, staff_id=2, staff_name='Bob', company_title='Salon'),
    ]

    rows = merge(count_rows, paid_rows, group_by_staff=True)

    assert [
        (row['staff_id'], row['staff_name'], row['company_title'], row['sold'], row['revenue']) for row in rows
    ] == [(2, 'Bob', 'Salon', 5, 700.0), (1, 'Ann', 'Salon', 2, 200.0)]


def test_by_staff_a_payment_of_one_master_does_not_join_the_count_of_another():
    rows = merge(
        [counted('wax', 'Wax', 2, staff_id=1, staff_name='Ann', company_title='Salon')],
        [paid('wax', 'Wax', 700.0, staff_id=2, staff_name='Bob', company_title='Salon')],
        group_by_staff=True,
    )

    assert {row['staff_id']: (row['sold'], row['revenue']) for row in rows} == {1: (2, 0.0), 2: (0, 700.0)}


async def _seed(async_session):
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Salon', group_id=1, portal_account_id=1),
        Staff(id=1, name='Ann', position='Барбер', company_id=1),
        Staff(id=2, name='Bob', position='Барбер', company_id=1),
        AccountCatalog(company_id=1, account_id=1, title='Наличные', updated_at=datetime(2025, 1, 1)),
        *extra_service(1, 11),
    ])
    await async_session.flush()
    for visit_id, staff_id in ((1, 1), (2, 2)):
        async_session.add(Appointment(
            id=visit_id, company_id=1, staff_id=staff_id, date=date(2025, 1, 10),
            datetime=datetime(2025, 1, 10, 12), attendance=1,
        ))
    await async_session.flush()
    # Services 10 and 12 tie on units and revenue under both masters; 11 is an extra service.
    for line_id, visit_id, service_id, units, revenue in (
        (1, 1, 10, 1, 100.0), (2, 1, 11, 2, 200.0), (3, 1, 12, 1, 100.0),
        (4, 2, 10, 1, 100.0), (5, 2, 11, 4, 300.0), (6, 2, 12, 1, 100.0),
    ):
        async_session.add_all([
            Transaction(
                id=line_id, appointment_id=visit_id, service_id=service_id, service_title=f'S{service_id}',
                amount=units, company_id=1,
            ),
            FinancialTransaction(
                id=line_id, company_id=1, account_id=1, record_id=visit_id, sold_item_id=service_id,
                sold_item_type='service', master_id=visit_id, date=datetime(2025, 1, 10, 12), amount=revenue,
            ),
        ])
    await async_session.commit()


WINDOW = (date(2025, 1, 1), date(2025, 1, 31))


@pytest.mark.asyncio
async def test_tied_services_come_out_title_ascending_and_the_limit_cuts_at_the_boundary(async_session):
    await _seed(async_session)

    everything = await dashboard_service.fetch_top_services(async_session, *WINDOW, company_id=1, limit=None)
    cut = await dashboard_service.fetch_top_services(async_session, *WINDOW, company_id=1, limit=2)

    assert [(row['title'], row['sold'], row['revenue']) for row in everything] == [
        ('S11', 6, 500.0), ('S10', 2, 200.0), ('S12', 2, 200.0),
    ]
    assert titles(cut) == ['S11', 'S10']


@pytest.mark.asyncio
async def test_by_staff_the_rows_add_up_to_the_unsplit_list(async_session):
    """Splitting by master moves figures between rows, never the total (the Overview's service revenue)."""
    await _seed(async_session)

    plain = await dashboard_service.fetch_top_services(async_session, *WINDOW, company_id=1, limit=None)
    by_staff = await dashboard_service.fetch_top_services(
        async_session, *WINDOW, company_id=1, limit=None, group_by_staff=True
    )

    assert len(by_staff) == 6
    assert {(row['staff_name'], row['title']): (row['sold'], row['revenue']) for row in by_staff} == {
        ('Ann', 'S10'): (1, 100.0), ('Ann', 'S11'): (2, 200.0), ('Ann', 'S12'): (1, 100.0),
        ('Bob', 'S10'): (1, 100.0), ('Bob', 'S11'): (4, 300.0), ('Bob', 'S12'): (1, 100.0),
    }
    assert {row['company_title'] for row in by_staff} == {'Salon'}
    assert sum(row['revenue'] for row in by_staff) == sum(row['revenue'] for row in plain)
    assert sum(row['sold'] for row in by_staff) == sum(row['sold'] for row in plain)
