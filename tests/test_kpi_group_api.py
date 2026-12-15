"""KPI group management API: group CRUD, the service listing filters, assignments, permissions and audit."""

from datetime import date, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

import auth_deps
import kpi_group_admin
import kpi_groups
from auth_service import create_access_token, hash_password
from conftest import new_session_row
from kpi_helpers import group_member, kpi_group
from models import (
    Company,
    Group,
    KpiGroup,
    KpiGroupService,
    PortalAccount,
    PortalAuditEvent,
    PortalBranch,
    PortalUser,
    PortalUserBranch,
    ServiceCatalog,
)

USER_IDS = {
    'owner': 1, 'branch_admin': 2, 'manager': 3, 'barber': 4, 'admin': 5, 'demo': 6, 'platform_admin': 7,
    'other_owner': 8,
}
PASSWORD_HASH = hash_password('Passw0rd12345!')
GROUPS = '/dashboard/kpi-groups'
SERVICES = '/dashboard/services'
NOW = datetime(2026, 1, 1)

# Midday UTC, so the branch's business day is the same date in Moscow.
TODAY_MOMENT = datetime(2026, 6, 10, 12, 0)
TODAY = TODAY_MOMENT.date()
DAY = timedelta(days=1)
# 01:30 on the 11th in Moscow: the business day has already turned while UTC is still on the 10th.
PAST_MIDNIGHT_IN_MOSCOW = datetime(2026, 6, 10, 22, 30)


async def _set_window(session, company_id, start, end):
    branch = await session.get(Company, company_id)
    branch.reporting_start_date, branch.reporting_end_date = start, end
    await session.commit()
    session.info.clear()


@pytest.fixture(autouse=True)
def login_required(monkeypatch):
    monkeypatch.setattr(auth_deps, 'AUTH_REQUIRE_LOGIN', True)


def _user(user_id, role, **extra):
    account = None if role == 'platform_admin' else extra.pop('portal_account_id', 1)
    return PortalUser(
        id=user_id, portal_account_id=account, email=f'{role}{user_id}@example.com', password_hash=PASSWORD_HASH,
        full_name=f'{role} name', role=role, is_active=True, email_verified_at=NOW, created_at=NOW, **extra,
    )


def _service(company_id, service_id, title, category='Care'):
    return ServiceCatalog(
        company_id=company_id, service_id=service_id, title=title, category_title=category, is_active=True,
        updated_at=NOW,
    )


@pytest_asyncio.fixture
async def seeded(async_session):
    async_session.add_all([
        Group(id=1, title='G'),
        PortalAccount(id=1, label='Tenant', created_at=NOW),
        PortalAccount(id=2, label='Other', created_at=NOW),
        Company(id=1, title='Alpha', group_id=1, portal_account_id=1),
        Company(id=2, title='Bravo', group_id=1, portal_account_id=1),
        Company(id=3, title='Left', group_id=1, portal_account_id=1, reporting_end_date=date(2025, 8, 31)),
        Company(id=40, title='Foreign', group_id=1, portal_account_id=2),
    ])
    await async_session.flush()
    async_session.add_all([
        kpi_group(1, 'wax_qty', title='Wax'),
        kpi_group(2, 'spa', title='Spa', counts_as_extra=False),
        kpi_group(3, 'old', title='Old', is_active=False),
        kpi_group(4, 'foreign', title='Foreign group', tenant_id=2),
    ])
    await async_session.flush()
    async_session.add_all([
        _service(1, 10, 'Wax brows'), _service(1, 11, 'Spa beard'), _service(1, 12, 'Haircut', 'Hair'),
        _service(1, 13, 'New one'), _service(2, 10, 'Wax brows'), _service(2, 11, 'Fresh'),
        _service(3, 60, 'Left branch service'), _service(40, 50, 'Foreign service'),
        group_member(1, 10, 1), group_member(1, 11, 2), group_member(1, 12, None), group_member(2, 10, 3),
        group_member(3, 60, None),
        *[PortalBranch(portal_account_id=1, company_id=company) for company in (1, 2, 3)],
        PortalBranch(portal_account_id=2, company_id=40),
        _user(1, 'owner'), _user(2, 'branch_admin'), _user(3, 'manager'), _user(4, 'barber'), _user(5, 'admin'),
        _user(6, 'owner', is_demo=True), _user(7, 'platform_admin'), _user(8, 'owner', portal_account_id=2),
        *[PortalUserBranch(user_id=user, company_id=company) for user in (1, 2, 3, 4, 5, 6) for company in (1, 2, 3)],
        PortalUserBranch(user_id=8, company_id=40),
        *[new_session_row(user_id, session_id=user_id) for user_id in USER_IDS.values()],
    ])
    await async_session.commit()
    return async_session


@pytest_asyncio.fixture
async def client(seeded, client):
    """The shared client, with this module's data in place before the first request."""
    return client


