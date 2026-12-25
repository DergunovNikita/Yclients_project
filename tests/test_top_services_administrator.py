"""The top-services figures of a selected administrator: only the visits of his shifts count, in revenue too."""

from datetime import date, datetime, time

import pytest

import dashboard_service
from kpi_helpers import extra_service
from sync_control import STAFF_SCHEDULE_SOURCE
from models import (
    AccountCatalog,
    Appointment,
    Company,
    FinancialTransaction,
    Group,
    Staff,
    StaffSchedule,
    SyncSourceState,
    Transaction,
)

NOW = datetime(2025, 2, 1, 12)


@pytest.mark.postgres_only
@pytest.mark.asyncio
@pytest.mark.parametrize('only_extra', [False, True])
async def test_top_services_revenue_of_an_administrator_covers_only_the_visits_of_his_shifts(async_session, only_extra):
    """A payment for a visit outside his shift must not reach his revenue, in the plain and in the extras ranking."""
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(portal_account_id=1, id=1, title='Salon', group_id=1, timezone='Europe/Moscow',
                reporting_start_date=date(2025, 1, 1)),
        Staff(id=1, name='Barber', position='Барбер', company_id=1),
        Staff(id=2, name='Admin', position='Администратор', company_id=1),
        AccountCatalog(company_id=1, account_id=1, title='Наличные', updated_at=datetime(2025, 1, 1)),
        *extra_service(1, 10),
        StaffSchedule(staff_id=2, company_id=1, date=date(2025, 1, 10), slot_from=time(10), slot_to=time(12)),
        SyncSourceState(company_id=1, source=STAFF_SCHEDULE_SOURCE,
                        period_start=date(2024, 12, 31), period_end=date(2025, 1, 31)),
    ])
    await async_session.flush()
    for visit_id, hour in ((1, 7), (2, 12)):  # 10:30 and 15:30 Moscow: inside the shift, outside it
        async_session.add_all([
            Appointment(id=visit_id, company_id=1, staff_id=1, client_id=visit_id, date=date(2025, 1, 10),
                        datetime=datetime(2025, 1, 10, hour, 30), attendance=1),
            Transaction(id=visit_id, appointment_id=visit_id, company_id=1, service_id=10, service_title='Extra',
                        amount=1),
            FinancialTransaction(id=visit_id, company_id=1, account_id=1, record_id=visit_id, master_id=1,
                                 sold_item_id=10, sold_item_type='service', date=datetime(2025, 1, 10, 13),
                                 amount=300.0 * visit_id),
        ])
    await async_session.commit()

    rows = await dashboard_service.fetch_top_services(
        async_session, date(2025, 1, 1), date(2025, 1, 31), company_id=1, staff_id=2, factual_at=NOW,
        use_administrator_schedule=True, only_extra=only_extra,
    )

    assert [(row['sold'], row['revenue']) for row in rows] == [(1, 300.0)]
