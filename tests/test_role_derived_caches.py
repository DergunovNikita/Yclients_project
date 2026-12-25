"""Per-request caches that hold an answer derived from the roles must not outlive a plan save in the same session."""

from datetime import date, datetime

import pytest

import admin_attribution
import dashboard_service
import manual_fact_editor
import staff_roles
from models import Company, Group, PlanMetric, Staff
from plan_settings import save_plan_settings

MONTH = '2025-01'
START, END = date(2025, 1, 1), date(2025, 1, 31)
FACTUAL_AT = datetime(2025, 1, 20, 9, 0)
BRANCH = {'company_id': 1, 'cosmo_pct': 5, 'opz_pct': 20, 'cosmo_price': 300, 'group_pcts': {}}
BECOMES_AN_ADMINISTRATOR = {
    'company_id': 1, 'staff_id': 20, 'staff_category': 'administrator', 'clients': 80, 'reviews_qty': 5,
}


@pytest.mark.asyncio
async def test_role_derived_caches_do_not_survive_a_plan_save(async_session, freeze_now):
    """Catches a role-derived cache missing from the list a plan save drops.

    The save changes the plan category every role comes from, so whatever the session read about who is an
    administrator before it, in whatever cache, is stale after it. Each cache that must be dropped is read first
    (and proven to be filled, so a misspelt name in the list cannot pass unnoticed), and the answers are compared
    afterwards: a cache added to the readers and forgotten by the save fails here, not in a rarely read screen.
    """
    async_session.add_all([
        Group(id=1, title='G'),
        Company(id=1, title='A', group_id=1, portal_account_id=1),
        Staff(id=20, name='Person 20', position='Администратор', company_id=1),
        # An earlier plan put the person in the chair for the month, which outweighs the position. A derived code,
        # not an editor input: the save pins the category of the inputs it finds, and this one has to change it.
        PlanMetric(
            period_start=START, period_end=END, company_id=1, staff_id=20, staff_category='barber',
            metric_code='opz_qty', value=10.0, updated_at=datetime(2025, 1, 1),
        ),
    ])
    await async_session.commit()
    freeze_now(FACTUAL_AT)

    async def what_this_session_reads():
        scope = await admin_attribution.administrator_service_scope(
            async_session, START, END, 20, factual_at=FACTUAL_AT,
        )
        roles = await staff_roles.administrator_role_periods_by_company(async_session, START, END, [1])
        month_rows = await manual_fact_editor.current_month_administrator_keys(async_session, {(1, 20)})
        segments = await dashboard_service._staff_opz_segments(async_session, START, END, START, END, 1, 20)
        return (
            scope.is_administrator,
            bool(roles[1].get(20)),
            (1, 20) in month_rows,
            [segment.records is not None for segment in segments],
        )

    assert await what_this_session_reads() == (False, False, False, [False])
    assert all(async_session.info.get(name) for name in staff_roles.ROLE_DERIVED_CACHES)

    await save_plan_settings(
        async_session, MONTH, [BRANCH], [BECOMES_AN_ADMINISTRATOR], actor_user_id=None, portal_account_id=None,
    )

    assert await what_this_session_reads() == (True, True, True, [True])
