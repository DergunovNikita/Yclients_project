"""History of KPI-group edits: a group's flag and archive state and a service's group take effect from the first day of
the current month and leave every earlier month as it was counted.

The write side only (`kpi_group_admin`) and the editor screens that show the state now; the fact side that reads the
stretches back by visit date is pinned in `test_kpi_history_facts.py`.

A membership stretch points at the period of its group it lies in (`group_period_from`) and never straddles a boundary
of its group's stretches (invariant I): the tests of group state changes and regroups below read the pointers, and one
property test drives random edits and checks the invariant and the classification of visits after every step.
"""

import random
from datetime import date, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import insert, select

import kpi_group_admin
import kpi_groups
from kpi_helpers import SEEDED_AT, classified_lines, group_member, kpi_group, seed_service_lines
from models import (
    KPI_HISTORY_START as HISTORY_START,
    KPI_OPEN_END as OPEN_END,
    Company,
    Group,
    KpiGroup,
    KpiGroupPeriod,
    KpiGroupService,
    PortalAccount,
    PortalAuditEvent,
    PortalBranch,
    ServiceCatalog,
)

NOW = datetime(2026, 1, 1)
JUNE = date(2026, 6, 1)
JULY = date(2026, 7, 1)
MAY = date(2026, 5, 1)
APRIL = date(2026, 4, 1)
BRANCH = 1
WAX, SPA, HAIR = 1, 2, 3


@pytest_asyncio.fixture
async def seeded(async_session):
    """One tenant and branch; Wax (extra) and Spa (not extra) have always existed, services 10 and 11 are in Wax and
    Spa from the beginning, 12 is reviewed without a group, 13 was never reviewed."""
    async_session.add_all([
        Group(id=1, title='G'),
        PortalAccount(id=1, label='Tenant', created_at=NOW),
        Company(id=BRANCH, title='Alpha', group_id=1, portal_account_id=1),
        PortalBranch(portal_account_id=1, company_id=BRANCH),
    ])
    await async_session.flush()
    async_session.add_all([
        kpi_group(WAX, 'wax_qty', title='Wax'),
        kpi_group(SPA, 'spa', title='Spa', counts_as_extra=False),
        kpi_group(HAIR, 'hair', title='Hair'),
    ])
    await async_session.flush()
    async_session.add_all([
        *[
            ServiceCatalog(
                company_id=BRANCH, service_id=service_id, title=f'Service {service_id}', category_title='Care',
                is_active=True, updated_at=NOW,
            )
            for service_id in (10, 11, 12, 13)
        ],
        group_member(BRANCH, 10, WAX), group_member(BRANCH, 11, SPA), group_member(BRANCH, 12, None),
    ])
    await async_session.commit()
    return async_session


def _edit_group(db, group_id, **fields):
    return kpi_group_admin.update_groups(
        db, portal_account_id=1, actor_user_id=None, changes=[{'id': group_id, **fields}]
    )


def _regroup(db, *changes):
    """Each change is `(service_id, group_id)`."""
    return kpi_group_admin.save_service_management(
        db,
        row_changes=[
            {'company_id': BRANCH, 'service_id': service_id, 'kpi_group_id': group_id}
            for service_id, group_id in changes
        ],
        allowed_company_ids=None,
        actor_user_id=None,
        portal_account_id=1,
    )


async def _periods(db, group_id):
    rows = await db.execute(
        select(
            KpiGroupPeriod.valid_from, KpiGroupPeriod.valid_to, KpiGroupPeriod.counts_as_extra, KpiGroupPeriod.is_active
        )
        .where(KpiGroupPeriod.group_id == group_id)
        .order_by(KpiGroupPeriod.valid_from)
    )
    return [tuple(row) for row in rows]


async def _mirror(db, group_id):
    row = (
        await db.execute(select(KpiGroup.counts_as_extra, KpiGroup.is_active).where(KpiGroup.id == group_id))
    ).one()
    return tuple(row)


async def _stretches(db, service_id):
    rows = await db.execute(
        select(KpiGroupService.valid_from, KpiGroupService.valid_to, KpiGroupService.group_id)
        .where(KpiGroupService.company_id == BRANCH, KpiGroupService.service_id == service_id)
        .order_by(KpiGroupService.valid_from)
    )
    return [tuple(row) for row in rows]


async def _carried(db, service_id, company_id=BRANCH):
    """The pair's stretches with the group period each points at: `(from, to, group, period_from)`."""
    rows = await db.execute(
        select(
            KpiGroupService.valid_from, KpiGroupService.valid_to, KpiGroupService.group_id,
            KpiGroupService.group_period_from,
        )
        .where(KpiGroupService.company_id == company_id, KpiGroupService.service_id == service_id)
        .order_by(KpiGroupService.valid_from)
    )
    return [tuple(row) for row in rows]


