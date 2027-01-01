"""Client reports: concentration and churn."""

from datetime import date, datetime

import pytest

import dashboard_service
from report_helpers import cards, note_titles, notes_titled, table_rows
from models import Appointment, Company, FinancialTransaction, Group, Staff
from report_payload import ReportRequest
from reports_clients import (
    NOTE_RECENT_CLIENTS_PENDING,
    NOTE_STAFF_FILTER,
    build_revenue_at_risk,
    build_top_clients_pareto,
)

# Branch "today" is 2026-01-15, so the churn cutoff (90 days) is 2025-10-17.
NOW = datetime(2026, 1, 15, 9, 0, 0)


class Seed:
    """Collects appointments and payments with auto ids so each test reads as a list of visits."""

    def __init__(self):
        self.rows: list = []
        self._next = 1

    def visit(self, client, day, staff=1, company=1, attendance=1, paid=None, paid_on=None):
        appointment_id = self._next
        self._next += 1
        self.rows.append(Appointment(
            id=appointment_id, company_id=company, staff_id=staff, client_id=client, date=day, attendance=attendance,
        ))
        if paid is not None:
            self.rows.append(FinancialTransaction(
                id=appointment_id,
                date=datetime.combine(paid_on or day, datetime.min.time()).replace(hour=12),
                amount=float(paid),
                record_id=appointment_id,
                sold_item_type='service',
                master_id=staff,
                company_id=company,
            ))
        return appointment_id


async def _base(session, staff=((1, 'Anna'), (2, 'Anna'), (3, 'Boris')), window_end=None):
    session.add(Group(id=1, title='G'))
    session.add(Company(id=1, title='Salon', group_id=1, reporting_end_date=window_end))
    session.add_all([Staff(id=sid, name=name, position='Барбер', company_id=1) for sid, name in staff])
    await session.flush()


def request(session, start, end, staff_id=None, factual_at=NOW):
    return ReportRequest(
        db=session,
        base={'cards': [], 'charts': [], 'tables': [], 'notes': []},
        start=start,
        end=end,
        company_id=None,
        staff_id=staff_id,
        granularity='day',
        allowed_company_ids=[1],
        factual_at=factual_at,
    )


# --- churn -------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_only_mature_clients_with_no_return_are_churned(async_session):
    await _base(async_session)
    seed = Seed()
    seed.visit(1, date(2025, 10, 17))  # exactly 90 days before today: mature
    seed.visit(2, date(2025, 10, 18))  # 89 days: not yet
    seed.visit(3, date(2025, 10, 5))
    seed.visit(3, date(2025, 11, 20))  # came back: the last visit is in November, not October
    seed.visit(4, date(2025, 10, 5), attendance=0)  # a no-show is not a visit
    async_session.add_all(seed.rows)
    await async_session.commit()

    payload = await build_revenue_at_risk(request(async_session, date(2025, 10, 1), date(2025, 10, 31)))
    values = cards(payload)
    assert values['Ушедших клиентов'] == 1
    # The share's base is the clients old enough to have left: 1 and 3. Client 2 (89 days) is neither
    # churned nor part of the base, so a recent window is not diluted by people who could not have left yet.
    assert values['Доля от клиентов периода'] == pytest.approx(50.0)
    assert NOTE_RECENT_CLIENTS_PENDING in note_titles(payload)
    months = table_rows(payload, 'churn_by_month')
    assert [row['month_iso'] for row in months] == ['2025-10']
    assert months[0]['clients'] == 1

    november = await build_revenue_at_risk(request(async_session, date(2025, 11, 1), date(2025, 11, 30)))
    assert cards(november)['Ушедших клиентов'] == 0
    assert table_rows(november, 'churn_by_month') == []

    old_period = await build_revenue_at_risk(request(async_session, date(2025, 9, 1), date(2025, 9, 30)))
    assert NOTE_RECENT_CLIENTS_PENDING not in note_titles(old_period)


@pytest.mark.asyncio
async def test_the_pending_note_starts_the_day_after_the_last_day_a_client_could_have_left(async_session):
    """Churn cutoff is 2025-10-17: a window ending on it is complete, one day later it has clients still able to return.

    A note one day early would warn about a window that has no recent clients; one day late would stay silent
    about the first day that has them.
    """
    await _base(async_session)

    on_cutoff = await build_revenue_at_risk(request(async_session, date(2025, 10, 1), date(2025, 10, 17)))
    day_after = await build_revenue_at_risk(request(async_session, date(2025, 10, 1), date(2025, 10, 18)))

    assert NOTE_RECENT_CLIENTS_PENDING not in note_titles(on_cutoff)
    (pending,) = notes_titled(day_after, NOTE_RECENT_CLIENTS_PENDING)
    assert pending['kind'] == 'info'  # a window that is merely young is not a problem to warn about


