"""Who may enter each route is written down here, and the code is held to it.

`require_roles(...)` and its siblings are plain dependencies: nothing but a test notices when a route gets a wider
role set, loses its check, or arrives with none. So every route of the app is walked, the access its dependency chain
enforces is read off `route.dependant`, and the result is compared with `ACCESS_CONTRACT`, the owner's expectation.
It fails when a route is not in the table (name its access on purpose), when a route's access differs from the one
named, and when a named route is gone.

Roles are written out as literals, not taken from `auth_hierarchy`: a table built from `USER_ADMIN_ROLES` would follow
that constant when it is widened, which is the very change this test is here to stop.

What is read is the dependency chain and nothing else:
- a role narrowing inside a route body (`_require_capability`, `_require_visibility_admin`, `_require_owner` and the
  like) is not seen: `dashboard` and the onboarding routes read `any ...` here and are narrowed further in the code;
- the wiring is pinned, not what a gate does once it runs: that `require_roles` refuses a role outside its set is for
  the behavioural tests (`test_auth_admin_users.py` and the like), and which roles `require_sync_roles` lets through
  (it takes no arguments, so there is nothing to read) is `test_sync_routes_access.py`;
- the demo account's read-only rule is `test_demo_write_contract.py`, the report gates `test_report_access_contract.py`;
- the access context (branch scope, money visibility) is not a gate at all.
"""
import inspect
from collections import Counter
from typing import NamedTuple

import pytest
from fastapi import APIRouter, Depends, FastAPI
from fastapi.routing import APIRoute

from api import app, require_sync_token
from auth_deps import get_current_user, get_dashboard_access, require_auth, require_roles, require_sync_roles
from open_paths import OPEN_PATHS

# What a request has to be, beyond the app-wide `require_auth` that stands on every route.
OPEN = 'open'  # no authentication: the path is in OPEN_PATHS
ANY_USER = 'any signed-in user'  # `get_current_user`: a session of a portal user of any role; an API key is refused
DASHBOARD = 'any dashboard principal (the body may narrow it)'  # `get_dashboard_access`: any role or the API key
ANY_PRINCIPAL = 'any authenticated principal'  # nothing per route: whatever passes `require_auth`
SYNC_TOKEN = ' + sync token'  # `require_sync_token`
SYNC_USERS = ' (a user: credential admin only)'  # `require_sync_roles`; the API key passes as it is
SYNC = ANY_PRINCIPAL + SYNC_USERS + SYNC_TOKEN


def roles(*names: str) -> str:
    return 'roles: ' + ', '.join(sorted(names))


ADMINS = roles('platform_admin', 'owner', 'branch_admin')  # who runs users and accounts; `manager` and below are out
CREDENTIAL_ADMINS = roles('platform_admin', 'owner')  # YClients credentials are tenant secrets: no `branch_admin`
PLATFORM_ADMIN = roles('platform_admin')