async def _audit(db, action):
    events = await db.execute(select(PortalAuditEvent).where(PortalAuditEvent.action == action))
    return list(events.scalars())


# --- a group's flag and archive state ------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_clearing_the_flag_keeps_earlier_months_as_counted_and_starts_a_stretch_this_month(seeded, freeze_now):
    """Catches the flag edit overwriting the single stretch: every past month's extra-service plan and fact would
    move with it, which is what the history exists to stop."""
    freeze_now(datetime(2026, 6, 10, 9, 0))

    await _edit_group(seeded, WAX, counts_as_extra=False)

    assert await _periods(seeded, WAX) == [
        (HISTORY_START, JUNE, True, True),
        (JUNE, OPEN_END, False, True),
    ]
    assert await _mirror(seeded, WAX) == (False, True)


@pytest.mark.asyncio
async def test_a_second_edit_in_the_same_month_changes_the_open_stretch_in_place(seeded, freeze_now):
    """Catches every edit opening a stretch: three edits in a month would leave a trail of one-day-old stretches."""
    freeze_now(datetime(2026, 6, 10, 9, 0))
    await _edit_group(seeded, WAX, counts_as_extra=False)

    freeze_now(datetime(2026, 6, 25, 9, 0))
    await _edit_group(seeded, WAX, counts_as_extra=True)

    assert await _periods(seeded, WAX) == [
        (HISTORY_START, JUNE, True, True),
        (JUNE, OPEN_END, True, True),
    ]
    assert await _mirror(seeded, WAX) == (True, True)


@pytest.mark.asyncio
async def test_an_edit_in_a_later_month_closes_the_stretch_of_the_month_before_it(seeded, freeze_now):
    freeze_now(datetime(2026, 6, 10, 9, 0))
    await _edit_group(seeded, WAX, counts_as_extra=False)

    freeze_now(datetime(2026, 7, 2, 9, 0))
    await _edit_group(seeded, WAX, counts_as_extra=True)

    assert await _periods(seeded, WAX) == [
        (HISTORY_START, JUNE, True, True),
        (JUNE, JULY, False, True),
        (JULY, OPEN_END, True, True),
    ]


@pytest.mark.asyncio
async def test_archiving_and_restoring_in_different_months_leaves_the_months_between_archived(seeded, freeze_now):
    """Catches archive state staying a single value: restoring in July would bring Wax back into May and June."""
    freeze_now(datetime(2026, 5, 10, 9, 0))
    await _edit_group(seeded, WAX, is_active=False)
    freeze_now(datetime(2026, 7, 3, 9, 0))
    await _edit_group(seeded, WAX, is_active=True)

    assert await _periods(seeded, WAX) == [
        (HISTORY_START, MAY, True, True),
        (MAY, JULY, True, False),
        (JULY, OPEN_END, True, True),
    ]
    assert await _mirror(seeded, WAX) == (True, True)
    # The catalog of a month reads the stretches: archived in June, active again in July and in April.
    assert [g.code for g in await kpi_groups.active_groups(seeded, [BRANCH], date(2026, 6, 1), date(2026, 6, 30))] == [
        'spa', 'hair',
    ]
    assert 'wax_qty' in [g.code for g in await kpi_groups.active_groups(seeded, [BRANCH], APRIL, date(2026, 4, 30))]


@pytest.mark.asyncio
async def test_an_archive_and_a_flag_edit_in_one_change_write_one_stretch(seeded, freeze_now):
    freeze_now(datetime(2026, 6, 10, 9, 0))

    await _edit_group(seeded, WAX, is_active=False, counts_as_extra=False)

    assert await _periods(seeded, WAX) == [
        (HISTORY_START, JUNE, True, True),
        (JUNE, OPEN_END, False, False),
    ]


@pytest.mark.asyncio
async def test_a_title_or_order_edit_leaves_the_history_alone(seeded, freeze_now):
    """Catches title and order being versioned: a rename would split the history for nothing."""
    freeze_now(datetime(2026, 6, 10, 9, 0))

    await _edit_group(seeded, WAX, title='Wax and sugar', sort_order=9)

    assert await _periods(seeded, WAX) == [(HISTORY_START, OPEN_END, True, True)]
    [event] = await _audit(seeded, 'kpi_group.updated')
    assert 'effective_from' not in event.metadata_json


@pytest.mark.asyncio
async def test_a_flag_edit_that_changes_nothing_writes_no_stretch_and_no_audit(seeded, freeze_now):
    freeze_now(datetime(2026, 6, 10, 9, 0))

    await _edit_group(seeded, WAX, counts_as_extra=True, is_active=True)

    assert await _periods(seeded, WAX) == [(HISTORY_START, OPEN_END, True, True)]
    assert await _audit(seeded, 'kpi_group.updated') == []


