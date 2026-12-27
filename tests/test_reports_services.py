"""Service reports: services table, services by master, service combinations."""

from datetime import date, datetime

import pytest
import pytest_asyncio

import dashboard_reports
import dashboard_service
import reports_services
from report_helpers import cards as _cards, note_titles, notes_titled, table as _table
from report_payload import ReportRequest
from models import (
    Appointment,
    Company,
    FinancialTransaction,
    Group,
    PlanMetric,
    ServiceCatalog,
    Staff,
    Transaction,
)

NOW = datetime(2026, 9, 15, 12, 0)
DAY = date(2026, 8, 10)
WINDOW = (date(2026, 8, 1), date(2026, 8, 31))


@pytest.fixture(autouse=True)
def frozen_now(freeze_now):
    freeze_now(NOW)


def _visit(visit_id, staff_id, attendance=1, external_id=None, day=DAY):
    return Appointment(
        id=visit_id,
        external_id=external_id if external_id is not None else 5000 + visit_id,
        company_id=1,
        staff_id=staff_id,
        date=day,
        datetime=datetime.combine(day, datetime.min.time()).replace(hour=12),
        attendance=attendance,
    )


def _line(line_id, visit_id, service_id, title, amount=1):
    return Transaction(
        id=line_id, appointment_id=visit_id, service_id=service_id, service_title=title, amount=amount, company_id=1
    )


def _payment(payment_id, visit_id, service_id, amount, day=DAY):
    # record_id is the visit's YClients (external) id, exactly as the sync stores it.
    return FinancialTransaction(
        id=payment_id,
        company_id=1,
        date=datetime.combine(day, datetime.min.time()).replace(hour=12),
        amount=amount,
        record_id=5000 + visit_id,
        sold_item_id=service_id,
        sold_item_type='service',
        master_id=1,
    )


@pytest_asyncio.fixture
async def seeded(async_session):
    """Visits (completed unless noted):
    1 Anna:   Cut x2 lines (duplicate), Beard, Wax (title only on the visit line, no catalog row)
    2 Boris:  Cut, Beard
    3 no master: Cut, Wax
    4 Anna:   Cut only
    5 Boris:  Cut, not completed (must not count anywhere)
    """
    async_session.add_all([
        Group(id=1, title='G'),
        Company(id=1, title='Salon', group_id=1),
        Staff(id=1, name='Anna', position='Барбер', company_id=1),
        Staff(id=2, name='Boris', position='Барбер', company_id=1),
    ])
    await async_session.flush()
    async_session.add_all([
        ServiceCatalog(company_id=1, service_id=10, title='Cut', is_active=True, updated_at=NOW),
        ServiceCatalog(company_id=1, service_id=11, title='Beard', is_active=True, updated_at=NOW),
        _visit(1, 1),
        _visit(2, 2),
        _visit(3, None),
        _visit(4, 1),
        _visit(5, 2, attendance=0),
    ])
    await async_session.flush()
    async_session.add_all([
        _line(1, 1, 10, 'Cut'),
        _line(2, 1, 10, 'Cut'),
        _line(3, 1, 11, 'Beard'),
        _line(4, 1, 12, 'Wax'),
        _line(5, 2, 10, 'Cut'),
        _line(6, 2, 11, 'Beard'),
        _line(7, 3, 10, 'Cut'),
        _line(8, 3, 12, 'Wax'),
        _line(9, 4, 10, 'Cut'),
        _line(10, 5, 10, 'Cut'),
        _payment(1, 1, 10, 1000.0),
        _payment(2, 1, 11, 500.0),
        _payment(3, 1, 12, 700.0),
        _payment(4, 2, 10, 900.0),
        _payment(5, 2, 11, 400.0),
        _payment(6, 3, 10, 800.0),
        _payment(7, 3, 12, 600.0),
        _payment(8, 4, 10, 1100.0),
        _payment(9, 5, 10, 5000.0),
    ])
    await async_session.commit()
    return async_session


async def _report(db, report_id, staff_id=None):
    return await dashboard_reports.fetch_report_data(db, report_id, *WINDOW, company_id=1, staff_id=staff_id)


