"""The span of visits a year-over-year payment month or OPZ month rests on decides whether OPZ is shown or masked.

`fetch_year_over_year_facts` builds the payment span with its own filter, not `service_paid_filters`: it also takes
the payments nobody is credited with and ties the staff filter to a second kind of row. Merging the two filters would
silently change which months look covered, and no other test names the span, so these do. The OPZ span
(`fetch_opz_year_facts`) is the union of the visits its events rest on, per year and per month.
"""

from datetime import date, datetime

import pytest
import pytest_asyncio

import reports_year_over_year
from models import AccountCatalog, Appointment, Company, FinancialTransaction, GoodTransaction, Group, Staff

WINDOW = (date(2025, 1, 1), date(2025, 12, 31))
FEBRUARY = 2
NOW = datetime(2025, 12, 31, 12)


def _visit(visit_id, day, *, staff_id=1, attendance=1, month=2, hour=12):
    return Appointment(
        id=visit_id, company_id=1, staff_id=staff_id, date=date(2025, month, day),
        datetime=datetime(2025, month, day, hour), attendance=attendance,
    )


def _payment(
    payment_id, visit_id, day, *, item_type='service', master_id=1, sold_item_id=None, month=2, amount=500.0,
    account_id=None,
):
    return FinancialTransaction(
        id=payment_id, company_id=1, record_id=visit_id, date=datetime(2025, month, day, 15), amount=amount,
        sold_item_type=item_type, master_id=master_id, sold_item_id=sold_item_id, account_id=account_id,
    )


@pytest_asyncio.fixture
async def branch(async_session):
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='Salon', group_id=1, reporting_start_date=date(2025, 2, 1)),
        Staff(id=1, name='First', position='Барбер', company_id=1),
        Staff(id=2, name='Second', position='Барбер', company_id=1),
    ])
    await async_session.commit()


async def _february_span(async_session, staff_id=None, window=WINDOW):
    facts = await reports_year_over_year.fetch_year_over_year_facts(
        async_session, *window, 1, staff_id, [1], factual_at=NOW
    )
    dependencies = facts['appointment_dependencies']
    return dependencies['monthly'].get(2025, {}).get(FEBRUARY, {}).get(1), dependencies['annual'].get(2025, {}).get(1)


@pytest.mark.asyncio
async def test_a_payment_for_a_visit_before_the_reporting_start_does_not_widen_the_span(async_session, branch):
    """Without the visit anchor the branch's opening year would demand appointments the report excludes."""
    async_session.add_all([
        _visit(1, 15),
        _visit(2, 20, month=1),
        _payment(1, 1, 16),
        # Paid inside the window, but the visit predates the opening.
        _payment(2, 2, 10),
    ])
    await async_session.commit()

    month, year = await _february_span(async_session)

    assert month == (date(2025, 2, 15), date(2025, 2, 15))
    assert year == month


@pytest.mark.asyncio
async def test_a_payment_made_before_the_reporting_start_does_not_widen_the_span(async_session, branch):
    """The revenue filter drops such a payment, so the coverage it asks for must not include its visit either."""
    async_session.add_all([
        _visit(1, 15),
        _visit(2, 5),
        _payment(1, 1, 16),
        # The visit is inside the window, the payment (a prepayment) is not.
        _payment(2, 2, 25, month=1),
    ])
    await async_session.commit()

    _, year = await _february_span(async_session)

    assert year == (date(2025, 2, 15), date(2025, 2, 15))


@pytest.mark.asyncio
async def test_a_refund_does_not_widen_the_span(async_session, branch):
    """Revenue counts positive payments only, so a refund of an earlier visit asks for no extra coverage."""
    async_session.add_all([
        _visit(1, 15),
        _visit(2, 5),
        _payment(1, 1, 16),
        _payment(2, 2, 6, amount=-500.0),
    ])
    await async_session.commit()

    month, year = await _february_span(async_session)

    assert month == (date(2025, 2, 15), date(2025, 2, 15))
    assert year == month


@pytest.mark.asyncio
async def test_a_payment_from_a_bonus_account_does_not_widen_the_span(async_session, branch):
    """Bonus and certificate accounts are not revenue, so the visits they pay for are not coverage the report needs."""
    async_session.add_all([
        AccountCatalog(company_id=1, account_id=5, title='Бонусный счёт', updated_at=datetime(2025, 1, 1)),
        _visit(1, 15),
        _visit(2, 5),
        _payment(1, 1, 16),
        _payment(2, 2, 6, account_id=5),
    ])
    await async_session.commit()

    month, _ = await _february_span(async_session)

    assert month == (date(2025, 2, 15), date(2025, 2, 15))


@pytest.mark.asyncio
async def test_a_payment_after_the_data_was_current_does_not_widen_the_span(async_session, branch):
    """Payments dated after `factual_at` are not in the revenue, so their visits are not coverage it needs."""
    async_session.add_all([
        _visit(1, 15),
        _visit(2, 5),
        _payment(1, 1, 16),
        _payment(2, 2, 31, month=12),
    ])
    await async_session.commit()

    _, year = await _february_span(async_session)

    assert year == (date(2025, 2, 15), date(2025, 2, 15))