@pytest.mark.asyncio
async def test_a_group_edit_audit_names_the_month_the_change_starts_in(seeded, freeze_now):
    freeze_now(datetime(2026, 6, 10, 9, 0))

    await _edit_group(seeded, WAX, counts_as_extra=False)

    [event] = await _audit(seeded, 'kpi_group.updated')
    assert event.metadata_json == {
        'changes': {'counts_as_extra': {'old': True, 'new': False}}, 'effective_from': '2026-06-01',
    }


@pytest.mark.asyncio
async def test_a_group_created_this_month_exists_from_this_month_and_not_before(seeded, freeze_now):
    """Catches a new group starting at the beginning of history: its plan and fact would appear in closed months."""
    freeze_now(datetime(2026, 6, 10, 9, 0))

    created = await kpi_group_admin.create_group(
        seeded, portal_account_id=1, actor_user_id=None, title='Fresh', counts_as_extra=False
    )

    assert await _periods(seeded, created['id']) == [(JUNE, OPEN_END, False, True)]
    codes_in_may = [g.code for g in await kpi_groups.active_groups(seeded, [BRANCH], MAY, date(2026, 5, 31))]
    codes_in_june = [g.code for g in await kpi_groups.active_groups(seeded, [BRANCH], JUNE, date(2026, 6, 30))]
    assert created['code'] not in codes_in_may and created['code'] in codes_in_june
    [event] = await _audit(seeded, 'kpi_group.created')
    assert event.metadata_json['effective_from'] == '2026-06-01'


# --- the group of a service ----------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_regrouping_a_service_closes_its_stretch_this_month_and_opens_a_new_one(seeded, freeze_now):
    """Catches the regroup overwriting the one row: every past visit of the service would move to the new group."""
    freeze_now(datetime(2026, 6, 10, 9, 0))

    await _regroup(seeded, (10, SPA))

    assert await _stretches(seeded, 10) == [(HISTORY_START, JUNE, WAX), (JUNE, OPEN_END, SPA)]


@pytest.mark.asyncio
async def test_a_second_regroup_in_the_same_month_changes_the_open_stretch_in_place(seeded, freeze_now):
    freeze_now(datetime(2026, 6, 10, 9, 0))
    await _regroup(seeded, (10, SPA))

    freeze_now(datetime(2026, 6, 20, 9, 0))
    await _regroup(seeded, (10, HAIR))

    assert await _stretches(seeded, 10) == [(HISTORY_START, JUNE, WAX), (JUNE, OPEN_END, HAIR)]


@pytest.mark.asyncio
async def test_a_regroup_in_a_later_month_closes_the_stretch_of_the_month_before_it(seeded, freeze_now):
    freeze_now(datetime(2026, 6, 10, 9, 0))
    await _regroup(seeded, (10, SPA))

    freeze_now(datetime(2026, 7, 2, 9, 0))
    await _regroup(seeded, (10, WAX))

    assert await _stretches(seeded, 10) == [
        (HISTORY_START, JUNE, WAX), (JUNE, JULY, SPA), (JULY, OPEN_END, WAX),
    ]


@pytest.mark.asyncio
async def test_a_first_assignment_starts_this_month_so_earlier_visits_stay_ungrouped(seeded, freeze_now):
    """Catches a first assignment reaching back to the beginning of history: a service reviewed today would put
    its old visits into a group's closed months."""
    freeze_now(datetime(2026, 6, 10, 9, 0))

    await _regroup(seeded, (13, WAX))

    assert await _stretches(seeded, 13) == [(JUNE, OPEN_END, WAX)]


@pytest.mark.asyncio
async def test_marking_a_service_as_having_no_group_is_a_reviewed_stretch_from_this_month(seeded, freeze_now):
    freeze_now(datetime(2026, 6, 10, 9, 0))

    await _regroup(seeded, (13, None), (10, None))

    assert await _stretches(seeded, 13) == [(JUNE, OPEN_END, None)]
    assert await _stretches(seeded, 10) == [(HISTORY_START, JUNE, WAX), (JUNE, OPEN_END, None)]


@pytest.mark.asyncio
async def test_repeating_the_assignment_in_force_writes_no_stretch_no_stamp_and_no_audit(seeded, freeze_now):
    freeze_now(datetime(2026, 6, 10, 9, 0))

    response = await _regroup(seeded, (10, WAX), (12, None))

    assert await _stretches(seeded, 10) == [(HISTORY_START, OPEN_END, WAX)]
    assert await _stretches(seeded, 12) == [(HISTORY_START, OPEN_END, None)]
    # The answer keeps the stored stamp, not the clock of this save.
    assert [row['mutation_updated_at'] for row in response['rows']] == [SEEDED_AT.isoformat()] * 2
    assert await _audit(seeded, 'kpi_group_services.updated') == []