@pytest.mark.asyncio
async def test_services_table_lists_every_service_with_price_and_share(seeded):
    data = await _report(seeded, 'avg_check_by_service')
    rows = {row['title']: row for row in _table(data, 'services')['rows']}

    assert set(rows) == {'Cut', 'Beard', 'Wax'}
    assert rows['Cut']['sold'] == 5 and rows['Cut']['revenue'] == 3800.0
    assert rows['Cut']['avg_price'] == pytest.approx(760.0)
    assert rows['Beard']['sold'] == 2 and rows['Beard']['revenue'] == 900.0
    assert rows['Wax']['sold'] == 2 and rows['Wax']['revenue'] == 1300.0
    assert sum(row['revenue_share'] for row in rows.values()) == pytest.approx(100.0)
    assert rows['Cut']['revenue_share'] == pytest.approx(3800 / 6000 * 100)
    assert [row['title'] for row in _table(data, 'services')['rows']] == ['Cut', 'Wax', 'Beard']
    assert data['charts'][0]['labels'] == ['Cut', 'Wax', 'Beard']
    assert _cards(data) == {'Услуг оказано': 9, 'Выручка услуг': 6000.0, 'Средняя цена услуги': pytest.approx(6000 / 9)}


@pytest.mark.asyncio
async def test_services_table_is_not_truncated(async_session):
    async_session.add_all([Group(id=1, title='G'), Company(id=1, title='Salon', group_id=1)])
    await async_session.flush()
    async_session.add_all([_visit(1, None)])
    await async_session.flush()
    for index in range(40):
        async_session.add(_line(index + 1, 1, 100 + index, f'Service {index:02}'))
        async_session.add(_payment(index + 1, 1, 100 + index, float(index + 1)))
    await async_session.commit()

    data = await _report(async_session, 'avg_check_by_service')

    assert len(_table(data, 'services')['rows']) == 40


@pytest.mark.asyncio
async def test_comparison_chart_carries_every_service_so_a_riser_still_has_a_previous_point(async_session):
    """A service in this window's top 12 that ranked 20th last window must still get its previous value."""
    async_session.add_all([Group(id=1, title='G'), Company(id=1, title='Salon', group_id=1)])
    await async_session.flush()
    july = date(2026, 7, 10)
    for index in range(20):
        # August: Service 19 earns most. July: it earned least.
        for visit_id, day, revenue in ((index + 1, DAY, index + 1), (index + 101, july, 20 - index)):
            async_session.add(_visit(visit_id, None, day=day))
            await async_session.flush()
            async_session.add(_line(visit_id, visit_id, 100 + index, f'Service {index:02}'))
            async_session.add(_payment(visit_id, visit_id, 100 + index, float(revenue), day=day))
    await async_session.commit()

    data = await dashboard_reports.fetch_report_data(
        async_session, 'avg_check_by_service', *WINDOW, company_id=1,
        compare_start=date(2026, 7, 1), compare_end=date(2026, 7, 31),
    )

    current = next(item for item in data['charts'] if item['id'] == 'service_revenue')
    previous = next(item for item in data['comparison']['charts'] if item['id'] == 'service_revenue')
    assert len(current['labels']) == 12 and current['labels'][0] == 'Service 19'
    # The comparison run ranked all 20 services, and the block keeps exactly the current top-12 labels.
    assert set(previous['labels']) == set(current['labels'])
    assert previous['datasets'][0]['data'][previous['labels'].index('Service 19')] == 1.0


@pytest.mark.asyncio
async def test_payment_titled_only_by_visit_line_lands_on_that_title(seeded):
    """Wax has no catalog row and its payments carry the visit's external id: the title must come from the line."""
    top = await dashboard_service.fetch_top_services(
        seeded, *WINDOW, company_id=1, limit=None, factual_at=NOW
    )
    by_title = {row['title']: row for row in top}

    assert set(by_title) == {'Cut', 'Beard', 'Wax'}
    assert by_title['Wax']['revenue'] == 1300.0
    assert by_title['Wax']['sold'] == 2
    assert all(row['sold'] > 0 for row in top)