def _auth(role, tenant=None):
    user_id = USER_IDS[role]
    token = create_access_token(user_id, 'owner' if role in ('demo', 'other_owner') else role, 0, user_id)
    headers = {'Authorization': f'Bearer {token}'}
    return {**headers, 'X-Portal-Account-Id': str(tenant)} if tenant else headers


async def _listed(client, role='owner', **params):
    response = await client.get(SERVICES, headers=_auth(role), params=params)
    assert response.status_code == 200, response.text
    return response.json()['data']


def _keys(data):
    return sorted((row['company_id'], row['service_id']) for row in data['rows'])


async def _audit(session, action):
    events = (await session.execute(select(PortalAuditEvent).where(PortalAuditEvent.action == action))).scalars()
    return list(events)


# --- the service listing -------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_listing_filters_by_every_kind_of_group(client):
    assert _keys(await _listed(client)) == [(1, 10), (1, 11), (1, 12), (1, 13), (2, 10), (2, 11)]
    assert _keys(await _listed(client, kpi_group='unreviewed')) == [(1, 13), (2, 11)]
    assert _keys(await _listed(client, kpi_group='none')) == [(1, 12)]
    # `extra` is an active group flagged as extra: not the archived group 3, not the unflagged group 2.
    assert _keys(await _listed(client, kpi_group='extra')) == [(1, 10)]
    assert _keys(await _listed(client, kpi_group='2')) == [(1, 11)]
    # An archived group keeps its members and can still be filtered by id.
    assert _keys(await _listed(client, kpi_group='3')) == [(2, 10)]
    assert _keys(await _listed(client, kpi_group='')) == _keys(await _listed(client))


@pytest.mark.asyncio
@pytest.mark.parametrize('value', ['abc', '-1', '1.5', '99999999999', 'Extra'])
async def test_an_unknown_group_filter_is_a_400(client, value):
    response = await client.get(SERVICES, headers=_auth('owner'), params={'kpi_group': value})

    assert response.status_code == 400


@pytest.mark.asyncio
async def test_a_category_is_shown_as_stored_and_a_missing_one_is_not_guessed_from_the_title(client, seeded):
    seeded.add_all([_service(1, 14, 'Волос и борода', ' Beard '), _service(1, 15, 'Лицо и голова', '')])
    await seeded.commit()

    data = await _listed(client, company_id=1, q='и')

    by_service = {row['service_id']: row['category_title'] for row in data['rows']}
    assert by_service[14] == 'Beard'
    assert by_service[15] == ''
    assert data['categories'] == sorted(set(data['categories'])) and '' not in data['categories']
    # The filter compares the stored value after trimming, as the row shows it.
    assert [row['service_id'] for row in (await _listed(client, company_id=1, q='и', category='Beard'))['rows']] == [14]


@pytest.mark.asyncio
async def test_the_listing_row_carries_group_review_state_and_the_total(client):
    data = await _listed(client, company_id=1, kpi_group='unreviewed')

    row = data['rows'][0]
    assert {key: row[key] for key in ('company_id', 'company_title', 'service_id', 'title', 'category_title')} == {
        'company_id': 1, 'company_title': 'Alpha', 'service_id': 13, 'title': 'New one', 'category_title': 'Care',
    }
    assert (row['kpi_group_id'], row['reviewed']) == (None, False)
    assert row['updated_at'] and 'is_extra' not in row and 'label_updated_at' not in row
    assert data['total'] == 1
    assert data['categories'] == ['Care']


@pytest.mark.asyncio
async def test_the_unreviewed_count_ignores_filters_and_branches_that_left(client):
    everything = await _listed(client)

    assert everything['unreviewed_count'] == 2
    assert (await _listed(client, company_id=2))['unreviewed_count'] == 2
    assert (await _listed(client, kpi_group='none', q='haircut'))['unreviewed_count'] == 2
    # The departed branch's reviewed service and the foreign tenant's one are not listed or counted.
    assert all(row['company_id'] not in (3, 40) for row in everything['rows'])


@pytest.mark.asyncio
@pytest.mark.parametrize('now, start, end, listed', [
    pytest.param(TODAY_MOMENT, TODAY, None, True, id='opening day'),
    pytest.param(TODAY_MOMENT, TODAY + DAY, None, False, id='not opened yet'),
    pytest.param(TODAY_MOMENT, None, TODAY, True, id='last day'),
    pytest.param(TODAY_MOMENT, None, TODAY - DAY, False, id='left yesterday'),
    pytest.param(PAST_MIDNIGHT_IN_MOSCOW, None, TODAY, False, id='last day, turned in Moscow'),
])
async def test_the_listing_shows_a_branch_on_every_day_of_its_window_and_only_then(
    client, seeded, freeze_now, now, start, end, listed
):
    """Both ends of the branch's window are inclusive days: an off-by-one hides a branch for its first or last day
    (or shows one that is not ours yet), and the catalogue is what the owner regroups services in."""
    freeze_now(now)
    await _set_window(seeded, 2, start, end)

    data = await _listed(client)

    assert ((2, 10) in _keys(data)) is listed
    # Branch 2's unreviewed service counts toward the backlog only while the branch is listed.
    assert data['unreviewed_count'] == (2 if listed else 1)
    # Picking the branch in the filter does not bring a branch outside its window back.
    assert ((2, 10) in _keys(await _listed(client, company_id=2))) is listed


