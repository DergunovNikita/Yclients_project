"""The branch's percent rules are looked up by the exact (period start, period end, branch)."""

from datetime import date, datetime

import pytest

from dashboard_service import fetch_plan_fact
from models import Company, Group, PlanBranchSetting

SAVED_AT = datetime(2025, 1, 1)
OPZ_BY_SETTING = {
    # (company, start, end): (stored fraction, percent shown). Each neighbour differs from the first in one key.
    (1, date(2025, 1, 1), date(2025, 1, 31)): (0.11, 11.0),
    (1, date(2025, 1, 15), date(2025, 1, 31)): (0.22, 22.0),
    (1, date(2025, 1, 1), date(2025, 1, 30)): (0.33, 33.0),
    (2, date(2025, 1, 1), date(2025, 1, 31)): (0.44, 44.0),
}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('company_id', 'start', 'end', 'expected_rules'),
    [
        *[(c, s, e, {'opz_qty': shown}) for (c, s, e), (_, shown) in OPZ_BY_SETTING.items()],
        pytest.param(1, date(2025, 2, 1), date(2025, 2, 28), None, id='a period nothing is saved for'),
    ],
)
async def test_a_branch_gets_the_rules_saved_for_its_own_period_start_end_and_branch_together(
    async_session, company_id, start, end, expected_rules
):
    """Dropping any one key from the lookup hands a branch the rules of another period or another branch."""
    async_session.add_all([
        Group(id=1, title='G1'),
        Company(id=1, title='First', group_id=1),
        Company(id=2, title='Second', group_id=1),
        *[
            PlanBranchSetting(company_id=c, period_start=s, period_end=e, opz_pct=opz, updated_at=SAVED_AT)
            for (c, s, e), (opz, _) in OPZ_BY_SETTING.items()
        ],
    ])
    await async_session.commit()

    result = await fetch_plan_fact(async_session, start, end, company_id=company_id)

    assert result['plan_rules'] == expected_rules