@pytest.mark.asyncio
async def test_services_reconcile_with_the_overview(seeded):
    overview = await dashboard_service.fetch_summary(
        seeded, *WINDOW, company_id=1, factual_at=NOW
    )
    for report_id, revenue_card in (
        ('avg_check_by_service', 'Выручка услуг'),
        ('service_staff_profit', 'Выручка услуг'),
    ):
        data = await _report(seeded, report_id)
        cards = _cards(data)
        assert cards[revenue_card] == overview['revenue']['service_revenue'] == 6000.0
        assert cards['Услуг оказано'] == overview['revenue']['service_count'] == 9.0


@pytest.mark.asyncio
async def test_services_report_respects_the_staff_filter(seeded):
    data = await _report(seeded, 'avg_check_by_service', staff_id=1)
    rows = {row['title']: row for row in _table(data, 'services')['rows']}

    assert set(rows) == {'Cut', 'Beard', 'Wax'}
    assert rows['Cut']['sold'] == 3 and rows['Cut']['revenue'] == 2100.0
    assert _cards(data)['Выручка услуг'] == 2100.0 + 500.0 + 700.0


@pytest.mark.asyncio
async def test_staff_services_table_is_a_long_table_with_unique_keys(seeded):
    data = await _report(seeded, 'service_staff_profit')
    staff_table = _table(data, 'staff_services')
    rows = staff_table['rows']

    assert staff_table['row_key'] == 'key'
    assert len({row['key'] for row in rows}) == len(rows) == 7
    assert [(row['staff_name'], row['title']) for row in rows] == [
        ('Anna', 'Cut'),
        ('Anna', 'Wax'),
        ('Anna', 'Beard'),
        ('Boris', 'Cut'),
        ('Boris', 'Beard'),
        ('Без мастера', 'Cut'),
        ('Без мастера', 'Wax'),
    ]
    anna_cut = rows[0]
    assert anna_cut['company_title'] == 'Salon'
    assert anna_cut['sold'] == 3 and anna_cut['revenue'] == 2100.0
    assert anna_cut['avg_price'] == pytest.approx(700.0)
    assert sum(row['revenue'] for row in rows) == 6000.0
    assert _cards(data) == {'Мастеров': 2, 'Услуг оказано': 9, 'Выручка услуг': 6000.0}


@pytest.mark.asyncio
async def test_staff_services_filter_keeps_only_that_master(seeded):
    data = await _report(seeded, 'service_staff_profit', staff_id=2)
    rows = _table(data, 'staff_services')['rows']

    assert {row['staff_name'] for row in rows} == {'Boris'}
    assert _cards(data)['Выручка услуг'] == 1300.0


async def _add_administrator_visit(db, *, position='Администратор'):
    """Visit 6: Wax by staff 3 (Vera), 300 paid."""
    db.add(Staff(id=3, name='Vera', position=position, company_id=1))
    await db.flush()
    db.add_all([_visit(6, 3), _line(11, 6, 12, 'Wax'), _payment(10, 6, 12, 300.0)])
    await db.commit()


@pytest.mark.asyncio
async def test_administrator_as_a_master_gets_her_own_table_and_the_total_still_matches_the_overview(
    seeded, monkeypatch,
):
    """An administrator listed among the masters skews the masters' picture; dropped rows would break the total."""
    monkeypatch.setattr(dashboard_service, 'factual_now', lambda: NOW)
    await _add_administrator_visit(seeded)
    overview = await dashboard_service.fetch_summary(seeded, *WINDOW, 1, factual_at=NOW)

    data = await _report(seeded, 'service_staff_profit')
    master_rows = _table(data, 'staff_services')['rows']
    administrator_rows = _table(data, 'administrator_services')['rows']

    assert 'Vera' not in {row['staff_name'] for row in master_rows}
    assert [(row['staff_name'], row['title'], row['revenue']) for row in administrator_rows] == [('Vera', 'Wax', 300.0)]
    cards = _cards(data)
    assert cards['Мастеров'] == 2
    assert cards['Выручка услуг'] == overview['revenue']['service_revenue'] == 6300.0
    assert cards['Услуг оказано'] == overview['revenue']['service_count'] == 10.0
    assert len(notes_titled(data, reports_services.NOTE_ADMINISTRATORS_APART)) == 1


