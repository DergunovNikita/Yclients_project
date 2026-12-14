"""A closed month keeps the KPI-group definition it was counted with, whatever the owner changed later.

Visits: January 10 and February 10 2025, one line each (service 10, two units, paid 100). A group or a membership
changes on February 1, so January is the "old" definition and February the "new" one.

The membership stretches are built the way the writer keeps them: cut at every boundary of their group's life and
pointing at the period they lie in (`kpi_helpers.member_stretches`), because the fact link joins the group's period by
that pointer and reads one date range.
"""

import re
from datetime import date, datetime

import pytest
from sqlalchemy import event, select
from sqlalchemy.dialects import postgresql

import dashboard_service
import reports_year_over_year
from dashboard_service import fetch_plan_fact, fetch_summary, fetch_top_services, group_plan_pcts
from kpi_groups import ACTIVE_GROUP_LINK, financial_group_on, transaction_group_on
from kpi_helpers import SEEDED_AT, TENANT_ID, group_plan_pct, kpi_group_with_life, member_stretches
from models import (
    KPI_HISTORY_START,
    KPI_OPEN_END,
    Appointment,
    Company,
    FinancialTransaction,
    Group,
    KpiGroup,
    PlanMetric,
    PlanStaffInput,
    Staff,
    Transaction,
)
from staff_roles import admin_staff_ids_by_company

JAN, FEB = date(2025, 1, 1), date(2025, 2, 1)
JAN_RANGE = (JAN, date(2025, 1, 31))
FEB_RANGE = (FEB, date(2025, 2, 28))
BOTH_RANGE = (JAN, date(2025, 2, 28))
SERVICE = 10


def _group(group_id, code, stretches):
    """A group with its life: `stretches` is `[(valid_from, valid_to, counts_as_extra, is_active)]`, contiguous."""
    return kpi_group_with_life(group_id, code, stretches)


def _always(group_id, code, *, extra=True, active=True):
    return _group(group_id, code, [(KPI_HISTORY_START, KPI_OPEN_END, extra, active)])


def _flag_changes_in_february(group_id, code, *, before, after, active_after=True):
    return _group(group_id, code, [(KPI_HISTORY_START, FEB, before, True), (FEB, KPI_OPEN_END, after, active_after)])


def _service_of(*stretches, service_id=SERVICE):
    """The membership of the service: `stretches` is `[(valid_from, valid_to, group_id)]`, each cut at the boundaries of
    its group's life and pointing at the period it lies in (a stretch never straddles a boundary), so a service that sat
    in a group "from the beginning" starts when the group existed."""
    return [
        row
        for start, end, group_id in stretches
        for row in member_stretches(1, service_id, group_id, start, end)
    ]


def _always_in(group_id, service_id=SERVICE):
    return _service_of((KPI_HISTORY_START, KPI_OPEN_END, group_id), service_id=service_id)


async def _seed(db, *rows, pay_january_visit_on=datetime(2025, 1, 10, 13)):
    db.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Salon', group_id=1, portal_account_id=TENANT_ID),
        Staff(id=1, name='Barber', position='Барбер', company_id=1),
        Staff(id=2, name='Admin', position='Администратор', company_id=1),
        *rows,
    ])
    await db.flush()
    for visit_id, day in ((1, date(2025, 1, 10)), (2, date(2025, 2, 10))):
        db.add(Appointment(
            id=visit_id, company_id=1, staff_id=1, client_id=visit_id, date=day,
            datetime=datetime(day.year, day.month, day.day, 12), attendance=1,
        ))
    await db.flush()
    for visit_id, paid_at in ((1, pay_january_visit_on), (2, datetime(2025, 2, 10, 13))):
        db.add_all([
            Transaction(
                id=visit_id, appointment_id=visit_id, company_id=1, service_id=SERVICE, service_title='Услуга',
                amount=2,
            ),
            FinancialTransaction(
                id=visit_id, company_id=1, record_id=visit_id, date=paid_at, amount=100.0, sold_item_id=SERVICE,
                sold_item_type='service', master_id=1,
            ),
        ])
    await db.commit()


