"""Role x capability matrix: the pure resolver, the gates it opens on the real routes and the owner's editor."""

from datetime import datetime

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from starlette.requests import Request

import auth_deps
from api_types import MAX_BODY_ITEMS
from auth_service import create_access_token, hash_password
from conftest import new_session_row
from dashboard_reports import REPORT_GROUP_DENIED_DETAIL, REPORT_REGISTRY
from models import (
    Company,
    Group,
    PortalAccount,
    PortalAuditEvent,
    PortalBranch,
    PortalMetricVisibility,
    PortalUser,
    PortalUserBranch,
    Staff,
)
from role_capabilities import (
    ALL_CAPABILITY_CODES,
    CAPABILITIES,
    Capability,
    effective_capabilities,
    report_capability,
    validate_catalog,
)

REPORT_GROUPS = ('finance', 'services', 'team', 'operations', 'clients', 'goods')
REPORT_CODES = frozenset(f'reports.{group}' for group in REPORT_GROUPS)
ALL_ROLES_DEFAULT = REPORT_CODES | {'manual_facts.edit'}
# Today's behaviour, written out: the defaults must keep reproducing it.
DEFAULTS = {
    'branch_admin': ALL_ROLES_DEFAULT | {
        'plan.settings', 'services.manage', 'payments.branch_totals', 'clients.lists',
    },
    'manager': ALL_ROLES_DEFAULT | {'payments.branch_totals', 'clients.lists'},
    'admin': ALL_ROLES_DEFAULT,
    'barber': ALL_ROLES_DEFAULT,
}
# A manager's own money default is `avg_check` only, so the revenue-bound capability is absent from a stock manager.
MANAGER_AS_SHIPPED = DEFAULTS['manager'] - {'payments.branch_totals'}
ALL_MONEY = frozenset({'revenue', 'avg_check', 'cosmo_sum', 'yandex_pay'})


# --- the pure resolver -------------------------------------------------------------------------------------------


@pytest.mark.parametrize('role', sorted(DEFAULTS))
def test_the_defaults_reproduce_the_hard_coded_roles(role):
    assert effective_capabilities(role, None, ALL_MONEY) == DEFAULTS[role]


def test_the_defaults_that_need_revenue_vanish_without_it():
    assert effective_capabilities('branch_admin', None, frozenset()) == DEFAULTS['branch_admin'] - {
        'plan.settings', 'payments.branch_totals'
    }


@pytest.mark.parametrize('role', ['platform_admin', 'owner'])
def test_nothing_stored_narrows_the_owner_or_the_platform_admin(role):
    everything_off = {capability.code: False for capability in CAPABILITIES}

    assert effective_capabilities(role, everything_off, frozenset()) == ALL_CAPABILITY_CODES


def test_a_switch_outside_the_ceiling_is_ignored_on_read():
    stored = {'kpi_groups.manage': True, 'plan.settings': True, 'payments.branch_totals': True, 'services.manage': True}

    assert effective_capabilities('manager', stored, ALL_MONEY) == DEFAULTS['manager'] | {
        'plan.settings', 'services.manage'
    }
    assert 'kpi_groups.manage' not in effective_capabilities('manager', stored, ALL_MONEY)
    assert effective_capabilities('barber', stored, ALL_MONEY) == DEFAULTS['barber']
    assert effective_capabilities('admin', stored, ALL_MONEY) == DEFAULTS['admin']


def test_the_client_lists_are_off_for_an_administrator_until_switched_on_and_never_reach_a_barber():
    stored = {'clients.lists': True}

    assert 'clients.lists' not in effective_capabilities('admin', None, ALL_MONEY)
    assert effective_capabilities('admin', stored, ALL_MONEY) == DEFAULTS['admin'] | {'clients.lists'}
    assert effective_capabilities('barber', stored, ALL_MONEY) == DEFAULTS['barber']


def test_a_switch_inside_the_ceiling_can_close_a_default():
    stored = {'reports.finance': False, 'manual_facts.edit': False}

    got = effective_capabilities('barber', stored, ALL_MONEY)

    assert got == DEFAULTS['barber'] - {'reports.finance', 'manual_facts.edit'}