@pytest.mark.asyncio
async def test_the_listing_offers_the_groups_of_the_listed_branches_tenants_archived_ones_included(client):
    data = await _listed(client)

    assert data['groups'] == [
        {'id': 1, 'portal_account_id': 1, 'title': 'Wax', 'counts_as_extra': True, 'is_active': True, 'sort_order': 1},
        {'id': 2, 'portal_account_id': 1, 'title': 'Spa', 'counts_as_extra': False, 'is_active': True, 'sort_order': 2},
        {'id': 3, 'portal_account_id': 1, 'title': 'Old', 'counts_as_extra': True, 'is_active': False, 'sort_order': 3},
    ]
    foreign = await _listed(client, 'other_owner')
    assert [group['id'] for group in foreign['groups']] == [4]


@pytest.mark.asyncio
async def test_a_multi_tenant_caller_can_tell_which_tenant_owns_each_row_and_group(client):
    response = await client.get(SERVICES, headers={**_auth('platform_admin'), 'X-Portal-Account-Id': '1'})
    assert response.status_code == 200, response.text
    data = response.json()['data']
    tenant_of_group = {group['id']: group['portal_account_id'] for group in data['groups']}

    assert {row['company_id']: row['portal_account_id'] for row in data['rows']} == {1: 1, 2: 1}
    assert all(row['portal_account_id'] == tenant_of_group[row['kpi_group_id']] for row in data['rows']
               if row['kpi_group_id'] is not None)


# --- assigning services --------------------------------------------------------------------------------------------


def _patch_services(client, changes, role='owner'):
    return client.patch(SERVICES, headers=_auth(role), json={'row_changes': changes})


@pytest.mark.asyncio
async def test_a_service_is_assigned_and_the_audit_records_the_move(client, seeded):
    response = await _patch_services(client, [{'company_id': 1, 'service_id': 13, 'kpi_group_id': 1}])

    assert response.status_code == 200
    row = response.json()['data']['rows'][0]
    assert (row['company_id'], row['service_id'], row['kpi_group_id'], row['reviewed']) == (1, 13, 1, True)
    assert (await _listed(client))['unreviewed_count'] == 1
    [event] = await _audit(seeded, 'kpi_group_services.updated')
    assert (event.actor_user_id, event.portal_account_id) == (1, 1)
    assert event.metadata_json['rows'] == [
        {'company_id': 1, 'service_id': 13, 'old_group_id': None, 'new_group_id': 1, 'old_reviewed': False}
    ]


@pytest.mark.asyncio
async def test_service_membership_stamp_uses_the_dashboard_clock(client, seeded, freeze_now):
    """A new and a moved membership are stamped with the dashboard's 'now'.

    Catches `kpi_group_admin` binding its own clock: its stamps would then follow the real date while every test
    that freezes the dashboard's 'now' (the month-to-date and midnight-boundary ones) depends on the calendar.
    """
    moment = datetime(2026, 3, 1, 9, 0)
    freeze_now(moment)

    response = await _patch_services(client, [
        {'company_id': 1, 'service_id': 13, 'kpi_group_id': 1},
        {'company_id': 1, 'service_id': 11, 'kpi_group_id': 1},
    ])

    assert response.status_code == 200, response.text
    assert [row['mutation_updated_at'] for row in response.json()['data']['rows']] == [moment.isoformat()] * 2
    stored = {
        row.service_id: row.updated_at
        for row in (await seeded.execute(select(KpiGroupService).where(KpiGroupService.company_id == 1))).scalars()
    }
    assert (stored[13], stored[11]) == (moment, moment)


@pytest.mark.asyncio
async def test_repeating_the_stored_assignment_writes_and_audits_nothing(client, seeded):
    before = (await seeded.execute(
        select(KpiGroupService.updated_at).where(KpiGroupService.company_id == 1, KpiGroupService.service_id == 10)
    )).scalar_one()

    response = await _patch_services(client, [
        {'company_id': 1, 'service_id': 10, 'kpi_group_id': 1},
        {'company_id': 1, 'service_id': 12, 'kpi_group_id': None},
    ])

    assert response.status_code == 200
    assert [row['kpi_group_id'] for row in response.json()['data']['rows']] == [1, None]
    seeded.expire_all()
    after = (await seeded.execute(
        select(KpiGroupService.updated_at).where(KpiGroupService.company_id == 1, KpiGroupService.service_id == 10)
    )).scalar_one()
    assert after == before
    assert await _audit(seeded, 'kpi_group_services.updated') == []