@pytest.mark.asyncio
async def test_the_pending_cutoff_turns_with_the_branch_day_not_the_utc_one(async_session):
    """At 22:30 UTC it is already the 16th in Moscow: the day before which clients may have left moves with it."""
    await _base(async_session)
    late_evening = datetime(2026, 1, 15, 22, 30)

    # Moscow's today is 16.01, so the cutoff is 18.10 (UTC's would be 17.10).
    on_cutoff = await build_revenue_at_risk(
        request(async_session, date(2025, 10, 1), date(2025, 10, 18), factual_at=late_evening)
    )
    after = await build_revenue_at_risk(
        request(async_session, date(2025, 10, 1), date(2025, 10, 19), factual_at=late_evening)
    )

    assert NOTE_RECENT_CLIENTS_PENDING not in note_titles(on_cutoff)
    assert NOTE_RECENT_CLIENTS_PENDING in note_titles(after)


@pytest.mark.asyncio
async def test_churn_window_opened_at_the_dawn_of_the_calendar_does_not_overflow(async_session):
    await _base(async_session)
    seed = Seed()
    seed.visit(1, date(2025, 3, 1))
    async_session.add_all(seed.rows)
    await async_session.commit()

    payload = await build_revenue_at_risk(request(async_session, date(1, 1, 1), date(1, 12, 31)))
    assert cards(payload)['Ушедших клиентов'] == 0
    assert len(table_rows(payload, 'churn_by_month')) == 12


@pytest.mark.asyncio
async def test_revenue_at_risk_is_a_twelfth_of_the_year_of_service_payments(async_session):
    await _base(async_session)
    seed = Seed()
    seed.visit(1, date(2024, 8, 10), paid=300)                    # 365 days before the last visit: outside
    seed.visit(1, date(2024, 8, 11), paid=600)                    # 364 days before: inside
    seed.visit(1, date(2025, 3, 3), paid=400)
    seed.visit(1, date(2025, 8, 10), paid=200, paid_on=date(2025, 8, 20))  # paid after the last visit: outside
    seed.visit(1, date(2025, 8, 10), paid=200)                    # a second visit that day, paid on the day
    seed.visit(2, date(2025, 8, 12), paid=0)                      # nothing paid
    async_session.add_all(seed.rows)
    await async_session.commit()

    payload = await build_revenue_at_risk(request(async_session, date(2025, 8, 1), date(2025, 8, 31)))
    values = cards(payload)
    assert values['Ушедших клиентов'] == 2
    assert values['Ежемесячная выручка под риском'] == pytest.approx((600 + 400 + 200) / 12)
    assert values['Доля от клиентов периода'] == pytest.approx(100.0)
    assert table_rows(payload, 'churn_by_month')[0]['revenue'] == pytest.approx(100.0)


@pytest.mark.asyncio
async def test_losses_are_attributed_to_the_last_master_by_id_not_by_name(async_session):
    await _base(async_session)
    seed = Seed()
    seed.visit(1, date(2025, 7, 1), staff=1)
    seed.visit(1, date(2025, 8, 1), staff=2)   # same name as staff 1, but the last master is 2
    seed.visit(2, date(2025, 8, 3), staff=1)
    seed.visit(3, date(2025, 8, 4), staff=2)
    seed.visit(4, date(2025, 8, 5), staff=None)
    seed.visit(5, date(2025, 8, 6), staff=3)
    async_session.add_all(seed.rows)
    await async_session.commit()

    payload = await build_revenue_at_risk(request(async_session, date(2025, 8, 1), date(2025, 8, 31)))
    staff_table = next(item for item in payload['tables'] if item['id'] == 'churn_by_staff')
    assert staff_table['row_key'] == 'staff_key'
    by_key = {row['staff_key']: row for row in staff_table['rows']}
    assert set(by_key) == {'1', '2', '3', 'none:1'}
    assert by_key['1']['clients'] == 1 and by_key['2']['clients'] == 2
    assert by_key['1']['staff_name'] == by_key['2']['staff_name'] == 'Anna'
    assert by_key['1']['company_title'] == 'Salon'
    assert by_key['none:1']['staff_name'] == 'Без мастера'
    assert sum(row['clients'] for row in staff_table['rows']) == cards(payload)['Ушедших клиентов'] == 5