@pytest.mark.asyncio
async def test_a_regroup_audit_names_the_month_it_starts_in_and_lists_only_changed_rows(seeded, freeze_now):
    freeze_now(datetime(2026, 6, 10, 9, 0))

    await _regroup(seeded, (13, WAX), (10, SPA), (11, SPA))

    [event] = await _audit(seeded, 'kpi_group_services.updated')
    assert event.metadata_json == {
        'rows': [
            {'company_id': BRANCH, 'service_id': 13, 'old_group_id': None, 'new_group_id': WAX, 'old_reviewed': False},
            {'company_id': BRANCH, 'service_id': 10, 'old_group_id': WAX, 'new_group_id': SPA, 'old_reviewed': True},
        ],
        'effective_from': '2026-06-01',
    }


@pytest.mark.asyncio
async def test_a_save_that_finds_the_group_archived_now_is_refused_and_writes_nothing(seeded, freeze_now):
    """The tab was loaded while Wax was active: archiving it this month must refuse the stale pick, as before."""
    freeze_now(datetime(2026, 6, 10, 9, 0))
    await _edit_group(seeded, HAIR, is_active=False)

    with pytest.raises(ValueError, match=kpi_groups.KPI_GROUP_UNAVAILABLE_DETAIL):
        await _regroup(seeded, (13, HAIR))

    assert await _stretches(seeded, 13) == []
    assert await _audit(seeded, 'kpi_group_services.updated') == []


@pytest.mark.asyncio
async def test_a_group_without_a_period_is_refused_instead_of_failing_the_save(seeded, freeze_now):
    """Catches a 500: the previous release's API can create a group between the migration and the swap, and such a
    group has no period row to point a service at."""
    freeze_now(datetime(2026, 6, 10, 9, 0))
    seeded.add(KpiGroup(
        id=77, portal_account_id=1, code='kpi_77', title='Old release', counts_as_extra=True, is_active=True,
        sort_order=9, created_at=SEEDED_AT, updated_at=SEEDED_AT,
    ))
    await seeded.commit()

    with pytest.raises(ValueError, match=kpi_groups.KPI_GROUP_UNAVAILABLE_DETAIL):
        await _regroup(seeded, (13, 77))

    assert await _stretches(seeded, 13) == []


@pytest.mark.asyncio
async def test_a_service_can_move_to_a_group_restored_this_month(seeded, freeze_now):
    freeze_now(datetime(2026, 5, 10, 9, 0))
    await _edit_group(seeded, HAIR, is_active=False)
    freeze_now(datetime(2026, 6, 10, 9, 0))
    await _edit_group(seeded, HAIR, is_active=True)

    await _regroup(seeded, (13, HAIR))

    assert await _stretches(seeded, 13) == [(JUNE, OPEN_END, HAIR)]


@pytest.mark.asyncio
async def test_losing_the_race_for_the_same_first_stretch_is_a_conflict_and_audits_nothing(
    seeded, freeze_now, monkeypatch
):
    """A rival that assigned the same service in the same month first: two pair rows would share the key
    (company, service, month). The loser must see the page's 409 (`KpiGroupsConflict`), not a 500."""
    freeze_now(datetime(2026, 6, 10, 9, 0))
    await seeded.execute(
        insert(KpiGroupService.__table__).values(
            company_id=BRANCH, service_id=13, valid_from=JUNE, valid_to=OPEN_END, group_id=SPA, updated_at=NOW
        )
    )
    await seeded.commit()

    async def read_before_the_rival(db, keys):
        return {}

    monkeypatch.setattr(kpi_group_admin, '_current_memberships', read_before_the_rival)

    with pytest.raises(kpi_group_admin.KpiGroupsConflict):
        await _regroup(seeded, (13, WAX))

    assert await _stretches(seeded, 13) == [(JUNE, OPEN_END, SPA)]
    assert await _audit(seeded, 'kpi_group_services.updated') == []


# --- the screens show the state now --------------------------------------------------------------------------------


async def _listing(db, **filters):
    return await kpi_group_admin.fetch_dashboard_services(db, **filters)


def _group_of(listing):
    return {row['service_id']: row['kpi_group_id'] for row in listing['rows']}