@pytest.mark.asyncio
async def test_only_the_really_changed_rows_of_a_batch_are_audited(client, seeded):
    response = await _patch_services(client, [
        {'company_id': 1, 'service_id': 10, 'kpi_group_id': 1},
        {'company_id': 1, 'service_id': 13, 'kpi_group_id': 2},
    ])

    assert response.status_code == 200
    [event] = await _audit(seeded, 'kpi_group_services.updated')
    assert [(row['service_id'], row['new_group_id']) for row in event.metadata_json['rows']] == [(13, 2)]


@pytest.mark.asyncio
async def test_null_marks_a_service_reviewed_without_a_group(client, seeded):
    response = await _patch_services(client, [{'company_id': 2, 'service_id': 11, 'kpi_group_id': None}])

    assert response.status_code == 200
    row = (await seeded.execute(
        select(KpiGroupService).where(KpiGroupService.company_id == 2, KpiGroupService.service_id == 11)
    )).scalar_one()
    assert row.group_id is None
    assert (await _listed(client, kpi_group='none'))['total'] == 2
    assert (await _listed(client))['unreviewed_count'] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('group_id', [4, 3, 999])
async def test_a_foreign_archived_or_unknown_group_is_refused_and_nothing_is_written(client, seeded, group_id):
    response = await _patch_services(client, [
        {'company_id': 1, 'service_id': 13, 'kpi_group_id': 1},
        {'company_id': 1, 'service_id': 12, 'kpi_group_id': group_id},
    ])

    assert response.status_code == 400
    assert response.json()['detail'] == kpi_groups.KPI_GROUP_UNAVAILABLE_DETAIL
    members = {(row.company_id, row.service_id) for row in (await seeded.execute(select(KpiGroupService))).scalars()}
    assert (1, 13) not in members
    assert await _audit(seeded, 'kpi_group_services.updated') == []


@pytest.mark.asyncio
async def test_a_group_of_the_same_tenant_is_refused_for_a_branch_of_another(client, seeded):
    # An API key may reach both tenants' branches; the group must still be the branch's own tenant's.
    seeded_company = await seeded.get(Company, 2)
    seeded_company.portal_account_id = 2
    await seeded.commit()

    response = await _patch_services(client, [{'company_id': 2, 'service_id': 11, 'kpi_group_id': 1}])

    assert response.status_code == 400


@pytest.mark.asyncio
async def test_a_branch_that_left_or_is_not_the_callers_is_refused(client):
    departed = await _patch_services(client, [{'company_id': 3, 'service_id': 60, 'kpi_group_id': None}])
    foreign = await _patch_services(client, [{'company_id': 40, 'service_id': 50, 'kpi_group_id': None}])

    assert departed.status_code == 400 and departed.json()['detail'] == 'company is not allowed'
    assert foreign.status_code == 400 and foreign.json()['detail'] == 'company is not allowed'


@pytest.mark.asyncio
@pytest.mark.parametrize('now, end, allowed', [
    pytest.param(TODAY_MOMENT, TODAY, True, id='last day'),
    pytest.param(TODAY_MOMENT, TODAY - DAY, False, id='left yesterday'),
    pytest.param(PAST_MIDNIGHT_IN_MOSCOW, TODAY, False, id='last day, turned in Moscow'),
])
async def test_a_branch_can_still_be_regrouped_on_the_last_day_of_its_window(
    client, seeded, freeze_now, now, end, allowed
):
    """A stale tab must not regroup a branch that left yesterday, but the last day itself is still the tenant's."""
    freeze_now(now)
    await _set_window(seeded, 2, None, end)

    response = await _patch_services(client, [{'company_id': 2, 'service_id': 11, 'kpi_group_id': 1}])

    assert (response.status_code == 200) is allowed, response.text
    if not allowed:
        assert response.json()['detail'] == 'company is not allowed'


@pytest.mark.asyncio
@pytest.mark.parametrize('start, allowed', [
    pytest.param(TODAY, True, id='opening day'),
    pytest.param(TODAY + DAY, False, id='not opened yet'),
])
async def test_a_branch_cannot_be_regrouped_before_its_window_opens(client, seeded, freeze_now, start, allowed):
    """The listing does not offer a branch that is not the tenant's yet, so a request for it can only be hand-made;
    it is refused the way a branch that left is, and the opening day itself is already the tenant's."""
    freeze_now(TODAY_MOMENT)
    await _set_window(seeded, 2, start, None)

    response = await _patch_services(client, [{'company_id': 2, 'service_id': 11, 'kpi_group_id': 1}])

    assert (response.status_code == 200) is allowed, response.text
    if not allowed:
        assert response.json()['detail'] == 'company is not allowed'


# --- group CRUD ----------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_group_list_has_counts_archived_groups_and_only_the_tenants_own(client):
    response = await client.get(GROUPS, headers=_auth('owner'))

    assert response.status_code == 200
    assert response.json()['data']['groups'] == [
        {'id': 1, 'code': 'wax_qty', 'title': 'Wax', 'counts_as_extra': True, 'is_active': True, 'sort_order': 1,
         'service_count': 1},
        {'id': 2, 'code': 'spa', 'title': 'Spa', 'counts_as_extra': False, 'is_active': True, 'sort_order': 2,
         'service_count': 1},
        {'id': 3, 'code': 'old', 'title': 'Old', 'counts_as_extra': True, 'is_active': False, 'sort_order': 3,
         'service_count': 1},
    ]