# access -> the routes that have it, 'METHOD path'. The portal routers served under two prefixes are named once, by the
# bare prefix (`/auth`, `/onboarding`); the copy under `/dashboard` is held to the same entry, checked copy by copy.
ACCESS_CONTRACT: list[tuple[str, tuple[str, ...]]] = [
    (OPEN, (
        'GET /health',
        'HEAD /health',
        'GET /health/ready',
        'POST /auth/register',
        'POST /auth/login',
        'POST /auth/demo-login',
        'POST /auth/refresh',
        'POST /auth/logout',
        'POST /auth/verify-email',
        'POST /auth/forgot-password',
        'POST /auth/reset-password',
        'POST /auth/connect-request',
    )),
    (ANY_USER, (
        'GET /auth/me',
        'GET /auth/sessions',
        'DELETE /auth/sessions/{session_id}',
        'POST /auth/logout-all',
        'POST /auth/change-password',
        # Onboarding is for the owner only, which its routes check in the body (`_require_owner`).
        'GET /onboarding/state',
        'POST /onboarding/credentials',
        'POST /onboarding/branches',
    )),
    (PLATFORM_ADMIN, ('GET /auth/portal-accounts',)),
    (ADMINS, (
        'GET /auth/admin/meta',
        'GET /auth/admin/initial-passwords',
        'GET /auth/admin/users',
        'POST /auth/admin/users',
        'PATCH /auth/admin/users/{user_id}',
        'DELETE /auth/admin/users/{user_id}',
        'GET /auth/admin/users/{user_id}/staff-links',
        'POST /auth/admin/users/{user_id}/staff-links',
        'DELETE /auth/admin/users/{user_id}/staff-links/{staff_id}',
        'POST /auth/admin/provision-accounts',
        'POST /auth/admin/staff/{staff_id}/create-account',
        'POST /auth/admin/distribute-credentials',
    )),
    (CREDENTIAL_ADMINS, (
        'GET /auth/admin/yclients-credentials',
        'POST /auth/admin/yclients-credentials',
        'POST /auth/admin/yclients-credentials/test',
        'PATCH /auth/admin/yclients-credentials/{credential_id}',
        'DELETE /auth/admin/yclients-credentials/{credential_id}',
        'POST /auth/admin/yclients-credentials/{credential_id}/test',
    )),
    (SYNC, (
        'GET /sync/status',
        'POST /sync/trigger',
    )),
    # Every dashboard route takes any principal; the access context scopes its data, and some narrow further in the
    # body: the settings ones to `_require_capability` (a `role_capabilities` code; owner, platform admin and the
    # API key hold all) or to `_require_visibility_admin` (platform admin, owner or the API key), the editors to
    # the rows the caller owns, the
    # reports to the ones their role may open. None of that is visible to a dependency walk.
    (DASHBOARD, (
        'GET /dashboard/branches',
        'GET /dashboard/staff',
        'GET /dashboard/bundle',
        'GET /dashboard/widget/plan_fact',
        'GET /dashboard/widget/sync_status',
        'GET /dashboard/reports',
        'GET /dashboard/reports/data',
        'GET /dashboard/services',
        'PATCH /dashboard/services',
        'GET /dashboard/kpi-groups',
        'POST /dashboard/kpi-groups',
        'PATCH /dashboard/kpi-groups',
        'GET /dashboard/clients/statuses',
        'GET /dashboard/clients/list',
        'POST /dashboard/clients/calls',
        'DELETE /dashboard/clients/calls/{mark_id}',
        'PUT /dashboard/clients/holdout',
        'GET /dashboard/metric-visibility',
        'PUT /dashboard/metric-visibility',
        'GET /dashboard/branch-order',
        'PUT /dashboard/branch-order',
        'GET /dashboard/plan/settings',
        'POST /dashboard/plan/settings',
        'GET /dashboard/plan/reviews_fact',
        'POST /dashboard/plan/reviews_fact',
        'GET /dashboard/plan/opz_fact',
        'POST /dashboard/plan/opz_fact',
        'GET /dashboard/payments/yandex_pay',
        'POST /dashboard/payments/yandex_pay',
        'GET /dashboard/payments/yandex_pay_daily',
        'POST /dashboard/payments/yandex_pay_daily',
    )),
]

MIRRORED_PREFIXES = ('/dashboard/auth/', '/dashboard/onboarding/')
# FastAPI's own documentation routes: plain Starlette routes with no dependencies to read, absent in production.
DOCUMENTATION_PATHS = {'/openapi.json', '/docs', '/docs/oauth2-redirect', '/redoc'}

# Floors, under what the app has today (101 route methods, 3 role sets): a restructured dependency chain must not turn
# the contract into a check of nothing, and merging two role sets on purpose must not trip them.
MIN_ROUTE_METHODS = 90
MIN_ROLE_SETS = 2

# Every closure `require_roles` returns shares one code object; `None` if it stops returning a plain function.
_REQUIRE_ROLES_CODE = getattr(require_roles(), '__code__', None)


class Drift(NamedTuple):
    unlisted: list[str]  # routes the contract does not name
    changed: list[str]  # routes whose access is not the one named
    gone: list[str]  # routes named that the app no longer has


def _dependency_calls(dependant) -> list:
    calls = [dependant.call]
    for sub in dependant.dependencies:
        calls += _dependency_calls(sub)
    return calls


def _is_require_roles(call) -> bool:
    return _REQUIRE_ROLES_CODE is not None and getattr(call, '__code__', None) is _REQUIRE_ROLES_CODE


def _roles_of(call) -> frozenset[str]:
    named = inspect.getclosurevars(call).nonlocals.get('roles')
    assert isinstance(named, tuple) and all(isinstance(role, str) for role in named), (
        f'cannot read the roles out of {call!r}: teach _roles_of the new shape of require_roles'
    )
    return frozenset(named)


def access_of(route: APIRoute) -> str:
    """The access a route's dependency chain enforces, in the vocabulary of `ACCESS_CONTRACT`."""
    calls = _dependency_calls(route.dependant)
    role_sets = [_roles_of(call) for call in calls if _is_require_roles(call)]
    if role_sets:
        # Every dependency has to pass, so stacked role checks leave the roles all of them allow.
        principal = roles(*frozenset.intersection(*role_sets))
    elif get_current_user in calls:
        principal = ANY_USER
    elif get_dashboard_access in calls:
        principal = DASHBOARD
    else:
        principal = ANY_PRINCIPAL
    if route.path in OPEN_PATHS:
        # `require_auth` waves the path through, so a check on it would be a login that can never succeed.
        principal = OPEN if principal == ANY_PRINCIPAL else f'open path, but {principal}'
    sync_users = SYNC_USERS if require_sync_roles in calls else ''
    return principal + sync_users + (SYNC_TOKEN if require_sync_token in calls else '')