@pytest.mark.asyncio
async def test_report_without_administrators_carries_an_empty_hidden_table_and_no_note(seeded):
    data = await _report(seeded, 'service_staff_profit')
    administrator_table = _table(data, 'administrator_services')

    assert administrator_table['rows'] == []
    assert administrator_table['hide_when_empty'] is True
    assert notes_titled(data, reports_services.NOTE_ADMINISTRATORS_APART) == []


@pytest.mark.asyncio
async def test_month_role_comes_from_the_plan_not_from_the_position(seeded):
    """The plan calls Vera a barber this month: the position alone must not send her work to the administrators."""
    await _add_administrator_visit(seeded)
    seeded.add(PlanMetric(
        period_start=WINDOW[0], period_end=WINDOW[1], company_id=1, staff_id=3, staff_category='barber',
        metric_code='clients', value=10.0, source='google_sheet', updated_at=NOW,
    ))
    await seeded.commit()

    data = await _report(seeded, 'service_staff_profit')

    assert 'Vera' in {row['staff_name'] for row in _table(data, 'staff_services')['rows']}
    assert _table(data, 'administrator_services')['rows'] == []
    assert _cards(data)['Мастеров'] == 3


@pytest.mark.asyncio
async def test_employee_who_changed_role_inside_the_window_stays_with_the_masters(seeded):
    """July as a barber, August as an administrator: a window over both holds her own work as a master."""
    await _add_administrator_visit(seeded)
    seeded.add(PlanMetric(
        period_start=date(2026, 7, 1), period_end=date(2026, 7, 31), company_id=1, staff_id=3,
        staff_category='barber', metric_code='clients', value=10.0, source='google_sheet', updated_at=NOW,
    ))
    await seeded.commit()

    both_months = await dashboard_reports.fetch_report_data(
        seeded, 'service_staff_profit', date(2026, 7, 1), WINDOW[1], company_id=1,
    )
    august = await _report(seeded, 'service_staff_profit')

    assert 'Vera' in {row['staff_name'] for row in _table(both_months, 'staff_services')['rows']}
    assert _table(both_months, 'administrator_services')['rows'] == []
    assert [row['staff_name'] for row in _table(august, 'administrator_services')['rows']] == ['Vera']


@pytest.mark.asyncio
async def test_combos_count_a_visit_once_per_pair(seeded):
    data = await _report(seeded, 'service_combos')
    rows = {row['pair']: row for row in _table(data, 'combos')['rows']}

    # Visit 1 repeats Cut on two lines: it still forms one Beard+Cut and one Cut+Wax pair.
    assert rows == {
        'Beard + Cut': {'pair': 'Beard + Cut', 'visits': 2, 'share': pytest.approx(2 / 3 * 100)},
        'Cut + Wax': {'pair': 'Cut + Wax', 'visits': 2, 'share': pytest.approx(2 / 3 * 100)},
        'Beard + Wax': {'pair': 'Beard + Wax', 'visits': 1, 'share': pytest.approx(1 / 3 * 100)},
    }
    assert _table(data, 'combos')['row_key'] == 'pair'
    # Visits 1, 2, 3 have two or more services; visit 4 has one; visit 5 is not completed.
    assert _cards(data) == {'Визитов с 2+ услугами': 3, 'Доля таких визитов': pytest.approx(3 / 4 * 100)}


@pytest.mark.asyncio
async def test_combos_respect_the_staff_filter(seeded):
    data = await _report(seeded, 'service_combos', staff_id=1)

    assert [row['pair'] for row in _table(data, 'combos')['rows']] == ['Beard + Cut', 'Beard + Wax', 'Cut + Wax']
    assert _cards(data) == {'Визитов с 2+ услугами': 1, 'Доля таких визитов': pytest.approx(50.0)}