async def _facts(db, window):
    """Plan/fact cells of the branch row, of the barber and of the administrator, as `{code: fact}`."""
    db.info.clear()
    result = await fetch_plan_fact(db, *window, company_id=1, for_ratings=True)
    branch = {cell['code']: cell['fact'] for cell in result['parent_group']['metrics']}
    staff = {
        group['staff_id']: {cell['code']: cell['fact'] for cell in group['metrics']}
        for group in result['groups']
        if group.get('staff_id') is not None
    }
    return branch, staff


async def _extras(db, window):
    """Every number the extras are read into: (summary count, summary revenue, top services, revenue by staff)."""
    db.info.clear()
    summary = (await fetch_summary(db, *window, company_id=1))['revenue']
    top = await fetch_top_services(db, *window, company_id=1, only_extra=True)
    by_staff = await dashboard_service._extra_service_revenue_by_staff(db, *window, [1])
    return summary['extra_service_count'], summary['extra_service_revenue'], [row['title'] for row in top], by_staff


@pytest.mark.asyncio
async def test_a_closed_month_keeps_counting_as_extra_after_the_flag_was_cleared_from_a_later_month(async_session):
    await _seed(
        async_session,
        _flag_changes_in_february(1, 'wax_qty', before=True, after=False),
        *_always_in(1),
    )

    branch, staff = await _facts(async_session, JAN_RANGE)
    count, revenue, titles, by_staff = await _extras(async_session, JAN_RANGE)

    assert branch['wax_qty'] == 2.0
    assert branch['extra_services_qty'] == 2.0
    assert staff[1]['extra_services_qty'] == 2.0
    assert staff[2]['extra_services_qty'] == 2.0  # the administrator is credited with the same visits
    assert (count, revenue, titles, by_staff) == (2.0, 100.0, ['Услуга'], {1: 100.0})


@pytest.mark.asyncio
async def test_the_year_over_year_extras_follow_the_flag_of_each_visits_own_month(async_session):
    await _seed(
        async_session,
        _flag_changes_in_february(1, 'wax_qty', before=True, after=False),
        *_always_in(1),
    )

    facts = await reports_year_over_year.fetch_year_over_year_facts(
        async_session, date(2025, 1, 1), date(2025, 12, 31), 1, None, [1], factual_at=datetime(2026, 1, 15, 12)
    )

    assert facts['annual'][2025]['extra_service_count'] == 2.0  # January's two units; February's are not extras


@pytest.mark.asyncio
async def test_the_month_after_the_change_follows_the_new_flag(async_session):
    await _seed(
        async_session,
        _flag_changes_in_february(1, 'wax_qty', before=True, after=False),
        *_always_in(1),
    )

    branch, staff = await _facts(async_session, FEB_RANGE)
    count, revenue, titles, by_staff = await _extras(async_session, FEB_RANGE)

    assert branch['wax_qty'] == 2.0  # still a KPI column of its own
    assert branch['extra_services_qty'] == 0.0
    assert staff[1]['extra_services_qty'] == 0.0
    assert staff[2]['extra_services_qty'] == 0.0
    assert (count, revenue, titles, by_staff) == (0.0, 0.0, [], {})


@pytest.mark.asyncio
async def test_a_service_regrouped_from_a_later_month_still_counts_in_its_old_group_before_it(async_session):
    await _seed(
        async_session,
        _always(1, 'wax_qty'),
        _always(2, 'camouflage_qty', extra=False),
        *_service_of((KPI_HISTORY_START, FEB, 1), (FEB, KPI_OPEN_END, 2)),
    )

    january, _ = await _facts(async_session, JAN_RANGE)
    february, _ = await _facts(async_session, FEB_RANGE)
    january_extras = await _extras(async_session, JAN_RANGE)
    february_extras = await _extras(async_session, FEB_RANGE)

    assert (january['wax_qty'], january['camouflage_qty'], january['extra_services_qty']) == (2.0, 0.0, 2.0)
    assert (february['wax_qty'], february['camouflage_qty'], february['extra_services_qty']) == (0.0, 2.0, 0.0)
    assert (january_extras[0], january_extras[1]) == (2.0, 100.0)
    assert (february_extras[0], february_extras[1]) == (0.0, 0.0)