@pytest.mark.asyncio
async def test_the_service_list_has_one_row_per_service_after_several_regroups(seeded, freeze_now):
    """Catches the membership join reading every stretch: a service regrouped twice would be listed three times."""
    freeze_now(datetime(2026, 5, 10, 9, 0))
    await _regroup(seeded, (10, SPA), (13, HAIR))
    freeze_now(datetime(2026, 6, 10, 9, 0))
    await _regroup(seeded, (10, HAIR))
    freeze_now(datetime(2026, 7, 10, 9, 0))
    await _regroup(seeded, (10, WAX))

    listing = await _listing(seeded)

    assert [row['service_id'] for row in listing['rows']] == [10, 11, 12, 13]
    assert listing['total'] == 4
    assert _group_of(listing) == {10: WAX, 11: SPA, 12: None, 13: HAIR}
    assert [row['reviewed'] for row in listing['rows']] == [True, True, True, True]


@pytest.mark.asyncio
async def test_the_group_filters_match_the_stretch_in_force_not_an_old_one(seeded, freeze_now):
    freeze_now(datetime(2026, 5, 10, 9, 0))
    await _regroup(seeded, (10, SPA), (11, None))
    freeze_now(datetime(2026, 6, 10, 9, 0))
    await _regroup(seeded, (10, HAIR))

    async def ids(kpi_group):
        return [row['service_id'] for row in (await _listing(seeded, kpi_group=kpi_group))['rows']]

    # Service 10 was in Wax until May and in Spa until June, but is in Hair now.
    assert await ids(str(WAX)) == []
    assert await ids(str(SPA)) == []
    assert await ids(str(HAIR)) == [10]
    assert await ids('none') == [11, 12]
    assert await ids('unreviewed') == [13]


@pytest.mark.asyncio
async def test_the_extra_filter_and_the_backlog_follow_the_state_now(seeded, freeze_now):
    freeze_now(datetime(2026, 6, 10, 9, 0))
    assert [row['service_id'] for row in (await _listing(seeded, kpi_group='extra'))['rows']] == [10]
    assert (await _listing(seeded))['unreviewed_count'] == 1

    await _edit_group(seeded, WAX, counts_as_extra=False)
    await _regroup(seeded, (13, None))

    after = await _listing(seeded, kpi_group='extra')
    assert after['rows'] == []
    assert (await _listing(seeded))['unreviewed_count'] == 0


@pytest.mark.asyncio
async def test_an_archived_group_is_not_extra_now_even_though_it_was_before_this_month(seeded, freeze_now):
    freeze_now(datetime(2026, 6, 10, 9, 0))
    await _edit_group(seeded, WAX, is_active=False)

    extra = await _listing(seeded, kpi_group='extra')

    assert extra['rows'] == []
    # The archived group stays listed (and pickable by id for the filter); its members keep it.
    assert [group['id'] for group in extra['groups'] if not group['is_active']] == [WAX]
    assert _group_of(await _listing(seeded, kpi_group=str(WAX))) == {10: WAX}


@pytest.mark.asyncio
async def test_the_group_list_counts_each_service_once_whatever_its_history(seeded, freeze_now):
    """Catches `service_count` counting stretches: a service that went Wax, Spa, Wax would count twice in Wax."""
    freeze_now(datetime(2026, 4, 10, 9, 0))
    await _regroup(seeded, (10, SPA))
    freeze_now(datetime(2026, 6, 10, 9, 0))
    await _regroup(seeded, (10, WAX))

    counts = {group['id']: group['service_count'] for group in await kpi_group_admin.list_groups(seeded, 1)}

    assert counts == {WAX: 1, SPA: 1, HAIR: 0}


@pytest.mark.asyncio
async def test_the_group_list_shows_the_flag_and_archive_state_now(seeded, freeze_now):
    freeze_now(datetime(2026, 6, 10, 9, 0))
    await _edit_group(seeded, WAX, counts_as_extra=False, is_active=False)

    groups = {group['id']: group for group in await kpi_group_admin.list_groups(seeded, 1)}

    assert (groups[WAX]['counts_as_extra'], groups[WAX]['is_active']) == (False, False)


# --- the pointer of a membership stretch at its group's period ---------------------------------------------------


@pytest.mark.asyncio
async def test_a_flag_edit_splits_the_open_memberships_of_the_group_and_repoints_one_begun_this_month(
    seeded, freeze_now
):
    """Catches a flag edit that leaves the memberships pointing at the closed period: the fact link joins the group's
    period through the pointer, so a stretch running past the period's end would keep counting by the old flag. The
    stretch that began this month (service 13) must follow the new period too, not only the older ones."""
    freeze_now(datetime(2026, 6, 10, 9, 0))
    await _regroup(seeded, (13, WAX))  # begins this month, in Wax's period from the beginning of history

    await _edit_group(seeded, WAX, counts_as_extra=False)

    assert await _carried(seeded, 10) == [
        (HISTORY_START, JUNE, WAX, HISTORY_START), (JUNE, OPEN_END, WAX, JUNE),
    ]
    assert await _carried(seeded, 13) == [(JUNE, OPEN_END, WAX, JUNE)]