@pytest.mark.asyncio
async def test_a_created_group_gets_its_code_from_its_id_the_next_sort_order_and_an_audit_row(
    client, seeded, freeze_now
):
    freeze_now(datetime(2026, 3, 14, 9, 0))
    response = await client.post(GROUPS, headers=_auth('owner'), json={'title': '  Шампуни  '})

    assert response.status_code == 200, response.text
    group = response.json()['data']['group']
    assert group == {
        'id': group['id'], 'code': f"kpi_{group['id']}", 'title': 'Шампуни', 'counts_as_extra': True,
        'is_active': True, 'sort_order': 4, 'service_count': 0,
    }
    stored = await seeded.get(KpiGroup, group['id'])
    assert (stored.portal_account_id, stored.code) == (1, f"kpi_{group['id']}")
    [event] = await _audit(seeded, 'kpi_group.created')
    assert (event.actor_user_id, event.portal_account_id, event.target_id) == (1, 1, str(group['id']))
    assert event.metadata_json == {
        'code': f"kpi_{group['id']}", 'title': 'Шампуни', 'counts_as_extra': True, 'sort_order': 4,
        'effective_from': '2026-03-01',
    }
    flagged = await client.post(GROUPS, headers=_auth('owner'), json={'title': 'Other', 'counts_as_extra': False})
    assert flagged.json()['data']['group']['counts_as_extra'] is False
    assert flagged.json()['data']['group']['sort_order'] == 5


@pytest.mark.asyncio
@pytest.mark.parametrize('title', ['', '   ', 'x' * 61, 'wax', ' WAX ', 'Wax\u00a0', 'a\x00b', 'a\u200bb', '\u200b'])
async def test_an_empty_too_long_or_duplicate_title_is_a_400(client, seeded, title):
    response = await client.post(GROUPS, headers=_auth('owner'), json={'title': title})

    assert response.status_code == 400
    assert len((await seeded.execute(select(KpiGroup))).scalars().all()) == 4


@pytest.mark.asyncio
async def test_a_title_held_by_an_active_group_is_refused_with_the_text_the_page_recognises(client):
    created = await client.post(GROUPS, headers=_auth('owner'), json={'title': 'wax'})
    reactivated = await client.patch(GROUPS, headers=_auth('owner'), json={'changes': [
        {'id': 3, 'title': 'Spa', 'is_active': True},
    ]})

    assert created.status_code == reactivated.status_code == 400
    assert created.json()['detail'] == kpi_groups.KPI_GROUP_TITLE_TAKEN_DETAIL
    assert reactivated.json()['detail'] == kpi_groups.KPI_GROUP_TITLE_TAKEN_DETAIL


@pytest.mark.asyncio
async def test_a_title_is_stored_with_its_whitespace_collapsed(client):
    response = await client.post(GROUPS, headers=_auth('owner'), json={'title': '  Уход\u00a0 за\nбородой '})

    assert response.json()['data']['group']['title'] == 'Уход за бородой'


@pytest.mark.asyncio
async def test_a_search_treats_percent_and_underscore_as_plain_text(client):
    assert _keys(await _listed(client, q='%')) == []
    assert _keys(await _listed(client, q='_')) == []
    assert _keys(await _listed(client, q='wax b')) == [(1, 10), (2, 10)]


@pytest.mark.asyncio
async def test_a_title_matching_an_archived_group_is_free_and_a_sixty_character_title_fits(client):
    assert (await client.post(GROUPS, headers=_auth('owner'), json={'title': 'old'})).status_code == 200
    assert (await client.post(GROUPS, headers=_auth('owner'), json={'title': 'y' * 60})).status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize('body', [{}, {'title': None}, {'title': 5}, {'title': 'a', 'counts_as_extra': 'yes'}])
async def test_a_malformed_group_body_is_a_422(client, body):
    assert (await client.post(GROUPS, headers=_auth('owner'), json=body)).status_code == 422


@pytest.mark.asyncio
async def test_a_group_create_that_collides_on_the_code_is_a_conflict(client, seeded):
    # The next id is 8; a group already owning `kpi_8` makes the second insert collide at commit.
    seeded.add(kpi_group(7, 'kpi_8', title='Legacy'))
    await seeded.commit()

    response = await client.post(GROUPS, headers=_auth('owner'), json={'title': 'Brand new'})

    assert response.status_code == 409
    assert {row.title for row in (await seeded.execute(select(KpiGroup))).scalars()} == {
        'Wax', 'Spa', 'Old', 'Foreign group', 'Legacy',
    }
    assert await _audit(seeded, 'kpi_group.created') == []