@pytest.mark.asyncio
async def test_churn_staff_filter_selects_clients_by_last_master(async_session):
    await _base(async_session)
    seed = Seed()
    seed.visit(1, date(2025, 8, 1), staff=1)
    seed.visit(1, date(2025, 8, 20), staff=2)  # last master is 2: not master 1's loss
    seed.visit(2, date(2025, 8, 3), staff=1)
    seed.visit(3, date(2025, 8, 4), staff=2)
    async_session.add_all(seed.rows)
    await async_session.commit()

    payload = await build_revenue_at_risk(request(async_session, date(2025, 8, 1), date(2025, 8, 31), staff_id=1))
    values = cards(payload)
    assert values['Ушедших клиентов'] == 1
    # Master 1 served clients 1 and 2 in the period.
    assert values['Доля от клиентов периода'] == pytest.approx(50.0)
    assert [row['staff_key'] for row in table_rows(payload, 'churn_by_staff')] == ['1']
    assert NOTE_STAFF_FILTER in note_titles(payload)


@pytest.mark.asyncio
async def test_churn_waits_for_the_window_end_of_a_branch_that_left(async_session):
    await _base(async_session, window_end=date(2025, 8, 31))
    seed = Seed()
    seed.visit(1, date(2025, 5, 30))   # 31.08 - 90 days = 02.06.2025: mature
    seed.visit(2, date(2025, 7, 15))   # 47 days before the handover: unknown, not churned
    async_session.add_all(seed.rows)
    await async_session.commit()
    payload = await build_revenue_at_risk(request(async_session, date(2025, 5, 1), date(2025, 7, 31)))
    assert cards(payload)['Ушедших клиентов'] == 1


# --- concentration -----------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pareto_frequency_matches_overview_and_drops_degenerate_blocks(async_session):
    await _base(async_session)
    seed = Seed()
    seed.visit(1, date(2025, 3, 5), paid=1000)                              # one visit ever
    seed.visit(2, date(2024, 11, 4))
    seed.visit(2, date(2025, 3, 6), paid=500)                               # two visits
    for offset in range(3):
        seed.visit(3, date(2024, 8, 1 + offset))
    seed.visit(3, date(2025, 3, 7), paid=300)                               # four visits
    seed.visit(4, date(2025, 2, 20))
    seed.visit(4, date(2025, 2, 25), paid=900, paid_on=date(2025, 3, 2))    # paid in March for a February visit
    seed.visit(None, date(2025, 3, 8), paid=200)                            # no client card
    async_session.add_all(seed.rows)
    await async_session.commit()

    start, end = date(2025, 3, 1), date(2025, 3, 31)
    payload = await build_top_clients_pareto(request(async_session, start, end))
    summary = await dashboard_service.fetch_summary(
        async_session, start, end, allowed_company_ids=[1], factual_at=NOW
    )
    overview = summary['visit_metrics']['client_visit_frequency']
    frequency = {row['bucket']: row for row in table_rows(payload, 'visit_frequency')}
    assert frequency['1 визит']['clients'] == overview['one_visit']['count'] == 1
    assert frequency['2-3 визита']['clients'] == overview['two_to_three_visits']['count'] == 1
    assert frequency['4+ визита']['clients'] == overview['four_plus_visits']['count'] == 1
    assert frequency['1 визит']['clients_pct'] == pytest.approx(overview['one_visit']['pct'])
    assert '0 визитов' not in frequency
    # The February visit paid in March: a paying client with no visit in the period, shown on its own row.
    assert frequency['Оплатили визиты прошлых периодов']['clients'] == 1
    assert frequency['Оплатили визиты прошлых периодов']['revenue'] == 900.0

    pareto = {row['bucket']: row for row in table_rows(payload, 'client_pareto')}
    assert 'Без клиента' not in pareto
    anonymous = pareto['Оплаты без клиента']
    assert anonymous['clients'] is None and anonymous['revenue'] == 200.0
    assert sum(row['revenue_pct'] for row in pareto.values()) == pytest.approx(100.0)
    values = cards(payload)
    assert values['Клиентов'] == 4
    # Clients' 2700 plus the 200 paid without a client card: the Overview's service revenue.
    assert values['Выручка клиентов'] == 2900.0
    assert values['Средний доход на клиента'] == pytest.approx(675.0)


@pytest.mark.asyncio
async def test_pareto_shows_no_anonymous_row_when_every_payment_has_a_client(async_session):
    await _base(async_session)
    seed = Seed()
    seed.visit(1, date(2025, 3, 5), paid=1000)
    async_session.add_all(seed.rows)
    await async_session.commit()
    payload = await build_top_clients_pareto(request(async_session, date(2025, 3, 1), date(2025, 3, 31)))
    assert [row['bucket'] for row in table_rows(payload, 'client_pareto')] == [
        'Топ 10% клиентов', 'Следующие 40%', 'Остальные 50%',
    ]