def _contract_path(path: str) -> str:
    return path.removeprefix('/dashboard') if path.startswith(MIRRORED_PREFIXES) else path


def _flat(contract: list[tuple[str, tuple[str, ...]]]) -> dict[tuple[str, str], str]:
    return {
        (method, path): access
        for access, routes in contract
        for method, path in (line.split(' ', 1) for line in routes)
    }


def _route_accesses(application: FastAPI) -> list[tuple[str, str, str]]:
    return [
        (method, route.path, access_of(route))
        for route in application.routes
        if isinstance(route, APIRoute)
        for method in sorted(route.methods)
    ]


def _drift(actual: list[tuple[str, str, str]], contract: dict[tuple[str, str], str]) -> Drift:
    unlisted, changed, seen = [], [], set()
    for method, path, access in actual:
        key = (method, _contract_path(path))
        seen.add(key)
        if key not in contract:
            unlisted.append(f'{method} {path} ({access})')
        elif contract[key] != access:
            changed.append(f'{method} {path}: the code enforces [{access}], the contract names [{contract[key]}]')
    return Drift(unlisted, changed, [f'{method} {path}' for method, path in contract if (method, path) not in seen])


@pytest.fixture(scope='module')
def actual() -> list[tuple[str, str, str]]:
    return _route_accesses(app)


@pytest.fixture(scope='module')
def drift(actual) -> Drift:
    return _drift(actual, _flat(ACCESS_CONTRACT))


def test_a_new_route_is_named_in_the_access_contract(drift):
    assert not drift.unlisted, (
        f'routes with no entry in ACCESS_CONTRACT: {drift.unlisted}. Add each to the access that is meant, '
        'on purpose: this is where who may enter a route is named, not an afterthought of the handler.'
    )


def test_a_route_keeps_the_access_the_contract_names(drift):
    assert not drift.changed, (
        f'routes whose access is not the one in ACCESS_CONTRACT: {drift.changed}. A deliberate change is made in '
        'both places, a check that has gone missing is put back.'
    )


def test_the_contract_names_only_routes_the_app_has(drift):
    assert not drift.gone, f'ACCESS_CONTRACT names routes the app no longer serves: {drift.gone}'


def test_the_contract_names_each_route_once():
    lines = Counter(line for _, routes in ACCESS_CONTRACT for line in routes)

    assert not [line for line, times in lines.items() if times > 1]


def test_no_route_is_served_twice(actual):
    # The first of two handlers on one method and path answers; the other's access would never apply.
    twice = [key for key, times in Counter((method, path) for method, path, _ in actual).items() if times > 1]

    assert not twice, f'routes registered twice: {twice}'


def test_every_route_runs_the_app_wide_gate():
    # `ANY_PRINCIPAL` means "whatever passes `require_auth`": a route that escapes it would be open, not that.
    outside = [
        route.path
        for route in app.routes
        if isinstance(route, APIRoute) and require_auth not in _dependency_calls(route.dependant)
    ]

    assert not outside, f'routes without the app-wide require_auth: {outside}'


def test_no_route_hides_from_the_walk():
    # A `Mount` or an `add_route` endpoint has no dependant to read; only FastAPI's own documentation may be one.
    foreign = {route.path for route in app.routes if not isinstance(route, APIRoute)}

    assert foreign <= DOCUMENTATION_PATHS, foreign


def test_the_walk_sees_what_it_is_meant_to_guard(actual):
    accesses = {access for _, _, access in actual}
    role_sets = {access for access in accesses if access.startswith('roles: ')}

    assert _REQUIRE_ROLES_CODE is not None, 'require_roles no longer returns a plain function: teach the walk its shape'
    assert len(actual) >= MIN_ROUTE_METHODS
    assert len(role_sets) >= MIN_ROLE_SETS, sorted(accesses)
    assert {OPEN, ANY_USER, DASHBOARD, SYNC} <= accesses, sorted(accesses)
    # Both copies of a mirrored router are read, not only the bare one.
    assert {'/auth/admin/users', '/dashboard/auth/admin/users'} <= {path for _, path, _ in actual}


# --- the walk itself, on small apps of every shape a dependency takes -------------------------------------------


async def _bare(): ...


async def _owner_gate(user=Depends(require_roles('owner'))):
    return user


async def _whoever(user=Depends(get_current_user)):
    return user


async def _roles_as_a_parameter(user=Depends(require_roles('owner', 'branch_admin'))): ...


async def _roles_behind_another_dependency(user=Depends(_owner_gate)): ...


async def _roles_beside_another_check(user=Depends(require_roles('branch_admin', 'manager'))): ...