@pytest.mark.asyncio
async def test_a_batch_update_changes_only_what_was_sent_and_audits_old_and_new(client, seeded, freeze_now):
    freeze_now(datetime(2026, 3, 14, 9, 0))
    response = await client.patch(GROUPS, headers=_auth('owner'), json={'changes': [
        {'id': 1, 'title': 'Wax and sugar', 'sort_order': 9},
        {'id': 2, 'counts_as_extra': True},
        {'id': 3, 'is_active': False},  # already archived: nothing changes
    ]})

    assert response.status_code == 200, response.text
    groups = {group['id']: group for group in response.json()['data']['groups']}
    assert (groups[1]['title'], groups[1]['sort_order'], groups[1]['counts_as_extra']) == ('Wax and sugar', 9, True)
    assert groups[2]['counts_as_extra'] is True and groups[3]['is_active'] is False
    assert [group['id'] for group in response.json()['data']['groups']] == [2, 3, 1]
    events = {event.target_id: event for event in await _audit(seeded, 'kpi_group.updated')}
    assert set(events) == {'1', '2'}
    # A title or an order applies to every month, so only the flag edit names the month it starts in.
    assert events['1'].metadata_json == {'changes': {
        'title': {'old': 'Wax', 'new': 'Wax and sugar'}, 'sort_order': {'old': 1, 'new': 9},
    }}
    assert events['2'].metadata_json == {
        'changes': {'counts_as_extra': {'old': False, 'new': True}}, 'effective_from': '2026-03-01',
    }
    assert (events['1'].actor_user_id, events['1'].portal_account_id) == (1, 1)


@pytest.mark.asyncio
async def test_an_archived_group_cannot_come_back_under_a_title_an_active_one_holds(client):
    renamed = await client.patch(GROUPS, headers=_auth('owner'), json={'changes': [{'id': 3, 'title': 'wax'}]})
    reactivated = await client.patch(GROUPS, headers=_auth('owner'), json={'changes': [{'id': 3, 'is_active': True}]})
    swapped = await client.patch(GROUPS, headers=_auth('owner'), json={'changes': [
        {'id': 1, 'title': 'Spa'}, {'id': 2, 'title': 'Wax'},
    ]})

    # Archived groups hold no title, so renaming one is free; coming back is what collides.
    assert renamed.status_code == 200
    assert reactivated.status_code == 400
    assert swapped.status_code == 200


@pytest.mark.asyncio
async def test_a_group_of_another_tenant_is_a_404_and_nothing_else_in_the_batch_applies(client, seeded):
    response = await client.patch(GROUPS, headers=_auth('owner'), json={'changes': [
        {'id': 1, 'title': 'Renamed'}, {'id': 4, 'title': 'Hijacked'},
    ]})

    assert response.status_code == 404
    assert response.json()['detail'] == kpi_groups.KPI_GROUP_NOT_FOUND_DETAIL
    assert {group.id: group.title for group in (await seeded.execute(select(KpiGroup))).scalars()}[4] == 'Foreign group'
    assert await _audit(seeded, 'kpi_group.updated') == []


@pytest.mark.asyncio
@pytest.mark.parametrize('changes', [
    [{'id': 1, 'title': 'a'}, {'id': 1, 'sort_order': 2}],
    [{'id': 1, 'title': None}],
    [{'id': 1, 'is_active': None}],
    [{'id': 1, 'sort_order': 2 ** 31}],
    [{'id': 1, 'sort_order': True}],
    [{'id': 1, 'counts_as_extra': 'no'}],
    [{'title': 'no id'}],
])
async def test_a_malformed_group_batch_is_a_422(client, changes):
    assert (await client.patch(GROUPS, headers=_auth('owner'), json={'changes': changes})).status_code == 422


@pytest.mark.asyncio
async def test_an_oversized_group_batch_is_a_422(client):
    changes = [{'id': index + 1} for index in range(5001)]

    assert (await client.patch(GROUPS, headers=_auth('owner'), json={'changes': changes})).status_code == 422


@pytest.mark.asyncio
async def test_a_group_write_in_a_session_is_seen_by_the_next_read_of_that_session(client, seeded, freeze_now):
    freeze_now(datetime(2026, 5, 15, 9, 0))
    month = (date(2026, 5, 1), date(2026, 5, 31))
    before = await kpi_groups.active_groups(seeded, [1], *month)
    assert [group.code for group in before] == ['wax_qty', 'spa']

    await client.patch(GROUPS, headers=_auth('owner'), json={'changes': [{'id': 1, 'is_active': False}]})
    created = await client.post(GROUPS, headers=_auth('owner'), json={'title': 'Fresh'})

    after = await kpi_groups.active_groups(seeded, [1], *month)
    assert [group.code for group in after] == ['spa', f"kpi_{created.json()['data']['group']['id']}"]


# --- the write frame of groups and membership --------------------------------------------------------------------


def _write_a_group(db):
    return kpi_group_admin.create_group(db, portal_account_id=1, actor_user_id=1, title='Brand new')