@pytest.mark.asyncio
async def test_a_visit_after_the_data_was_current_does_not_widen_the_span(async_session, branch):
    """A prepaid visit still to come is not a completed visit of the data the report reads."""
    async_session.add_all([
        _visit(1, 15),
        _visit(2, 31, month=12, hour=13),
        _payment(1, 1, 16),
        _payment(2, 2, 17),
    ])
    await async_session.commit()

    _, year = await _february_span(async_session)

    assert year == (date(2025, 2, 15), date(2025, 2, 15))


@pytest.mark.asyncio
async def test_a_payment_outside_the_requested_window_does_not_widen_the_span(async_session, branch):
    async_session.add_all([
        _visit(1, 15),
        _visit(2, 5),
        _payment(1, 1, 16),
        _payment(2, 2, 3, month=3),
    ])
    await async_session.commit()

    _, year = await _february_span(async_session, window=(date(2025, 2, 1), date(2025, 2, 28)))

    assert year == (date(2025, 2, 15), date(2025, 2, 15))


@pytest.mark.asyncio
async def test_a_payment_for_an_unfinished_visit_does_not_widen_the_span(async_session, branch):
    async_session.add_all([
        _visit(1, 15),
        _visit(2, 3, attendance=0),
        _payment(1, 1, 16),
        _payment(2, 2, 4),
    ])
    await async_session.commit()

    month, _ = await _february_span(async_session)

    assert month == (date(2025, 2, 15), date(2025, 2, 15))


@pytest.mark.asyncio
async def test_a_goods_payment_without_a_master_widens_the_span_unlike_the_service_revenue_filter(
    async_session, branch
):
    async_session.add_all([
        _visit(1, 15),
        _visit(2, 5, staff_id=None),
        _payment(1, 1, 16),
        _payment(2, 2, 6, item_type='goods_transaction', master_id=None),
    ])
    await async_session.commit()

    month, year = await _february_span(async_session)

    assert month == (date(2025, 2, 5), date(2025, 2, 15))
    assert year == month


@pytest.mark.asyncio
async def test_a_goods_payment_credited_to_someone_with_a_master_does_not_widen_the_span(async_session, branch):
    async_session.add_all([
        _visit(1, 15),
        _visit(2, 5),
        _payment(1, 1, 16),
        _payment(2, 2, 6, item_type='goods_transaction', master_id=1),
    ])
    await async_session.commit()

    month, _ = await _february_span(async_session)

    assert month == (date(2025, 2, 15), date(2025, 2, 15))


@pytest.mark.asyncio
async def test_a_staff_filter_keeps_his_services_and_the_goods_payments_credited_to_him(async_session, branch):
    """Another barber's service stays out; a masterless goods payment counts only if the filtered barber sold it."""
    async_session.add_all([
        _visit(1, 15),
        _visit(2, 1, staff_id=2),
        _visit(3, 8, staff_id=None),
        _visit(4, 3, staff_id=None),
        # Sold by barber 1 per its stock movement, though the payment itself names nobody.
        GoodTransaction(id=700, company_id=1, type_id=1, master_id=1, date=datetime(2025, 2, 9, 12)),
        _payment(1, 1, 16),
        _payment(2, 2, 2, master_id=2),
        _payment(3, 3, 9, item_type='goods_transaction', master_id=None, sold_item_id=700),
        _payment(4, 4, 4, item_type='goods_transaction', master_id=None),
    ])
    await async_session.commit()

    filtered, _ = await _february_span(async_session, staff_id=1)
    whole_branch, _ = await _february_span(async_session)

    assert filtered == (date(2025, 2, 8), date(2025, 2, 15))
    assert whole_branch == (date(2025, 2, 1), date(2025, 2, 15))


@pytest.mark.asyncio
async def test_the_annual_span_covers_every_months_span_whatever_order_the_months_arrive_in(async_session, branch):
    """The year's span is the union of its months; the earliest and latest visits sit in the middle month on purpose."""
    async_session.add_all([
        _visit(1, 15),
        _visit(2, 5),
        _visit(3, 20, month=12),
        _visit(4, 10, month=4),
        _payment(1, 1, 16),
        # Two visits paid in March: an early one and a prepaid one still to come.
        _payment(2, 2, 3, month=3),
        _payment(3, 3, 4, month=3),
        _payment(4, 4, 11, month=4),
    ])
    await async_session.commit()

    facts = await reports_year_over_year.fetch_year_over_year_facts(
        async_session, *WINDOW, 1, None, [1], factual_at=NOW
    )

    spans = facts['appointment_dependencies']
    assert spans['monthly'][2025][3][1] == (date(2025, 2, 5), date(2025, 12, 20))
    assert spans['annual'][2025][1] == (date(2025, 2, 5), date(2025, 12, 20))