async def _a_signed_in_user(user=Depends(get_current_user)): ...


async def _a_user_behind_another_dependency(user=Depends(_whoever)): ...


async def _a_dashboard_context(ctx=Depends(get_dashboard_access)): ...


async def _a_user_and_a_dashboard_context(user=Depends(get_current_user), ctx=Depends(get_dashboard_access)): ...


def _single_route(endpoint, path, app_dependencies, include_dependencies, router_dependencies, route_dependencies):
    router = APIRouter(dependencies=router_dependencies)
    router.add_api_route(path, endpoint, methods=['GET'], dependencies=route_dependencies)
    application = FastAPI(dependencies=app_dependencies)
    application.include_router(router, dependencies=include_dependencies)
    [route] = [route for route in application.routes if isinstance(route, APIRoute)]
    return route


def _case(name, endpoint, expected, *, path='/probe', app=(), include=(), router=(), route=()):
    shape = (endpoint, path, list(app), list(include), list(router), list(route))
    return pytest.param(shape, expected, id=name)


@pytest.mark.parametrize(
    ('shape', 'expected'),
    [
        _case('roles as a parameter', _roles_as_a_parameter, roles('owner', 'branch_admin')),
        _case('roles in the decorator', _bare, roles('owner'), route=[Depends(require_roles('owner'))]),
        _case(
            'roles on the router', _bare, roles('manager', 'owner'), router=[Depends(require_roles('owner', 'manager'))]
        ),
        _case('roles on include_router', _bare, roles('owner'), include=[Depends(require_roles('owner'))]),
        _case('roles on the app', _bare, roles('platform_admin'), app=[Depends(require_roles('platform_admin'))]),
        _case('roles behind another dependency', _roles_behind_another_dependency, roles('owner')),
        _case(
            'stacked roles leave the ones all allow',
            _roles_beside_another_check,
            roles('branch_admin'),
            route=[Depends(require_roles('owner', 'branch_admin'))],
        ),
        _case('a signed-in user', _a_signed_in_user, ANY_USER),
        _case('a user behind another dependency', _a_user_behind_another_dependency, ANY_USER),
        _case('a dashboard context', _a_dashboard_context, DASHBOARD),
        _case('a user and a dashboard context', _a_user_and_a_dashboard_context, ANY_USER),
        _case('nothing per route', _bare, ANY_PRINCIPAL),
        _case('a sync token', _bare, ANY_PRINCIPAL + SYNC_TOKEN, route=[Depends(require_sync_token)]),
        _case('a sync role gate', _bare, ANY_PRINCIPAL + SYNC_USERS, route=[Depends(require_sync_roles)]),
        _case(
            'a sync token with its role gate',
            _bare,
            SYNC,
            route=[Depends(require_sync_token), Depends(require_sync_roles)],
        ),
        _case(
            'a sync token beside roles',
            _bare,
            roles('owner') + SYNC_TOKEN,
            route=[Depends(require_sync_token), Depends(require_roles('owner'))],
        ),
        _case('an open path', _bare, OPEN, path='/health'),
        _case('an open path with a check', _a_signed_in_user, f'open path, but {ANY_USER}', path='/health'),
    ],
)
def test_the_walk_reads_the_access_of_every_shape_a_dependency_takes(shape, expected):
    assert access_of(_single_route(*shape)) == expected


def test_the_walk_tells_a_route_the_contract_does_not_name_from_a_changed_and_a_missing_one():
    wide, narrow = roles('owner', 'branch_admin'), roles('owner')
    contract = {
        ('GET', '/admin/users'): wide,
        ('GET', '/admin/credentials'): narrow,
        ('GET', '/me'): ANY_USER,
        ('GET', '/removed'): OPEN,
    }
    actual = [
        ('GET', '/admin/users', wide),  # as named
        ('GET', '/admin/credentials', wide),  # widened
        ('GET', '/me', ANY_PRINCIPAL),  # its check is gone
        ('GET', '/brand-new', OPEN),  # nobody named it
    ]

    drifted = _drift(actual, contract)

    assert [line.split(':')[0] for line in drifted.changed] == ['GET /admin/credentials', 'GET /me']
    assert [line.split(' (')[0] for line in drifted.unlisted] == ['GET /brand-new']
    assert drifted.gone == ['GET /removed']


def test_both_copies_of_a_mirrored_router_are_held_to_the_one_entry():
    contract = {('POST', '/auth/admin/users'): roles('owner')}
    actual = [
        ('POST', '/auth/admin/users', roles('owner')),
        ('POST', '/dashboard/auth/admin/users', ANY_USER),
    ]

    drifted = _drift(actual, contract)

    assert [line.split(':')[0] for line in drifted.changed] == ['POST /dashboard/auth/admin/users']
    assert not drifted.unlisted and not drifted.gone
