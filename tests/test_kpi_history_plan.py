"""The plan editor works on the KPI groups as they stood in the month it edits, not as they stand today.

Timeline of the seeded tenant (branches 1 and 2): Воск always counts as extra; Борода counts as extra and is archived
from March 2025 on; Брови did not exist before March 2025 and never count as extra; Камуфляж counts as extra from
March 2025 on and did not before.
"""

from datetime import date

import pytest
from sqlalchemy import select

from kpi_groups import PLAN_KPI_GROUP_GONE_DETAIL
from kpi_helpers import SEEDED_AT, group_plan_pct, kpi_group
from models import (
    KPI_HISTORY_START,
    KPI_OPEN_END,
    Company,
    Group,
    PlanBranchGroupSetting,
    PlanMetric,
    PlanStaffInput,
    PortalAuditEvent,
    Staff,
)
from plan_history_helpers import archive_group_from, create_group_from, set_group_stretches
from plan_settings import fetch_plan_settings, save_plan_settings

FEB, MAR = '2025-02', '2025-03'
FEB_START, FEB_END = date(2025, 2, 1), date(2025, 2, 28)
MAR_START, MAR_END = date(2025, 3, 1), date(2025, 3, 31)
WAX, BEARD, BROWS, CAMOUFLAGE = 1, 2, 3, 4


async def _seed(db):
    db.add_all([
        Group(id=1, title='G'),
        Company(id=1, title='One', group_id=1, portal_account_id=1),
        Company(id=2, title='Two', group_id=1, portal_account_id=1),
        Staff(id=10, name='Barber', position='Барбер', company_id=1),
        kpi_group(WAX, 'wax_qty', title='Воск'),
        kpi_group(BEARD, 'kpi_2', title='Борода'),
        kpi_group(BROWS, 'kpi_3', title='Брови', counts_as_extra=False),
        kpi_group(CAMOUFLAGE, 'kpi_4', title='Камуфляж'),
    ])
    await db.commit()
    await archive_group_from(db, BEARD, MAR_START)
    await create_group_from(db, BROWS, MAR_START, counts_as_extra=False)
    await set_group_stretches(db, CAMOUFLAGE, [
        (KPI_HISTORY_START, MAR_START, False, True),
        (MAR_START, KPI_OPEN_END, True, True),
    ])


async def _store_plan(db, start, end, pcts):
    """A planned month as the editor saved it: a barber with 100 clients and the given percents of branch 1."""
    db.add(PlanStaffInput(
        period_start=start, period_end=end, company_id=1, staff_id=10, staff_category='barber',
        clients=100, avg_check_total=1000, updated_at=SEEDED_AT,
    ))
    db.add_all(group_plan_pct(1, group_id, fraction, start, end) for group_id, fraction in pcts.items())
    await db.commit()


async def _editor(db, month, **kwargs):
    db.info.clear()
    return await fetch_plan_settings(db, month, allowed_company_ids=[1, 2], **kwargs)


def _preview(row):
    return {cell['code']: cell['value'] for cell in row['preview']}


def _staff_row():
    return {'company_id': 1, 'staff_id': 10, 'staff_category': 'barber', 'clients': 100, 'avg_check_total': 1000}


async def _save(db, month, pcts, **kwargs):
    branch = {'company_id': 1, 'group_pcts': {str(group_id): pct for group_id, pct in pcts.items()}}
    return await save_plan_settings(
        db, month, [branch], [_staff_row()], actor_user_id=None, portal_account_id=None, **kwargs
    )


async def _stored_pcts(db, start):
    rows = await db.execute(select(PlanBranchGroupSetting).where(PlanBranchGroupSetting.period_start == start))
    return {row.group_id: row.pct for row in rows.scalars()}