@pytest.mark.asyncio
async def test_a_group_archived_from_a_later_month_keeps_its_column_fact_and_extras_in_the_earlier_one(async_session):
    await _seed(
        async_session,
        _flag_changes_in_february(1, 'wax_qty', before=True, after=True, active_after=False),
        _always(2, 'camouflage_qty'),
        *_always_in(1),
    )

    january, january_staff = await _facts(async_session, JAN_RANGE)
    february, february_staff = await _facts(async_session, FEB_RANGE)
    january_extras = await _extras(async_session, JAN_RANGE)
    february_extras = await _extras(async_session, FEB_RANGE)

    assert january['wax_qty'] == 2.0 and january_staff[1]['wax_qty'] == 2.0
    assert january['extra_services_qty'] == 2.0
    assert january_extras[:3] == (2.0, 100.0, ['Услуга'])
    assert 'wax_qty' not in february and 'wax_qty' not in february_staff[1]  # archived: no column in that month
    assert february['camouflage_qty'] == 0.0  # a group active all along keeps its column
    assert february['extra_services_qty'] == 0.0
    assert february_extras[:3] == (0.0, 0.0, [])


@pytest.mark.asyncio
async def test_a_request_over_the_flag_change_splits_extras_per_line_and_keeps_the_column(async_session):
    await _seed(
        async_session,
        _flag_changes_in_february(1, 'wax_qty', before=True, after=False),
        *_always_in(1),
    )

    branch, staff = await _facts(async_session, BOTH_RANGE)
    count, revenue, titles, by_staff = await _extras(async_session, BOTH_RANGE)

    assert branch['wax_qty'] == 4.0  # both months' lines, the column is the group's
    assert branch['extra_services_qty'] == 2.0  # only January's line counted as extra
    assert staff[1]['extra_services_qty'] == 2.0
    assert (count, revenue, titles, by_staff) == (2.0, 100.0, ['Услуга'], {1: 100.0})
    # The paid side of the top list is read through its own statement: February's payment must not count as extra.
    top = await fetch_top_services(async_session, *BOTH_RANGE, company_id=1, only_extra=True)
    assert [(row['title'], row['sold'], row['revenue']) for row in top] == [('Услуга', 2.0, 100.0)]


@pytest.mark.asyncio
async def test_a_request_over_the_archive_month_keeps_the_column_of_a_group_active_in_part_of_it(async_session):
    await _seed(
        async_session,
        _flag_changes_in_february(1, 'wax_qty', before=True, after=True, active_after=False),
        *_always_in(1),
    )

    branch, staff = await _facts(async_session, BOTH_RANGE)

    assert branch['wax_qty'] == 2.0  # February's line is in no group: the group was archived then
    assert staff[1]['wax_qty'] == 2.0
    assert branch['extra_services_qty'] == 2.0


@pytest.mark.asyncio
async def test_a_service_first_assigned_in_a_month_is_not_counted_before_it(async_session):
    await _seed(
        async_session,
        _always(1, 'wax_qty'),
        *_service_of((FEB, KPI_OPEN_END, 1)),  # the pair has no row before February
    )

    january, _ = await _facts(async_session, JAN_RANGE)
    february, _ = await _facts(async_session, FEB_RANGE)
    january_extras = await _extras(async_session, JAN_RANGE)

    assert (january['wax_qty'], january['extra_services_qty']) == (0.0, 0.0)
    assert january_extras[:3] == (0.0, 0.0, [])
    assert (february['wax_qty'], february['extra_services_qty']) == (2.0, 2.0)