@pytest.mark.parametrize('junk', ['yes', 1, 0, None, [], {}])
def test_a_stored_value_that_is_not_a_bool_means_the_default(junk):
    assert effective_capabilities('manager', {'reports.team': junk, 'plan.settings': junk}, ALL_MONEY) == (
        DEFAULTS['manager']
    )


@pytest.mark.parametrize('overrides', [None, [], 'x', 7, ['reports.team']])
def test_overrides_that_are_not_an_object_mean_no_overrides(overrides):
    assert effective_capabilities('manager', overrides, ALL_MONEY) == DEFAULTS['manager']


def test_an_unknown_stored_code_is_ignored():
    assert effective_capabilities('manager', {'nonsense': True}, ALL_MONEY) == DEFAULTS['manager']


def test_a_capability_that_needs_a_money_code_is_dropped_without_it():
    stored = {'plan.settings': True}

    assert 'plan.settings' in effective_capabilities('manager', stored, frozenset({'revenue'}))
    assert 'plan.settings' not in effective_capabilities('manager', stored, frozenset({'avg_check'}))


def test_a_capability_whose_requirement_is_missing_is_dropped_and_the_chain_follows():
    both = effective_capabilities('branch_admin', {'kpi_groups.manage': True}, ALL_MONEY)
    stored = {'kpi_groups.manage': True, 'services.manage': False}
    without_base = effective_capabilities('branch_admin', stored, ALL_MONEY)

    assert {'services.manage', 'kpi_groups.manage'} <= both
    assert not {'services.manage', 'kpi_groups.manage'} & without_base


@pytest.mark.parametrize('role', [None, '', 'viewer', 'nonsense'])
def test_an_unknown_role_holds_nothing(role):
    assert effective_capabilities(role, {'reports.team': True}, ALL_MONEY) == frozenset()


def test_every_report_group_but_diagnostics_has_a_capability():
    groups = {definition.group for definition in REPORT_REGISTRY.values()}

    assert report_capability('diagnostics') is None
    assert {report_capability(group) for group in groups - {'diagnostics'}} <= ALL_CAPABILITY_CODES
    assert None not in {report_capability(group) for group in groups - {'diagnostics'}}


def _capability(code, requires=(), requires_money=(), roles=('branch_admin',)):
    return Capability(code, code, 'reports', roles, roles, requires=requires, requires_money=requires_money)


@pytest.mark.parametrize(
    'catalog',
    [
        [_capability('a', requires=('b',)), _capability('b', requires=('a',))],
        [_capability('a', requires=('a',))],
        [_capability('a', requires=('missing',))],
        [_capability('a', requires_money=('no_such_money',))],
        [_capability('a', roles=('branch_admin', 'manager'), requires=('b',)), _capability('b')],
        [_capability('a'), _capability('a')],
    ],
)
def test_a_catalog_the_resolver_and_the_editor_would_read_differently_is_refused(catalog):
    with pytest.raises(RuntimeError):
        validate_catalog(catalog)


def test_a_directly_built_context_holds_no_capability_until_told_to():
    from auth_scope import AccessContext, has_capability

    bare = AccessContext(
        user_id=1, role='owner', portal_account_id=1, staff_id=None, is_platform_admin=False,
        full_access=False, company_ids=None,
    )

    assert bare.capabilities == frozenset()
    assert not any(has_capability(bare, code) for code in ALL_CAPABILITY_CODES)
    assert AccessContext.api_key().capabilities == ALL_CAPABILITY_CODES
    assert AccessContext.from_user(1, 'owner', 1, None).capabilities == ALL_CAPABILITY_CODES


# --- routes ------------------------------------------------------------------------------------------------------

USER_IDS = {
    'owner': 1, 'branch_admin': 2, 'manager': 3, 'admin': 4, 'barber': 5, 'platform_admin': 6, 'demo': 7,
    'other_owner': 8, 'other_manager': 9,
}
PASSWORD_HASH = hash_password('Passw0rd12345!')
VISIBILITY = '/dashboard/metric-visibility'
PERIOD = {'start_date': '2026-06-01', 'end_date': '2026-06-30'}
BOOKINGS_REPORT = 'bookings_dynamics'  # group `operations`, no money gate