def _edit_a_group(db):
    return kpi_group_admin.update_groups(
        db, portal_account_id=1, actor_user_id=1, changes=[{'id': 1, 'title': 'Renamed'}]
    )


def _assign_a_service(db):
    return kpi_group_admin.save_service_management(
        db,
        row_changes=[{'company_id': 1, 'service_id': 13, 'kpi_group_id': 1}],
        allowed_company_ids=None,
        actor_user_id=1,
        portal_account_id=1,
    )


WRITES = {'create_group': _write_a_group, 'update_groups': _edit_a_group, 'save_service_management': _assign_a_service}


async def _stored(session):
    """Groups and memberships as the session sees them, staged and flushed work included."""
    groups = (await session.execute(select(KpiGroup))).scalars().all()
    members = (await session.execute(select(KpiGroupService))).scalars().all()
    return (
        sorted((g.id, g.title, g.counts_as_extra, g.is_active, g.sort_order) for g in groups),
        sorted((m.company_id, m.service_id, m.group_id) for m in members),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize('write', WRITES.values(), ids=WRITES.keys())
@pytest.mark.parametrize('failure, raised', [
    (IntegrityError('INSERT', {}, Exception('a rival took the key')), kpi_group_admin.KpiGroupsConflict),
    (RuntimeError('boom'), RuntimeError),
])
async def test_a_failed_group_write_is_rolled_back_drops_the_cached_catalog_and_conflicts_only_on_a_rival_insert(
    seeded, monkeypatch, write, failure, raised
):
    """The three writers share one frame: a failure after staging must leave nothing in the session, and a catalog
    cached before the write must not outlive it. Only a rival's unique-key insert is a conflict (a 409); anything
    else is the caller's error and passes through unchanged."""

    async def failing_audit(*args, **kwargs):
        raise failure

    monkeypatch.setattr(kpi_group_admin, 'log_portal_audit', failing_audit)
    before = await _stored(seeded)
    seeded.info[kpi_groups.CATALOG_CACHE_KEY] = {'cached before the write': ()}

    with pytest.raises(raised):
        await write(seeded)

    assert kpi_groups.CATALOG_CACHE_KEY not in seeded.info
    assert await _stored(seeded) == before


@pytest.mark.asyncio
@pytest.mark.parametrize('write', WRITES.values(), ids=WRITES.keys())
async def test_a_group_write_that_succeeds_drops_the_cached_catalog_too(seeded, write):
    seeded.info[kpi_groups.CATALOG_CACHE_KEY] = {'cached before the write': ()}

    await write(seeded)

    assert kpi_groups.CATALOG_CACHE_KEY not in seeded.info


@pytest.mark.asyncio
async def test_losing_the_race_for_a_first_membership_row_is_a_conflict_and_assigns_nothing(
    client, seeded, monkeypatch
):
    """A rival's first membership row for the same service surfaces as an integrity error mid-batch; the page
    answers a 409 by reloading, and without the rollback the half-staged batch would stay in the session."""

    async def rival_won(*args, **kwargs):
        raise IntegrityError('INSERT kpi_group_services', {}, Exception('a rival took the key'))

    monkeypatch.setattr(kpi_group_admin, 'log_portal_audit', rival_won)

    response = await _patch_services(client, [{'company_id': 1, 'service_id': 13, 'kpi_group_id': 1}])

    assert response.status_code == 409
    assert response.json()['detail'] == kpi_groups.KPI_GROUPS_CONFLICT_DETAIL
    assert (1, 13) not in {(m[0], m[1]) for m in (await _stored(seeded))[1]}
    assert await _audit(seeded, 'kpi_group_services.updated') == []


# --- permissions ---------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_only_owner_and_platform_admin_write_groups_and_branch_admin_may_read(client, seeded):
    for role in ('branch_admin', 'manager', 'admin', 'barber'):
        post = await client.post(GROUPS, headers=_auth(role), json={'title': 'Nope'})
        patch = await client.patch(GROUPS, headers=_auth(role), json={'changes': [{'id': 1, 'title': 'Nope'}]})
        assert (post.status_code, patch.status_code) == (403, 403), role
    assert (await client.get(GROUPS, headers=_auth('branch_admin'))).status_code == 200
    for role in ('manager', 'admin', 'barber'):
        assert (await client.get(GROUPS, headers=_auth(role))).status_code == 403, role
        assert (await client.get(SERVICES, headers=_auth(role))).status_code == 403, role
    assert [group.title for group in (await seeded.execute(select(KpiGroup))).scalars()][:3] == ['Wax', 'Spa', 'Old']


@pytest.mark.asyncio
async def test_branch_admin_assigns_services_in_their_branches_but_not_groups(client):
    response = await _patch_services(
        client, [{'company_id': 1, 'service_id': 13, 'kpi_group_id': 1}], role='branch_admin'
    )

    assert response.status_code == 200


@pytest.mark.asyncio
async def test_the_demo_account_cannot_write_groups_or_assignments(client):
    for call in (
        client.post(GROUPS, headers=_auth('demo'), json={'title': 'x'}),
        client.patch(GROUPS, headers=_auth('demo'), json={'changes': []}),
        client.patch(SERVICES, headers=_auth('demo'), json={'row_changes': []}),
    ):
        response = await call
        assert response.status_code == 403
        assert response.json()['detail'] == 'Demo account is read-only'


@pytest.mark.asyncio
async def test_a_platform_admin_must_name_the_tenant_and_then_works_in_it(client, seeded):
    unnamed = await client.get(GROUPS, headers=_auth('platform_admin'))
    unknown = await client.get(GROUPS, headers=_auth('platform_admin', tenant=999))
    named = await client.get(GROUPS, headers=_auth('platform_admin', tenant=1))
    created = await client.post(GROUPS, headers=_auth('platform_admin', tenant=2), json={'title': 'Second tenant'})
    unnamed_write = await client.post(GROUPS, headers=_auth('platform_admin'), json={'title': 'x'})

    assert (unnamed.status_code, unnamed.json()['detail']) == (400, 'X-Portal-Account-Id is required')
    assert (unknown.status_code, unknown.json()['detail']) == (400, 'unknown X-Portal-Account-Id')
    assert [group['id'] for group in named.json()['data']['groups']] == [1, 2, 3]
    assert created.status_code == 200
    assert (await seeded.get(KpiGroup, created.json()['data']['group']['id'])).portal_account_id == 2
    assert unnamed_write.status_code == 400


@pytest.mark.asyncio
async def test_tenants_do_not_see_or_touch_each_others_groups(client):
    own = await client.get(GROUPS, headers=_auth('other_owner'))
    stolen = await client.patch(GROUPS, headers=_auth('other_owner'), json={'changes': [{'id': 1, 'title': 'x'}]})
    # A header naming another tenant is ignored for a tenant user.
    spoofed = await client.get(GROUPS, headers=_auth('other_owner', tenant=1))

    assert [group['id'] for group in own.json()['data']['groups']] == [4]
    assert stolen.status_code == 404
    assert [group['id'] for group in spoofed.json()['data']['groups']] == [4]


@pytest.mark.asyncio
async def test_group_stamps_use_the_dashboard_clock(client, seeded, freeze_now):
    """A created and an edited group carry the dashboard's 'now' in `created_at` / `updated_at`.

    Catches `create_group` / `update_groups` reading their own clock, the same break as for membership stamps.
    """
    moment = datetime(2026, 3, 1, 9, 0)
    freeze_now(moment)

    created = await client.post(GROUPS, headers=_auth('owner'), json={'title': 'Frozen'})
    assert created.status_code == 200, created.text
    new_id = created.json()['data']['group']['id']
    later = datetime(2026, 3, 2, 10, 30)
    freeze_now(later)
    edited = await client.patch(GROUPS, headers=_auth('owner'), json={'changes': [{'id': new_id, 'title': 'Edited'}]})
    assert edited.status_code == 200, edited.text

    seeded.expire_all()
    group = (await seeded.execute(select(KpiGroup).where(KpiGroup.id == new_id))).scalar_one()
    assert (group.created_at, group.updated_at) == (moment, later)


@pytest.mark.asyncio
async def test_a_new_group_takes_the_next_sort_order_even_next_to_the_ceiling(client, seeded):
    top = await client.patch(GROUPS, headers=_auth('owner'), json={'changes': [{'id': 1, 'sort_order': 2 ** 31 - 1}]})
    assert top.status_code == 200, top.text

    response = await client.post(GROUPS, headers=_auth('owner'), json={'title': 'After the ceiling'})

    assert response.status_code == 200, response.text
    assert response.json()['data']['group']['sort_order'] == 2 ** 31 - 1


@pytest.mark.asyncio
async def test_a_group_batch_that_loses_a_concurrent_write_is_a_conflict_and_changes_nothing(
    client, seeded, monkeypatch
):
    """Only a race can reach this: an integrity error raised after the edits are staged (here from the audit
    write, which runs just before the commit). The page answers a 409 by reloading; a 500 would leave it stuck,
    and without the rollback the batch's edits would stay in the session."""

    async def concurrent_write(*args, **kwargs):
        raise IntegrityError('UPDATE kpi_groups', {}, Exception('a concurrent write'))

    monkeypatch.setattr(kpi_group_admin, 'log_portal_audit', concurrent_write)

    response = await client.patch(GROUPS, headers=_auth('owner'), json={'changes': [
        {'id': 1, 'title': 'Renamed'}, {'id': 2, 'counts_as_extra': True},
    ]})

    assert response.status_code == 409
    assert response.json()['detail'] == kpi_groups.KPI_GROUPS_CONFLICT_DETAIL
    groups = {group.id: group for group in (await seeded.execute(select(KpiGroup))).scalars()}
    assert (groups[1].title, groups[2].counts_as_extra) == ('Wax', False)
    assert await _audit(seeded, 'kpi_group.updated') == []