@pytest.mark.asyncio
async def test_combos_table_exactly_at_the_cap_does_not_claim_to_be_cut(async_session, monkeypatch):
    """A note about "the most frequent pairs" on a table that holds every pair sends the reader looking for a tail."""
    monkeypatch.setattr(reports_services, 'COMBO_TABLE_LIMIT', 3)
    async_session.add_all([Group(id=1, title='G'), Company(id=1, title='Salon', group_id=1)])
    await async_session.flush()
    async_session.add_all([_visit(1, None), _visit(2, None)])
    await async_session.flush()
    # Visit 1: three services make exactly three pairs.
    async_session.add_all([_line(1, 1, 100, 'A'), _line(2, 1, 101, 'B'), _line(3, 1, 102, 'C')])
    await async_session.commit()

    at_the_cap = await _report(async_session, 'service_combos')

    assert len(_table(at_the_cap, 'combos')['rows']) == 3
    assert reports_services.NOTE_PAIRS_CAPPED not in note_titles(at_the_cap)

    # Visit 2 brings a fourth pair: the table keeps three and says the rest were cut.
    async_session.add_all([_line(4, 2, 100, 'A'), _line(5, 2, 103, 'D')])
    await async_session.commit()
    async_session.info.clear()

    over_the_cap = await _report(async_session, 'service_combos')

    assert len(_table(over_the_cap, 'combos')['rows']) == 3
    (capped,) = notes_titled(over_the_cap, reports_services.NOTE_PAIRS_CAPPED)
    assert capped['kind'] == 'info'  # the cut is a fact about the table, not a fault of the data


@pytest.mark.asyncio
async def test_the_comparison_run_of_combos_does_not_claim_its_uncut_table_is_cut(async_session, monkeypatch):
    """The comparison run keeps every pair (it looks the current ones up by name): a "top pairs" note would lie."""
    monkeypatch.setattr(reports_services, 'COMBO_TABLE_LIMIT', 3)
    async_session.add_all([Group(id=1, title='G'), Company(id=1, title='Salon', group_id=1)])
    await async_session.flush()
    async_session.add(_visit(1, None))
    await async_session.flush()
    async_session.add_all([_line(index + 1, 1, 100 + index, f'S{index}') for index in range(4)])  # six pairs
    await async_session.commit()

    def combos_request(*, for_comparison):
        return ReportRequest(
            db=async_session, base={'cards': [], 'charts': [], 'tables': [], 'notes': []}, start=WINDOW[0],
            end=WINDOW[1], company_id=1, staff_id=None, granularity='day', allowed_company_ids=[1], factual_at=NOW,
            for_comparison=for_comparison,
        )

    comparison = await reports_services.build_service_combos(combos_request(for_comparison=True))
    primary = await reports_services.build_service_combos(combos_request(for_comparison=False))

    assert len(_table(comparison, 'combos')['rows']) == 6
    assert reports_services.NOTE_PAIRS_CAPPED not in note_titles(comparison)
    assert len(_table(primary, 'combos')['rows']) == 3
    assert reports_services.NOTE_PAIRS_CAPPED in note_titles(primary)


@pytest.mark.asyncio
async def test_combos_comparison_run_is_not_capped(async_session):
    """A pair ranked below the table cap in the compared window still gets its previous value."""
    async_session.add_all([Group(id=1, title='G'), Company(id=1, title='Salon', group_id=1)])
    await async_session.flush()
    async_session.add_all([_visit(1, None, day=date(2026, 7, 10)), _visit(2, None)])
    await async_session.flush()
    # July: 12 services in one visit make 66 pairs, all with one visit; Service 10 + Service 11 sorts last.
    for index in range(12):
        async_session.add(_line(index + 1, 1, 100 + index, f'Service {index:02}'))
    # August: only that pair.
    async_session.add_all([_line(101, 2, 110, 'Service 10'), _line(102, 2, 111, 'Service 11')])
    await async_session.commit()

    data = await dashboard_reports.fetch_report_data(
        async_session, 'service_combos', *WINDOW, company_id=1,
        compare_start=date(2026, 7, 1), compare_end=date(2026, 7, 31),
    )

    previous = next(item for item in data['comparison']['tables'] if item['id'] == 'combos')
    assert [(row['pair'], row['visits']) for row in previous['rows']] == [('Service 10 + Service 11', 1)]
