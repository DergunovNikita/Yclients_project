"""The shared demo account is read-only because every mutating route says so.

`forbid_demo` cannot sit on a router (routers also serve demo reads), so a forgotten dependency on a new
write route would silently let the public demo account change the demo tenant's data.
"""
from fastapi.routing import APIRoute

from api import app
from auth_deps import forbid_demo
from open_paths import OPEN_PATHS

MUTATING_METHODS = {'POST', 'PUT', 'PATCH', 'DELETE'}

# (method, path) -> why the demo account may call it. Empty on purpose: add a line only with a reason.
DEMO_WRITE_EXCEPTIONS: dict[tuple[str, str], str] = {}


def _dependency_calls(dependant) -> set:
    calls = {dependant.call}
    for sub in dependant.dependencies:
        calls |= _dependency_calls(sub)
    return calls


def _mutating_routes() -> list[tuple[str, str, APIRoute]]:
    return [
        (method, route.path, route)
        for route in app.routes
        if isinstance(route, APIRoute)
        for method in sorted(route.methods & MUTATING_METHODS)
    ]


def test_every_mutating_route_forbids_the_demo_account():
    unguarded = [
        f'{method} {path}'
        for method, path, route in _mutating_routes()
        if path not in OPEN_PATHS
        and (method, path) not in DEMO_WRITE_EXCEPTIONS
        and forbid_demo not in _dependency_calls(route.dependant)
    ]

    assert not unguarded, f'mutating routes without forbid_demo: {unguarded}'


def test_the_demo_write_exceptions_are_real_routes():
    routes = {(method, path) for method, path, _ in _mutating_routes()}

    assert set(DEMO_WRITE_EXCEPTIONS) <= routes


def test_the_check_sees_the_routes_it_is_meant_to_guard():
    guarded = {
        (method, path)
        for method, path, route in _mutating_routes()
        if forbid_demo in _dependency_calls(route.dependant)
    }

    assert ('POST', '/dashboard/plan/settings') in guarded


def test_no_mutating_route_hides_outside_the_ones_the_check_walks():
    # A `Mount` or an `add_route` endpoint has no dependant to inspect; only FastAPI's own read-only docs may be one.
    foreign = {route.path for route in app.routes if not isinstance(route, APIRoute)}

    assert foreign <= {'/openapi.json', '/docs', '/docs/oauth2-redirect', '/redoc'}, foreign