@pytest.fixture(autouse=True)
def login_required(monkeypatch):
    monkeypatch.setattr(auth_deps, 'AUTH_REQUIRE_LOGIN', True)


def _user(user_id, role, account=1, **extra):
    return PortalUser(
        id=user_id,
        portal_account_id=None if role == 'platform_admin' else account,
        email=f'{role}{user_id}@example.com',
        password_hash=PASSWORD_HASH,
        full_name=f'{role} name',
        role=role,
        is_active=True,
        email_verified_at=datetime(2026, 1, 1),
        created_at=datetime(2026, 1, 1),
        **extra,
    )


@pytest_asyncio.fixture
async def seeded(async_session):
    async_session.add_all([
        Group(id=1, title='G'),
        PortalAccount(id=1, label='Tenant', created_at=datetime(2026, 1, 1)),
        PortalAccount(id=2, label='Other', created_at=datetime(2026, 1, 1)),
        Company(id=1, title='Alpha', group_id=1),
        Company(id=2, title='Foreign', group_id=1),
    ])
    await async_session.flush()
    async_session.add_all([
        PortalBranch(portal_account_id=1, company_id=1),
        PortalBranch(portal_account_id=2, company_id=2),
        _user(1, 'owner'),
        _user(2, 'branch_admin'),
        _user(3, 'manager'),
        _user(4, 'admin'),
        _user(5, 'barber'),
        _user(6, 'platform_admin'),
        _user(7, 'owner', is_demo=True),
        _user(8, 'owner', account=2),
        _user(9, 'manager', account=2),
        *[PortalUserBranch(user_id=user, company_id=1) for user in (2, 3, 4, 5, 7)],
        *[PortalUserBranch(user_id=user, company_id=2) for user in (8, 9)],
        *[new_session_row(user_id, session_id=user_id) for user_id in USER_IDS.values()],
        Staff(id=104, name='Admin', position='Администратор', company_id=1, portal_user_id=4),
        Staff(id=105, name='Barber', position='Барбер', company_id=1, portal_user_id=5),
    ])
    await async_session.commit()
    return async_session


@pytest_asyncio.fixture
async def client(seeded, client):
    return client


def _auth(who, **extra):
    user_id = USER_IDS[who]
    role = 'owner' if who in ('demo', 'other_owner') else 'manager' if who == 'other_manager' else who
    token = create_access_token(user_id, role, 0, user_id)
    return {'Authorization': f'Bearer {token}', **extra}


async def _put(client, role, codes=(), capabilities=None, who='owner'):
    body = {'role': role, 'visible_codes': list(codes)}
    if capabilities is not None:
        body['capabilities'] = capabilities
    return await client.put(VISIBILITY, json=body, headers=_auth(who))


async def _permissions(client, who):
    response = await client.get('/auth/me', headers=_auth(who))
    assert response.status_code == 200
    return response.json()['data']['permissions']


@pytest.mark.asyncio
async def test_me_lists_the_effective_capabilities_sorted(client):
    await _put(client, 'manager', ['revenue'], {'reports.team': False, 'plan.settings': True})

    permissions = await _permissions(client, 'manager')

    assert permissions == sorted(DEFAULTS['manager'] - {'reports.team'} | {'plan.settings'})
    assert await _permissions(client, 'owner') == sorted(ALL_CAPABILITY_CODES)


@pytest.mark.asyncio
async def test_me_lists_no_permissions_when_the_cached_context_belongs_to_someone_else(client):
    from api import app
    from auth_scope import AccessContext

    app.dependency_overrides[auth_deps.get_dashboard_access] = AccessContext.api_key

    assert await _permissions(client, 'manager') == []