@pytest.mark.asyncio
async def test_the_editor_lists_the_groups_and_flags_of_the_month_it_edits_not_those_of_today(async_session):
    """Catches an old month that loses the group archived since (its percent hidden) or lists one not yet created."""
    await _seed(async_session)

    february = await _editor(async_session, FEB)
    march = await _editor(async_session, MAR)

    assert [group['id'] for group in february['groups']] == [WAX, BEARD, CAMOUFLAGE]
    assert [group['id'] for group in march['groups']] == [WAX, BROWS, CAMOUFLAGE]
    assert set(february['branches'][0]['group_pcts']) == {str(WAX), str(BEARD), str(CAMOUFLAGE)}
    assert set(march['branches'][0]['group_pcts']) == {str(WAX), str(BROWS), str(CAMOUFLAGE)}
    flag = {group['id']: group['counts_as_extra'] for group in february['groups']}
    assert (flag[CAMOUFLAGE], {group['id']: group['counts_as_extra'] for group in march['groups']}[CAMOUFLAGE]) == (
        False, True,
    )


@pytest.mark.asyncio
async def test_the_editor_of_an_old_month_previews_the_extras_with_the_groups_and_flags_it_had(async_session):
    """Catches the preview of a closed month summing today's extra groups instead of its own."""
    await _seed(async_session)
    await _store_plan(async_session, FEB_START, FEB_END, {WAX: 0.1, BEARD: 0.2, CAMOUFLAGE: 0.3})

    data = await _editor(async_session, FEB)

    for preview in (_preview(data['staff'][0]), _preview(data['branches'][0])):
        assert (preview['wax_qty'], preview['kpi_2'], preview['kpi_4']) == (10.0, 20.0, 30.0)
        # Борода counted then (archived since), Камуфляж did not (counts as extra since).
        assert preview['extra_services_qty'] == 30.0


@pytest.mark.asyncio
async def test_the_editor_of_a_month_after_the_archive_hides_the_group_and_its_extras_share(async_session):
    """Catches an archived group that still shows a column or adds to the extras plan in the months after it left."""
    await _seed(async_session)
    await _store_plan(async_session, MAR_START, MAR_END, {WAX: 0.1, BEARD: 0.2, BROWS: 0.4, CAMOUFLAGE: 0.3})

    data = await _editor(async_session, MAR)

    assert BEARD not in [group['id'] for group in data['groups']]
    assert str(BEARD) not in data['branches'][0]['group_pcts']
    for preview in (_preview(data['staff'][0]), _preview(data['branches'][0])):
        assert 'kpi_2' not in preview
        # Воск and Камуфляж count as extra in March; Брови has a plan but never counted.
        assert (preview['kpi_3'], preview['extra_services_qty']) == (40.0, 40.0)


@pytest.mark.asyncio
async def test_saving_an_old_month_accepts_a_percent_for_a_group_archived_since(async_session):
    """Catches a refusal (400) of a group that was active in the month being saved but is archived today."""
    await _seed(async_session)

    saved = await _save(async_session, FEB, {WAX: 10, BEARD: 20})

    assert await _stored_pcts(async_session, FEB_START) == {WAX: pytest.approx(0.1), BEARD: pytest.approx(0.2)}
    assert saved['branches'][0]['group_pcts'][str(BEARD)] == 20.0
    assert _preview(saved['staff'][0])['extra_services_qty'] == 30.0


@pytest.mark.asyncio
async def test_saving_the_month_of_the_archive_refuses_the_group_with_the_unchanged_error(async_session):
    await _seed(async_session)

    with pytest.raises(ValueError) as refused:
        await _save(async_session, MAR, {BEARD: 20})

    assert str(refused.value) == PLAN_KPI_GROUP_GONE_DETAIL.format(group_id=BEARD, company_id=1)
    assert await _stored_pcts(async_session, MAR_START) == {}


@pytest.mark.asyncio
async def test_saving_a_month_before_a_group_existed_refuses_its_percent(async_session):
    """Catches a percent stored for a group in a month it was not yet created in (a plan nobody could ever see)."""
    await _seed(async_session)

    with pytest.raises(ValueError) as refused:
        await _save(async_session, FEB, {BROWS: 10})

    assert str(refused.value) == PLAN_KPI_GROUP_GONE_DETAIL.format(group_id=BROWS, company_id=1)
    assert await _stored_pcts(async_session, FEB_START) == {}


