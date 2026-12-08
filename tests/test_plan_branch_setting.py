"""The branch's percent rules are looked up by the exact (period start, period end, branch)."""

from datetime import date, datetime

import pytest

import dashboard_service
from models import Company, Group, PlanBranchSetting

SAVED_AT = datetime(2025, 1, 1)
JANUARY = (date(2025, 1, 1), date(2025, 1, 31))
OPZ_BY_SETTING = {
    # (company, start, end): opz_pct. Each neighbour differs from the first in exactly one of the three keys.
    (1, date(2025, 1, 1), date(2025, 1, 31)): 11.0,
    (1, date(2025, 1, 15), date(2025, 1, 31)): 22.0,
    (1, date(2025, 1, 1), date(2025, 1, 30)): 33.0,
    (2, date(2025, 1, 1), date(2025, 1, 31)): 44.0,
}


@pytest.mark.asyncio
@pytest.mark.parametrize(('company_id', 'start', 'end'), list(OPZ_BY_SETTING))
async def test_a_setting_is_found_by_its_period_start_end_and_branch_together(async_session, company_id, start, end):
    """Dropping any one key from the lookup hands a branch the rules of another period or another branch."""
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='First', group_id=1),
        Company(id=2, title='Second', group_id=1),
        *[
            PlanBranchSetting(company_id=c, period_start=s, period_end=e, opz_pct=opz, updated_at=SAVED_AT)
            for (c, s, e), opz in OPZ_BY_SETTING.items()
        ],
    ])
    await async_session.commit()

    setting = await dashboard_service._plan_branch_setting(async_session, start, end, company_id)

    assert setting.opz_pct == OPZ_BY_SETTING[(company_id, start, end)]


@pytest.mark.asyncio
async def test_a_period_without_a_saved_setting_has_none(async_session):
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='First', group_id=1),
        PlanBranchSetting(company_id=1, period_start=JANUARY[0], period_end=JANUARY[1], updated_at=SAVED_AT),
    ])
    await async_session.commit()

    assert await dashboard_service._plan_branch_setting(async_session, date(2025, 2, 1), date(2025, 2, 28), 1) is None