@pytest.mark.asyncio
async def test_a_second_flag_edit_in_the_month_edits_the_period_in_place_and_leaves_the_memberships_pointing_at_it(
    seeded, freeze_now
):
    """Catches the carry splitting again on an in-place edit of the period: three edits in a month would leave a
    trail of one-day stretches for every service of the group."""
    freeze_now(datetime(2026, 6, 10, 9, 0))
    await _edit_group(seeded, WAX, counts_as_extra=False)
    freeze_now(datetime(2026, 6, 25, 9, 0))

    await _edit_group(seeded, WAX, counts_as_extra=True)

    assert await _carried(seeded, 10) == [
        (HISTORY_START, JUNE, WAX, HISTORY_START), (JUNE, OPEN_END, WAX, JUNE),
    ]
    assert await _periods(seeded, WAX) == [(HISTORY_START, JUNE, True, True), (JUNE, OPEN_END, True, True)]


@pytest.mark.asyncio
async def test_a_group_state_change_leaves_closed_stretches_and_the_memberships_of_other_groups_as_they_were(
    seeded, freeze_now
):
    """Catches the carry selecting memberships by service instead of by group and open stretch: a service that left
    the group in May would get its May months rewritten, and another tenant's group would be touched."""
    seeded.add_all([
        PortalAccount(id=2, label='Other', created_at=NOW),
        Company(id=2, title='Beta', group_id=1, portal_account_id=2),
    ])
    await seeded.flush()
    seeded.add(kpi_group(4, 'foreign', title='Foreign', tenant_id=2))
    await seeded.flush()
    seeded.add(group_member(2, 10, 4))
    await seeded.commit()
    freeze_now(datetime(2026, 5, 10, 9, 0))
    await _regroup(seeded, (10, SPA))  # service 10 leaves Wax: its Wax stretch is closed at May
    untouched = {
        'closed Wax stretch': (await _carried(seeded, 10))[0],
        'service 10 in Spa': (await _carried(seeded, 10))[1],
        'service 11 in Spa': (await _carried(seeded, 11))[0],
        'foreign group': (await _carried(seeded, 10, company_id=2))[0],
    }

    freeze_now(datetime(2026, 6, 10, 9, 0))
    await _edit_group(seeded, WAX, counts_as_extra=False, is_active=False)

    closed_wax = (HISTORY_START, MAY, WAX, HISTORY_START)
    assert (await _carried(seeded, 10))[0] == untouched['closed Wax stretch'] == closed_wax
    assert (await _carried(seeded, 10))[1] == untouched['service 10 in Spa']
    assert (await _carried(seeded, 11))[0] == untouched['service 11 in Spa']
    assert (await _carried(seeded, 10, company_id=2))[0] == untouched['foreign group']
    assert await _periods(seeded, WAX) == [(HISTORY_START, JUNE, True, True), (JUNE, OPEN_END, False, False)]


@pytest.mark.asyncio
async def test_a_group_state_change_reaches_the_memberships_in_every_branch_of_the_tenant(seeded, freeze_now):
    """Catches the carry stopping at one branch: Wax is the tenant's, and its other branches count by the old flag."""
    seeded.add(Company(id=2, title='Beta', group_id=1, portal_account_id=1))
    await seeded.flush()
    seeded.add(group_member(2, 10, WAX))
    await seeded.commit()
    freeze_now(datetime(2026, 6, 10, 9, 0))

    await _edit_group(seeded, WAX, counts_as_extra=False)

    assert await _carried(seeded, 10, company_id=2) == [
        (HISTORY_START, JUNE, WAX, HISTORY_START), (JUNE, OPEN_END, WAX, JUNE),
    ]


@pytest.mark.asyncio
async def test_a_title_or_order_edit_does_not_split_the_memberships(seeded, freeze_now):
    """Catches the carry running on any edit of a group: a rename would cut every membership of it for nothing."""
    freeze_now(datetime(2026, 6, 10, 9, 0))

    await _edit_group(seeded, WAX, title='Wax and sugar', sort_order=9)

    assert await _carried(seeded, 10) == [(HISTORY_START, OPEN_END, WAX, HISTORY_START)]