@pytest.mark.asyncio
async def test_a_row_with_visible_codes_only_behaves_as_before_the_column_existed(client, seeded):
    seeded.add(PortalMetricVisibility(
        portal_account_id=1, role='manager', visible_codes=['revenue'], updated_at=datetime(2026, 1, 1)
    ))
    await seeded.commit()

    assert await _permissions(client, 'manager') == sorted(DEFAULTS['manager'])
    assert (await client.get('/dashboard/services', headers=_auth('manager'))).status_code == 403
    assert (await client.get('/dashboard/services', headers=_auth('branch_admin'))).status_code == 200


@pytest.mark.asyncio
async def test_the_services_routes_follow_services_manage(client):
    services = '/dashboard/services'
    save = {'row_changes': []}

    assert (await client.get(services, headers=_auth('manager'))).status_code == 403
    assert (await client.patch(services, json=save, headers=_auth('manager'))).status_code == 403
    assert (await client.get(services, headers=_auth('branch_admin'))).status_code == 200

    await _put(client, 'manager', capabilities={'services.manage': True})
    await _put(client, 'branch_admin', capabilities={'services.manage': False})

    assert (await client.get(services, headers=_auth('manager'))).status_code == 200
    assert (await client.patch(services, json=save, headers=_auth('manager'))).status_code == 200
    assert (await client.get(services, headers=_auth('branch_admin'))).status_code == 403
    assert (await client.patch(services, json=save, headers=_auth('branch_admin'))).status_code == 403
    assert (await client.get(services, headers=_auth('owner'))).status_code == 200


@pytest.mark.asyncio
async def test_kpi_groups_are_written_only_with_their_own_switch_and_read_with_services_manage(client):
    groups = '/dashboard/kpi-groups'
    create = {'title': 'Wax', 'counts_as_extra': False}

    assert (await client.get(groups, headers=_auth('branch_admin'))).status_code == 200
    assert (await client.post(groups, json=create, headers=_auth('branch_admin'))).status_code == 403
    assert (await client.patch(groups, json={'changes': []}, headers=_auth('branch_admin'))).status_code == 403
    assert (await client.get(groups, headers=_auth('manager'))).status_code == 403

    await _put(client, 'branch_admin', capabilities={'kpi_groups.manage': True})

    assert (await client.post(groups, json=create, headers=_auth('branch_admin'))).status_code == 200
    assert (await client.patch(groups, json={'changes': []}, headers=_auth('branch_admin'))).status_code == 200


@pytest.mark.asyncio
async def test_kpi_groups_switch_without_services_manage_opens_nothing(client):
    groups = '/dashboard/kpi-groups'
    await _put(client, 'branch_admin', capabilities={'kpi_groups.manage': True, 'services.manage': False})

    assert (await client.get(groups, headers=_auth('branch_admin'))).status_code == 403
    assert (await client.post(groups, json={'title': 'Wax', 'counts_as_extra': False},
                              headers=_auth('branch_admin'))).status_code == 403


@pytest.mark.asyncio
async def test_plan_settings_need_the_switch_and_revenue_together(client):
    url = '/dashboard/plan/settings'
    params = {'month': '2026-07'}
    body = {'month': '2026-07', 'branches': [], 'staff': []}

    assert (await client.get(url, params=params, headers=_auth('manager'))).status_code == 403
    assert (await client.get(url, params=params, headers=_auth('branch_admin'))).status_code == 200

    await _put(client, 'manager', [], {'plan.settings': True})
    assert (await client.get(url, params=params, headers=_auth('manager'))).status_code == 403
    assert (await client.post(url, json=body, headers=_auth('manager'))).status_code == 403

    await _put(client, 'manager', ['revenue'], {'plan.settings': True})
    assert (await client.get(url, params=params, headers=_auth('manager'))).status_code == 200
    # An empty plan is refused by the service (400), which is past the gate.
    assert (await client.post(url, json=body, headers=_auth('manager'))).status_code != 403

    await _put(client, 'branch_admin', ['revenue'], {'plan.settings': False})
    assert (await client.get(url, params=params, headers=_auth('branch_admin'))).status_code == 403
    assert (await client.post(url, json=body, headers=_auth('branch_admin'))).status_code == 403