@pytest.mark.asyncio
async def test_a_group_created_in_a_month_has_no_numbers_before_it_even_for_an_older_membership(async_session):
    await _seed(
        async_session,
        _group(1, 'wax_qty', [(FEB, KPI_OPEN_END, True, True)]),
        *_always_in(1),
    )

    january, _ = await _facts(async_session, JAN_RANGE)
    february, _ = await _facts(async_session, FEB_RANGE)

    assert 'wax_qty' not in january  # the group did not exist: no column
    assert january['extra_services_qty'] == 0.0
    assert (february['wax_qty'], february['extra_services_qty']) == (2.0, 2.0)


@pytest.mark.asyncio
async def test_a_payment_is_classified_by_its_visits_month_not_by_the_month_it_was_paid_in(async_session):
    # The January visit is paid on February 3: revenue lands in February, the group is the one January had.
    await _seed(
        async_session,
        _flag_changes_in_february(1, 'wax_qty', before=True, after=False),
        *_always_in(1),
        pay_january_visit_on=datetime(2025, 2, 3, 13),
    )

    _, revenue, _, by_staff = await _extras(async_session, FEB_RANGE)

    assert revenue == 100.0
    assert by_staff == {1: 100.0}


async def _plan_two_months(db, camouflage=None):
    """Wax (10 %) and camouflage (20 %) planned in both months; camouflage stops being an extra in February."""
    await _seed(
        db,
        _always(1, 'wax_qty'),
        camouflage or _flag_changes_in_february(2, 'camouflage_qty', before=True, after=False),
        *_always_in(1),
        *_always_in(2, service_id=11),
    )
    for start, end in ((JAN, date(2025, 1, 31)), (FEB, date(2025, 2, 28))):
        db.add_all([
            group_plan_pct(1, 1, 0.1, start, end),
            group_plan_pct(1, 2, 0.2, start, end),
            PlanStaffInput(
                period_start=start, period_end=end, company_id=1, staff_id=1, staff_category='barber', clients=100,
                avg_check_total=1000, updated_at=SEEDED_AT,
            ),
            *[
                PlanMetric(
                    period_start=start, period_end=end, company_id=1, staff_id=None, metric_code=code, value=value,
                    updated_at=SEEDED_AT,
                )
                for code, value in (('clients', 100.0), ('wax_qty', 10.0), ('camouflage_qty', 20.0))
            ],
        ])
    await db.commit()


def _plans(result):
    barber = next(group for group in result['groups'] if group.get('staff_id') == 1)
    return (
        {cell['code']: cell['plan'] for cell in result['parent_group']['metrics']},
        {cell['code']: cell['plan'] for cell in barber['metrics']},
    )


@pytest.mark.asyncio
async def test_the_extras_plan_of_a_past_month_sums_the_groups_that_were_extra_then(async_session):
    await _plan_two_months(async_session)

    async_session.info.clear()
    january_branch, january_barber = _plans(await fetch_plan_fact(async_session, *JAN_RANGE, company_id=1))
    async_session.info.clear()
    february_branch, february_barber = _plans(await fetch_plan_fact(async_session, *FEB_RANGE, company_id=1))

    assert (january_branch['extra_services_qty'], january_barber['extra_services_qty']) == (30.0, 30.0)
    assert (february_branch['extra_services_qty'], february_barber['extra_services_qty']) == (10.0, 10.0)
    # Not being an extra does not take the group's own plan away.
    assert (february_branch['camouflage_qty'], february_barber['camouflage_qty']) == (20.0, 20.0)


@pytest.mark.asyncio
async def test_a_part_of_a_month_plans_extras_by_the_months_definition(async_session):
    await _plan_two_months(async_session)

    async_session.info.clear()
    branch, barber = _plans(await fetch_plan_fact(async_session, date(2025, 2, 5), date(2025, 2, 20), company_id=1))

    assert (branch['extra_services_qty'], barber['extra_services_qty']) == (10.0, 10.0)