@pytest.mark.asyncio
async def test_archiving_then_restoring_in_two_months_leaves_the_months_between_without_the_group(seeded, freeze_now):
    """Catches a restore that leaves the memberships pointing at the archived period (the group stays absent after it
    returns) or an archive that leaves them pointing at the active one (the group keeps its numbers in the months it
    was archived)."""
    days = [APRIL, MAY, JUNE, JULY]
    await seed_service_lines(seeded, days, services=(10,))
    freeze_now(datetime(2026, 5, 10, 9, 0))
    await _edit_group(seeded, WAX, is_active=False)
    freeze_now(datetime(2026, 7, 3, 9, 0))
    await _edit_group(seeded, WAX, is_active=True)

    assert await _carried(seeded, 10) == [
        (HISTORY_START, MAY, WAX, HISTORY_START), (MAY, JULY, WAX, MAY), (JULY, OPEN_END, WAX, JULY),
    ]
    assert await classified_lines(seeded) == {
        (APRIL, 10): (WAX, True), (MAY, 10): None, (JUNE, 10): None, (JULY, 10): (WAX, True),
    }


@pytest.mark.asyncio
async def test_a_regroup_points_at_the_period_the_target_group_has_now_not_at_the_one_it_began_with(
    seeded, freeze_now
):
    """Catches a new stretch pointing at the target group's first period (or at none): the service would count as
    extra (or not) by the group's old flag from the month of the regroup."""
    freeze_now(datetime(2026, 5, 10, 9, 0))
    await _edit_group(seeded, HAIR, counts_as_extra=False)  # Hair's open period now begins in May
    freeze_now(datetime(2026, 6, 10, 9, 0))

    await _regroup(seeded, (10, HAIR), (13, HAIR), (11, None))

    assert await _carried(seeded, 10) == [(HISTORY_START, JUNE, WAX, HISTORY_START), (JUNE, OPEN_END, HAIR, MAY)]
    assert await _carried(seeded, 13) == [(JUNE, OPEN_END, HAIR, MAY)]
    # Without a group there is no period to point at.
    assert await _carried(seeded, 11) == [(HISTORY_START, JUNE, SPA, HISTORY_START), (JUNE, OPEN_END, None, None)]


@pytest.mark.asyncio
async def test_a_second_regroup_in_the_month_repoints_the_stretch_at_the_group_it_chose(seeded, freeze_now):
    """Catches the in-place edit changing `group_id` and leaving the pointer of the first choice."""
    freeze_now(datetime(2026, 5, 10, 9, 0))
    await _edit_group(seeded, WAX, counts_as_extra=False)  # Wax's open period now begins in May, Spa's in 1970
    freeze_now(datetime(2026, 6, 10, 9, 0))
    await _regroup(seeded, (10, SPA))
    assert (await _carried(seeded, 10))[-1] == (JUNE, OPEN_END, SPA, HISTORY_START)

    freeze_now(datetime(2026, 6, 20, 9, 0))
    await _regroup(seeded, (10, WAX))

    assert await _carried(seeded, 10) == [
        (HISTORY_START, MAY, WAX, HISTORY_START), (MAY, JUNE, WAX, MAY), (JUNE, OPEN_END, WAX, MAY),
    ]


@pytest.mark.asyncio
async def test_a_service_moved_out_of_a_group_is_not_split_by_the_groups_later_change(seeded, freeze_now):
    """Catches the carry reaching a service by its old group: the service now in Spa would be re-flagged with Wax's."""
    days = [MAY, JUNE]
    await seed_service_lines(seeded, days, services=(10,))
    freeze_now(datetime(2026, 5, 10, 9, 0))
    await _regroup(seeded, (10, SPA))
    freeze_now(datetime(2026, 6, 10, 9, 0))

    await _edit_group(seeded, WAX, counts_as_extra=False)

    assert await classified_lines(seeded) == {(MAY, 10): (SPA, False), (JUNE, 10): (SPA, False)}


# --- random edits: the invariant and the classification of every visit ---------------------------------------------