@pytest.mark.asyncio
async def test_branch_payments_follow_their_switch_in_the_editor_the_catalog_and_me(client):
    editor = '/dashboard/payments/yandex_pay'
    await _put(client, 'manager', ['revenue'])

    async def state():
        headers = _auth('manager')
        me = (await client.get('/auth/me', headers=headers)).json()['data']
        catalog = {item['id'] for item in (await client.get('/dashboard/reports', headers=headers)).json()['data']}
        params = {'month': '2026-07', 'company_id': 1}
        editor_status = (await client.get(editor, params=params, headers=headers)).status_code
        return me['branch_payments_access'], 'payment_methods' in catalog, editor_status

    assert await state() == (True, True, 200)

    await _put(client, 'manager', ['revenue'], {'payments.branch_totals': False})

    assert await state() == (False, False, 403)


@pytest.mark.asyncio
async def test_manual_facts_follow_their_switch_in_the_editor_and_in_me(client):
    reviews = '/dashboard/plan/reviews_fact'
    params = {'day': '2026-07-01', 'company_id': 1}

    manager = (await client.get(reviews, params=params, headers=_auth('manager')))
    assert manager.status_code == 200
    assert (await client.get('/auth/me', headers=_auth('manager'))).json()['data']['manual_fact_scope'] == 'branch'

    await _put(client, 'manager', capabilities={'manual_facts.edit': False})
    await _put(client, 'barber', capabilities={'manual_facts.edit': False})

    refused = await client.get(reviews, params=params, headers=_auth('manager'))
    assert refused.status_code == 403
    assert refused.json()['detail'] == 'Manual facts are not available'
    assert (await client.get('/dashboard/plan/opz_fact', params=params, headers=_auth('manager'))).status_code == 403
    assert (await client.get('/auth/me', headers=_auth('manager'))).json()['data']['manual_fact_scope'] == 'none'
    assert (await client.get('/auth/me', headers=_auth('barber'))).json()['data']['manual_fact_scope'] == 'none'
    assert (await client.get(reviews, params=params, headers=_auth('owner'))).status_code == 200


@pytest.mark.asyncio
async def test_a_closed_report_group_leaves_the_catalog_and_the_data_route_but_others_stay(client):
    await _put(client, 'manager', capabilities={'reports.operations': False})

    catalog = (await client.get('/dashboard/reports', headers=_auth('manager'))).json()['data']
    groups = {item['group'] for item in catalog}
    closed = await client.get('/dashboard/reports/data', params={'report_id': BOOKINGS_REPORT, **PERIOD},
                              headers=_auth('manager'))
    owner = await client.get('/dashboard/reports/data', params={'report_id': BOOKINGS_REPORT, **PERIOD},
                             headers=_auth('owner'))

    assert 'operations' not in groups and groups
    assert closed.status_code == 403
    assert closed.json()['detail'] == REPORT_GROUP_DENIED_DETAIL
    assert owner.status_code == 200


@pytest.mark.asyncio
async def test_a_switch_of_one_tenant_does_not_touch_another(client):
    await _put(client, 'manager', capabilities={'reports.operations': False, 'manual_facts.edit': False})

    assert 'reports.operations' not in await _permissions(client, 'manager')
    assert await _permissions(client, 'other_manager') == sorted(MANAGER_AS_SHIPPED)


# --- the editor: GET / PUT /dashboard/metric-visibility -----------------------------------------------------------


@pytest.mark.asyncio
async def test_get_adds_the_matrix_and_keeps_the_money_keys(client):
    await _put(client, 'manager', ['revenue'], {'plan.settings': True, 'reports.team': False})

    data = (await client.get(VISIBILITY, headers=_auth('owner'))).json()['data']

    assert {'money_metrics', 'roles', 'defaults'} <= set(data)
    assert data['roles']['manager'] == ['revenue']
    assert {item['code'] for item in data['capabilities']} == ALL_CAPABILITY_CODES
    assert [item['code'] for item in data['capability_sections']] == ['reports', 'editors', 'clients']
    kpi = next(item for item in data['capabilities'] if item['code'] == 'kpi_groups.manage')
    assert (kpi['roles'], kpi['requires'], kpi['requires_money']) == (['branch_admin'], ['services.manage'], [])
    stored = data['role_capabilities']['manager']
    assert stored['plan.settings'] is True and stored['reports.team'] is False
    assert 'kpi_groups.manage' not in stored
    assert set(data['role_capabilities']) == {'branch_admin', 'manager', 'admin', 'barber'}