def _rebooking(visit_id, booking_id, client_id, visit_day, booking_day, booked_for):
    """A completed visit and the booking made on its day for `booked_for`: one OPZ event."""
    return [
        Appointment(
            id=visit_id, company_id=2, staff_id=5, client_id=client_id, date=visit_day,
            datetime=datetime.combine(visit_day, datetime.min.time()).replace(hour=12), attendance=1,
            create_date=datetime(2024, 1, 1, 9),
        ),
        Appointment(
            id=booking_id, company_id=2, staff_id=5, client_id=client_id, date=booked_for,
            datetime=datetime.combine(booked_for, datetime.min.time()).replace(hour=12), attendance=0,
            create_date=datetime.combine(booking_day, datetime.min.time()).replace(hour=14),
        ),
    ]


@pytest.mark.asyncio
async def test_the_opz_span_is_the_union_of_the_visits_its_events_rest_on_per_year_and_month(async_session):
    """The earliest and latest visits belong to events that are not the last one read, in the year and in March."""
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=2, title='Salon', group_id=1, timezone='UTC'),
        Staff(id=5, name='Barber', position='Барбер', company_id=2),
    ])
    await async_session.flush()
    async_session.add_all([
        # January: visit on the 10th, rebooked for December. March: two events, the later one narrower.
        *_rebooking(1, 2, 1, date(2025, 1, 10), date(2025, 1, 10), date(2025, 12, 20)),
        *_rebooking(3, 4, 2, date(2025, 3, 3), date(2025, 3, 3), date(2025, 3, 20)),
        *_rebooking(5, 6, 3, date(2025, 3, 15), date(2025, 3, 15), date(2025, 3, 16)),
    ])
    await async_session.commit()

    facts = await reports_year_over_year.fetch_opz_year_facts(async_session, *WINDOW, 2, None, [2], factual_at=NOW)

    assert facts['appointment_dependencies'][2025] == {2: (date(2025, 1, 10), date(2025, 12, 20))}
    assert facts['monthly_appointment_dependencies'][2025][1] == {2: (date(2025, 1, 10), date(2025, 12, 20))}
    assert facts['monthly_appointment_dependencies'][2025][3] == {2: (date(2025, 3, 3), date(2025, 3, 20))}


@pytest.mark.asyncio
async def test_dependencies_of_another_branch_stay_out_of_a_branch_scope(async_session, branch):
    """A payment and a visit of branch 2 must not stretch the span of branch 1 (the company scope of the read)."""
    async_session.add_all([
        Company(id=2, title='Other', group_id=1),
        Appointment(id=20, company_id=2, staff_id=None, date=date(2025, 2, 3), datetime=datetime(2025, 2, 3, 12),
                    attendance=1),
        FinancialTransaction(id=20, company_id=2, record_id=20, date=datetime(2025, 2, 4, 15), amount=500.0,
                             sold_item_type='service', master_id=None),
        _visit(1, 15),
        _payment(1, 1, 16),
    ])
    await async_session.commit()

    facts = await reports_year_over_year.fetch_year_over_year_facts(
        async_session, *WINDOW, 1, None, [1], factual_at=NOW
    )

    assert set(facts['appointment_dependencies']['annual'][2025]) == {1}
    assert set(facts['appointment_dependencies']['monthly'][2025][FEBRUARY]) == {1}


@pytest.mark.asyncio
async def test_a_masterless_service_payment_of_another_barbers_visit_stays_out_of_a_staff_filtered_span(
    async_session, branch,
):
    """Under a staff filter a payment counts through its master or its visit's barber, never because nobody owns it."""
    async_session.add_all([
        _visit(1, 15),
        _visit(2, 5, staff_id=2),
        _payment(1, 1, 16),
        _payment(2, 2, 6, master_id=None),
    ])
    await async_session.commit()

    facts = await reports_year_over_year.fetch_year_over_year_facts(async_session, *WINDOW, 1, 1, [1], factual_at=NOW)

    assert facts['appointment_dependencies']['annual'][2025][1] == (date(2025, 2, 15), date(2025, 2, 15))


@pytest.mark.asyncio
async def test_the_opz_span_takes_the_latest_end_from_an_event_read_after_the_first(async_session):
    """The widest end belongs to the second event read: keeping the first one's end would unmask OPZ too early."""
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=2, title='Salon', group_id=1, timezone='UTC'),
        Staff(id=5, name='Barber', position='Барбер', company_id=2),
    ])
    await async_session.flush()
    async_session.add_all([
        *_rebooking(3, 4, 2, date(2025, 3, 3), date(2025, 3, 3), date(2025, 3, 5)),
        *_rebooking(5, 6, 3, date(2025, 3, 15), date(2025, 3, 15), date(2025, 3, 20)),
    ])
    await async_session.commit()

    facts = await reports_year_over_year.fetch_opz_year_facts(async_session, *WINDOW, 2, None, [2], factual_at=NOW)

    assert facts['appointment_dependencies'][2025] == {2: (date(2025, 3, 3), date(2025, 3, 20))}
    assert facts['monthly_appointment_dependencies'][2025][3] == {2: (date(2025, 3, 3), date(2025, 3, 20))}