UNREVIEWED = object()
GROUPS = (WAX, SPA, HAIR)
SERVICES = (10, 11, 12, 13)
# March 2026 to October 2027.
PROBE_MONTHS = [date(2026 + (2 + number) // 12, (2 + number) % 12 + 1, 1) for number in range(20)]
# The first of every month and the middle of it, and a day long before any edit.
PROBE_DAYS = [date(2026, 1, 15)] + [day for month in PROBE_MONTHS for day in (month, month + timedelta(days=14))]


class _Timeline:
    """What a value was on each day, every edit starting on the first of a month: the last value set on or before it."""

    def __init__(self, first=UNREVIEWED):
        self.points = [] if first is UNREVIEWED else [(HISTORY_START, first)]

    def set(self, month, value):
        self.points = [(start, old) for start, old in self.points if start < month] + [(month, value)]

    def at(self, day):
        value = UNREVIEWED
        for start, old in self.points:
            if start <= day:
                value = old
        return value


def _oracle(day, service_id, services, groups):
    """What the owner's edits say a visit of the service on `day` belongs to, kept apart from how it is stored."""
    group_id = services[service_id].at(day)
    if group_id is UNREVIEWED or group_id is None:
        return None
    extra, active = groups[group_id].at(day)
    return (group_id, extra) if active else None


def _assert_invariant_i(stretches, life):
    """A grouped stretch points at a period of its group (pointer NULL exactly without a group) and lies inside it, so
    it straddles no boundary of the group's stretches; the stretches of a pair follow one another up to the open end."""
    for (start, end, group_id, period_from), following in zip(stretches, stretches[1:] + [None]):
        assert start < end
        assert end == OPEN_END if following is None else following[0] == end
        if group_id is None:
            assert period_from is None
            continue
        period = next((period for period in life[group_id] if period[0] == period_from), None)
        assert period is not None
        assert period[0] <= start and end <= period[1]


def _classified_by_periods(stretches, life, day):
    """Reading a line by dates alone, not by the pointer: the membership stretch of the day, then the group's period
    covering that day."""
    hits = [stretch for stretch in stretches if stretch[0] <= day < stretch[1]]
    if not hits or hits[0][2] is None:
        return None
    period = next((period for period in life[hits[0][2]] if period[0] <= day < period[1]), None)
    return (hits[0][2], period[2]) if period is not None and period[3] else None


@pytest.mark.asyncio
@pytest.mark.parametrize('seed', range(100))
async def test_random_group_and_service_edits_keep_invariant_i_and_classify_every_visit_as_the_owner_edited(
    seeded, freeze_now, seed
):
    """Random sequences of group flag / archive edits and service regroups across frozen months. After every step: no
    membership stretch straddles a boundary of its group's stretches and its pointer names the period it lies in (I);
    the production fact link classifies each probe visit as the reading by dates alone does; and both equal the
    owner's edits replayed independently. Catches any write path (a carry, an in-place edit, a regroup) that leaves a
    pointer stale."""
    rnd = random.Random(seed)
    await seed_service_lines(seeded, PROBE_DAYS)
    groups = {WAX: _Timeline((True, True)), SPA: _Timeline((False, True)), HAIR: _Timeline((True, True))}
    state_now = {WAX: (True, True), SPA: (False, True), HAIR: (True, True)}
    services = {10: _Timeline(WAX), 11: _Timeline(SPA), 12: _Timeline(None), 13: _Timeline()}
    moment = datetime(2026, 6, rnd.randint(1, 28), 9)

    for step in range(rnd.randint(6, 14)):
        if rnd.random() < 0.35:
            moment = (moment.replace(day=1) + timedelta(days=32)).replace(day=rnd.randint(1, 28))
        freeze_now(moment)
        month = moment.date().replace(day=1)
        if rnd.random() < 0.5:
            group_id = rnd.choice(GROUPS)
            edit = {
                field: rnd.random() < 0.5
                for field in ('counts_as_extra', 'is_active')
                if rnd.random() < 0.6
            }
            if not edit:
                continue
            await _edit_group(seeded, group_id, **edit)
            new_state = (
                edit.get('counts_as_extra', state_now[group_id][0]), edit.get('is_active', state_now[group_id][1])
            )
            if new_state != state_now[group_id]:
                groups[group_id].set(month, new_state)
                state_now[group_id] = new_state
        else:
            wanted = {service_id: rnd.choice((*GROUPS, None)) for service_id in rnd.sample(SERVICES, rnd.randint(1, 3))}
            try:
                await _regroup(seeded, *wanted.items())
            except ValueError:  # a group archived now: the whole batch is refused and nothing is written
                wanted = {}
            for service_id, group_id in wanted.items():
                now_in = services[service_id].at(date.max)
                if now_in is UNREVIEWED or now_in != group_id:
                    services[service_id].set(month, group_id)

        where = f'seed {seed} step {step}'
        life = {group_id: await _periods(seeded, group_id) for group_id in GROUPS}
        stretches = {service_id: await _carried(seeded, service_id) for service_id in SERVICES}
        for group_id in GROUPS:
            assert await _mirror(seeded, group_id) == life[group_id][-1][2:], where
        for service_id in SERVICES:
            if stretches[service_id]:
                _assert_invariant_i(stretches[service_id], life)
        classified = await classified_lines(seeded)
        for day in PROBE_DAYS:
            for service_id in SERVICES:
                expected = _oracle(day, service_id, services, groups)
                assert classified[(day, service_id)] == expected, (where, day, service_id)
                assert _classified_by_periods(stretches[service_id], life, day) == expected, (where, day, service_id)