@pytest.mark.asyncio
async def test_get_shows_what_was_ticked_not_what_survives_the_dependencies(client):
    await _put(client, 'branch_admin', capabilities={'kpi_groups.manage': True, 'services.manage': False})

    data = (await client.get(VISIBILITY, headers=_auth('owner'))).json()['data']

    assert data['role_capabilities']['branch_admin']['kpi_groups.manage'] is True
    assert data['role_capabilities']['branch_admin']['services.manage'] is False


@pytest.mark.asyncio
async def test_the_client_lists_ticked_for_administrators_come_back_ticked_and_the_barbers_have_no_such_box(client):
    """What the panel does: read the table, send the role's whole map with one box ticked, read the table again."""
    async def table():
        return (await client.get(VISIBILITY, headers=_auth('owner'))).json()['data']

    before = await table()
    lists = next(item for item in before['capabilities'] if item['code'] == 'clients.lists')
    assert lists['roles'] == ['branch_admin', 'manager', 'admin']
    assert before['role_capabilities']['admin']['clients.lists'] is False
    assert 'clients.lists' not in before['role_capabilities']['barber']

    ticked = {**before['role_capabilities']['admin'], 'clients.lists': True}
    saved = await _put(client, 'admin', before['roles']['admin'], ticked)

    after = await table()
    assert saved.status_code == 200
    assert after['role_capabilities']['admin'] == ticked
    assert after['roles']['admin'] == before['roles']['admin']
    assert after['role_capabilities']['barber'] == before['role_capabilities']['barber']
    assert await _permissions(client, 'admin') == sorted(DEFAULTS['admin'] | {'clients.lists'})
    assert await _permissions(client, 'barber') == sorted(DEFAULTS['barber'])


async def _money_in_context(db, who):
    """Money codes in the access context the app-wide auth dependency builds for a real login of `who`."""
    request = Request({'type': 'http', 'method': 'GET', 'path': VISIBILITY, 'query_string': b'', 'headers': []})
    ctx = await auth_deps.require_auth(
        request, authorization=_auth(who)['Authorization'], x_api_key=None, x_portal_account_id=None, db=db
    )
    return ctx.money_metrics


def _every_role(codes):
    return {role: codes for role in ('branch_admin', 'manager', 'admin', 'barber')}


@pytest.mark.asyncio
@pytest.mark.parametrize('stored, shown', [
    (None, {'branch_admin': ALL_MONEY, 'manager': {'avg_check'}, 'admin': {'cosmo_sum'}, 'barber': set()}),
    ([], _every_role(set())),
    (['revenue', 'retired_code', 'cosmo_sum'], _every_role({'revenue', 'cosmo_sum'})),
], ids=['nothing_stored', 'every_code_unticked', 'a_code_retired_since_the_save'])
async def test_the_matrix_shows_the_money_a_role_really_gets(client, seeded, stored, shown):
    """The owner's matrix and the role's access read one rule: apart, the owner ticks one thing and staff get another.

    Nothing stored is the role default, an empty list is a choice and stays empty, a code retired since the save is
    dropped.
    """
    if stored is not None:
        seeded.add_all([
            PortalMetricVisibility(
                portal_account_id=1, role=role, visible_codes=stored, updated_at=datetime(2026, 1, 1)
            )
            for role in shown
        ])
        await seeded.commit()

    matrix = (await client.get(VISIBILITY, headers=_auth('owner'))).json()['data']['roles']

    for role, codes in shown.items():
        assert (set(matrix[role]), await _money_in_context(seeded, role)) == (codes, codes), role


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'role,capabilities',
    [
        ('manager', {'nonsense': True}),
        ('manager', {'kpi_groups.manage': True}),  # exists, but not for a manager
        ('barber', {'plan.settings': True}),
        ('barber', {'clients.lists': True}),  # names and phones: an administrator may get them, a barber never
        ('owner', {'reports.team': True}),
    ],
)
async def test_a_rejected_capability_body_writes_nothing(client, seeded, role, capabilities):
    response = await _put(client, role, capabilities=capabilities)

    assert response.status_code == 400
    assert (await seeded.execute(select(PortalMetricVisibility))).scalars().all() == []
    assert (await seeded.execute(select(PortalAuditEvent))).scalars().all() == []