@pytest.mark.asyncio
async def test_copying_an_old_month_forward_drops_the_groups_archived_since(async_session):
    """Catches a percent copied into a month for a group that no longer exists there (it would ride along unseen)."""
    await _seed(async_session)
    await _store_plan(async_session, FEB_START, FEB_END, {WAX: 0.1, BEARD: 0.2, CAMOUFLAGE: 0.3})

    data = await _editor(async_session, MAR, copy_from=FEB)

    pcts = data['branches'][0]['group_pcts']
    assert pcts == {str(WAX): 10.0, str(BROWS): None, str(CAMOUFLAGE): 30.0}
    preview = _preview(data['staff'][0])
    assert 'kpi_2' not in preview
    # Камуфляж counts as extra in March, so it joins Воск in the copied month's extras.
    assert preview['extra_services_qty'] == 40.0


@pytest.mark.asyncio
async def test_copying_a_later_month_back_gives_nothing_to_a_group_that_did_not_exist_then(async_session):
    await _seed(async_session)
    await _store_plan(async_session, MAR_START, MAR_END, {WAX: 0.1, BROWS: 0.4})

    data = await _editor(async_session, FEB, copy_from=MAR)

    assert data['branches'][0]['group_pcts'] == {str(WAX): 10.0, str(BEARD): None, str(CAMOUFLAGE): None}


@pytest.mark.asyncio
async def test_a_save_keeps_the_stored_percent_of_a_group_archived_in_that_month_when_it_is_not_listed(async_session):
    """Catches the delete step wiping a percent the editor never showed (the plan returns on restore)."""
    await _seed(async_session)
    await _store_plan(async_session, MAR_START, MAR_END, {WAX: 0.1, BEARD: 0.2})

    await _save(async_session, MAR, {WAX: 15})
    # An explicit empty cell of the archived group asks for nothing either.
    await save_plan_settings(
        async_session, MAR, [{'company_id': 1, 'group_pcts': {str(WAX): 15, str(BEARD): None}}], [_staff_row()],
        actor_user_id=None, portal_account_id=None,
    )

    assert await _stored_pcts(async_session, MAR_START) == {WAX: pytest.approx(0.15), BEARD: pytest.approx(0.2)}


@pytest.mark.asyncio
async def test_a_save_does_not_touch_the_percents_of_the_other_months(async_session):
    await _seed(async_session)
    await _store_plan(async_session, FEB_START, FEB_END, {WAX: 0.1, BEARD: 0.2})

    await _save(async_session, MAR, {WAX: 30})

    assert await _stored_pcts(async_session, FEB_START) == {WAX: pytest.approx(0.1), BEARD: pytest.approx(0.2)}


async def _last_audit(db) -> dict:
    event = (await db.execute(
        select(PortalAuditEvent).where(PortalAuditEvent.action == 'plan_settings.updated').order_by(
            PortalAuditEvent.id.desc()
        )
    )).scalars().first()
    return event.metadata_json


@pytest.mark.asyncio
async def test_saving_an_old_month_again_unchanged_is_not_an_edit_even_for_a_group_archived_since(async_session):
    """Catches a spurious "edited" verdict: the month's stored percent of the archived group must count as stored, or
    every re-save of an old month would replace the imported plan rows of the branch."""
    await _seed(async_session)
    await _save(async_session, FEB, {WAX: 10, BEARD: 20})

    await _save(async_session, FEB, {WAX: 10, BEARD: 20})

    assert (await _last_audit(async_session))['edited_company_ids'] == []


@pytest.mark.asyncio
async def test_the_stored_extras_plan_of_a_saved_month_sums_the_groups_that_counted_as_extra_in_it(async_session):
    """Catches plan rows generated with today's flags: Камуфляж counts as extra only from March."""
    await _seed(async_session)

    await _save(async_session, FEB, {WAX: 10, BEARD: 20, CAMOUFLAGE: 30})
    await _save(async_session, MAR, {WAX: 10, BROWS: 40, CAMOUFLAGE: 30})

    async def stored_extras(start):
        return await async_session.scalar(select(PlanMetric.value).where(
            PlanMetric.period_start == start, PlanMetric.staff_id == 10, PlanMetric.metric_code == 'extra_services_qty',
        ))

    assert await stored_extras(FEB_START) == 30.0
    assert await stored_extras(MAR_START) == 40.0