@pytest.mark.asyncio
async def test_a_request_over_two_months_has_every_column_and_no_plan_without_failing(async_session):
    await _plan_two_months(async_session)

    async_session.info.clear()
    result = await fetch_plan_fact(async_session, *BOTH_RANGE, company_id=1)
    branch, barber = _plans(result)

    assert {'wax_qty', 'camouflage_qty'} <= {metric['code'] for metric in result['metrics']}
    assert branch.get('extra_services_qty') is None and barber.get('extra_services_qty') is None


@pytest.mark.asyncio
async def test_the_plan_rules_and_columns_of_a_month_follow_the_groups_archived_in_it(async_session):
    await _plan_two_months(
        async_session, _flag_changes_in_february(2, 'camouflage_qty', before=True, after=True, active_after=False)
    )

    async_session.info.clear()
    january = await fetch_plan_fact(async_session, *JAN_RANGE, company_id=1)
    async_session.info.clear()
    february = await fetch_plan_fact(async_session, *FEB_RANGE, company_id=1)

    assert january['plan_rules']['camouflage_qty'] == 20.0
    assert 'camouflage_qty' not in february['plan_rules']
    assert 'camouflage_qty' not in {metric['code'] for metric in february['metrics']}
    assert _plans(february)[0]['extra_services_qty'] == 10.0  # the archived group adds nothing to that month


@pytest.mark.asyncio
async def test_a_percent_stored_for_a_month_the_group_did_not_exist_in_does_not_plan(async_session):
    await _seed(
        async_session,
        _group(1, 'wax_qty', [(FEB, KPI_OPEN_END, True, True)]),
        _always(2, 'camouflage_qty'),
        _flag_changes_in_february(3, 'beard_qty', before=True, after=True, active_after=False),
    )
    async_session.add_all([group_plan_pct(1, group_id, 0.1, JAN, date(2025, 1, 31)) for group_id in (1, 2, 3)])
    await async_session.commit()

    pcts = await group_plan_pcts(async_session, JAN, date(2025, 1, 31), [1])

    assert {group_id: is_active for group_id, (_, is_active, _) in pcts[1].items()} == {1: False, 2: True, 3: True}


@pytest.mark.asyncio
async def test_a_plan_row_of_a_group_archived_in_the_plans_month_does_not_make_an_administrator(async_session):
    await _seed(async_session, _flag_changes_in_february(1, 'wax_qty', before=True, after=True, active_after=False))
    async_session.add_all([
        Staff(id=3, name='Mixed', position='Барбер', company_id=1),
        *[
            PlanMetric(
                period_start=start, period_end=end, company_id=1, staff_id=3, staff_category='administrator',
                metric_code='wax_qty', value=5.0, updated_at=SEEDED_AT,
            )
            for start, end in (JAN_RANGE, FEB_RANGE)
        ],
    ])
    await async_session.commit()

    async_session.info.clear()
    january = await admin_staff_ids_by_company(async_session, *JAN_RANGE, [1])
    async_session.info.clear()
    february = await admin_staff_ids_by_company(async_session, *FEB_RANGE, [1])

    assert 3 in january[1]
    assert 3 not in february[1]


# --- the planner trap: the visit's date meets constants only, the group's period is joined by equality ---------------

# A comparison of anything against a date of the membership or of a group period, next to the visit's date or not: what
# the link must never contain besides the membership's own constant tests.
PERIOD_DATE_INEQUALITY = re.compile(
    r'kpi_group_periods\.valid_(?:from|to)\s*[<>]|[<>]=?\s*kpi_group_periods\.valid_(?:from|to)'
)
VISIT_DATE_VS_STRETCH_COLUMN = re.compile(
    r'appointments\.date\s*[<>]=?\s*kpi_group_(?:services|periods)\.\w+'
    r'|kpi_group_(?:services|periods)\.\w+\s*[<>]=?\s*appointments\.date'
)
POINTER_EQUALITY = (
    'kpi_group_periods.group_id = kpi_group_services.group_id '
    'AND kpi_group_periods.valid_from = kpi_group_services.group_period_from'
)
BOUNDARIES = {'no boundary': (), 'one boundary': (FEB,), 'three boundaries': (FEB, date(2025, 3, 1), date(2025, 6, 1))}