@pytest.mark.asyncio
@pytest.mark.parametrize('value', ['yes', 1, None])
async def test_a_switch_that_is_not_a_bool_is_a_validation_error(client, seeded, value):
    response = await _put(client, 'manager', capabilities={'reports.team': value})

    assert response.status_code == 422
    assert (await seeded.execute(select(PortalMetricVisibility))).scalars().all() == []


@pytest.mark.asyncio
async def test_a_capability_body_longer_than_the_body_limit_is_a_validation_error(client, seeded):
    too_many = {f'reports.x{index}': True for index in range(MAX_BODY_ITEMS + 1)}

    response = await _put(client, 'manager', capabilities=too_many)

    assert response.status_code == 422
    assert (await seeded.execute(select(PortalMetricVisibility))).scalars().all() == []


@pytest.mark.asyncio
async def test_a_put_without_capabilities_leaves_the_switches_alone(client, seeded):
    await _put(client, 'manager', ['revenue'], {'reports.team': False})

    response = await _put(client, 'manager', ['avg_check'])

    assert response.status_code == 200
    row = (await seeded.execute(select(PortalMetricVisibility))).scalar_one()
    assert row.visible_codes == ['avg_check']
    assert row.capability_overrides == {'reports.team': False}
    assert response.json()['data']['capabilities'] == {'reports.team': False}


@pytest.mark.asyncio
async def test_a_first_put_without_capabilities_stores_sql_null_not_json_null(client, seeded):
    await _put(client, 'manager', ['revenue'])

    unset = await seeded.scalar(
        select(func.count()).where(PortalMetricVisibility.capability_overrides.is_(None))
    )
    assert unset == 1


@pytest.mark.asyncio
async def test_a_put_with_capabilities_replaces_the_stored_object_and_an_empty_one_clears_it(client, seeded):
    await _put(client, 'manager', [], {'reports.team': False})

    await _put(client, 'manager', [], {'reports.goods': False})
    row = (await seeded.execute(select(PortalMetricVisibility))).scalar_one()
    assert row.capability_overrides == {'reports.goods': False}

    cleared = await _put(client, 'manager', [], {})
    await seeded.refresh(row)
    assert cleared.json()['data']['capabilities'] == {}
    assert row.capability_overrides == {}
    assert await _permissions(client, 'manager') == sorted(MANAGER_AS_SHIPPED)


@pytest.mark.asyncio
async def test_the_audit_carries_the_capabilities_only_when_they_were_sent(client, seeded):
    await _put(client, 'manager', ['revenue'], {'reports.team': False})
    await _put(client, 'manager', ['revenue'])

    events = (await seeded.execute(
        select(PortalAuditEvent)
        .where(PortalAuditEvent.action == 'metric_visibility.updated')
        .order_by(PortalAuditEvent.id)
    )).scalars().all()

    assert [event.target_id for event in events] == ['manager', 'manager']
    assert events[0].metadata_json['capabilities'] == {'reports.team': False}
    assert 'capabilities' not in events[1].metadata_json


@pytest.mark.asyncio
@pytest.mark.parametrize('who', ['branch_admin', 'manager', 'admin', 'barber'])
async def test_the_matrix_is_never_editable_by_the_roles_it_configures(client, seeded, who):
    response = await _put(client, 'manager', capabilities={'reports.team': False}, who=who)

    assert response.status_code == 403
    assert (await seeded.execute(select(PortalMetricVisibility))).scalars().all() == []