def _postgres_sql(clause) -> str:
    return str(clause.compile(dialect=postgresql.dialect()))


@pytest.mark.parametrize('timeline', BOUNDARIES.values(), ids=BOUNDARIES.keys())
@pytest.mark.parametrize('on_clause', [transaction_group_on, financial_group_on])
def test_the_planner_trap_the_visit_date_is_compared_with_constants_and_the_period_is_joined_by_equality(
    on_clause, timeline
):
    """Catches a comparison of the visit's date with a column of another table: PostgreSQL keeps no statistics for
    inequality joins, so even one pair `valid_from <= appointments.date < valid_to` was estimated at a ninth of the rows
    and took extras of one branch from 0.3 s to 24 s (a second pair against the group's period: 1.1 s to 118 s). Every
    mention of the visit's date is a bound against a bind parameter, there are two per boundary, and with no boundary
    the date is absent altogether. The group's period is reached by equality on its key and by nothing else."""
    on_sql = _postgres_sql(on_clause(timeline))
    link_sql = _postgres_sql(select(KpiGroup.id).select_from(ACTIVE_GROUP_LINK))

    assert on_sql.count('appointments.date') == 2 * len(timeline)
    assert len(re.findall(r'appointments\.date (?:>=|<) %\(', on_sql)) == 2 * len(timeline)
    assert not VISIT_DATE_VS_STRETCH_COLUMN.search(on_sql)
    assert 'kpi_group_periods.valid' not in on_sql  # the period only decides whether the group is active
    assert f'JOIN kpi_group_periods ON {POINTER_EQUALITY}' in link_sql
    assert not PERIOD_DATE_INEQUALITY.search(link_sql)


@pytest.mark.asyncio
async def test_no_statement_that_reads_the_membership_for_facts_compares_a_date_with_a_stretch_column(async_session):
    """The same trap, seen from the statements the report paths really send: summary, plan/fact cells (branch, barber
    and administrator), top services, extra revenue by staff and the year-over-year facts, with a boundary in the
    timeline so that the segments are really there."""
    await _seed(
        async_session,
        _flag_changes_in_february(1, 'wax_qty', before=True, after=False),
        *_always_in(1),
    )
    sent: list[str] = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        sent.append(statement)

    engine = async_session.bind.sync_engine
    event.listen(engine, 'before_cursor_execute', capture)
    try:
        await _facts(async_session, BOTH_RANGE)
        await _extras(async_session, BOTH_RANGE)
        await reports_year_over_year.fetch_year_over_year_facts(
            async_session, date(2025, 1, 1), date(2025, 12, 31), 1, None, [1], factual_at=datetime(2026, 1, 15, 12)
        )
    finally:
        event.remove(engine, 'before_cursor_execute', capture)

    through_the_link = [statement for statement in sent if POINTER_EQUALITY in statement]
    reading_the_membership = [statement for statement in sent if 'kpi_group_services' in statement]
    assert through_the_link  # the paths above reached the link: without this the checks below prove nothing
    assert [statement for statement in reading_the_membership if VISIT_DATE_VS_STRETCH_COLUMN.search(statement)] == []
    assert [statement for statement in reading_the_membership if PERIOD_DATE_INEQUALITY.search(statement)] == []
    # Apart from the timeline's own query, every statement that touches the membership joins the period by the pointer.
    assert [
        statement
        for statement in reading_the_membership
        if POINTER_EQUALITY not in statement and 'UNION' not in statement
    ] == []
