"""Auth rate limiters and the trusted client address they key on."""

import logging

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select

import api
import auth_rate_limit
import auth_sessions
from api import app
from auth_service import TOKEN_PURPOSE_RESET, create_email_token
from models import PortalEmailToken, PortalRefreshToken, PortalUser
from auth_helpers import _Api, _bearer, _request, _seed_demo_owner


@pytest.mark.asyncio
async def test_login_rate_limit_is_scoped_by_email_and_ip(auth_db, monkeypatch):
    monkeypatch.setattr('auth_rate_limit.AUTH_RATE_LIMIT_MAX_REQUESTS', 2)
    monkeypatch.setattr('auth_rate_limit.AUTH_RATE_LIMIT_IP_MAX_REQUESTS', 10)
    monkeypatch.setattr('auth_rate_limit.AUTH_RATE_LIMIT_WINDOW_SECONDS', 60.0)

    async def override_db():
        yield auth_db

    app.dependency_overrides[api.get_async_db] = override_db

    async def post_login(ip: str, email: str, path: str = '/auth/login'):
        transport = ASGITransport(app=app, client=(ip, 12345))
        async with AsyncClient(transport=transport, base_url='http://test') as client:
            return await client.post(path, json={'email': email, 'password': 'wrong'})

    first = await post_login('203.0.113.10', 'ADMIN@example.com')
    second = await post_login('203.0.113.10', ' admin@example.com ', '/dashboard/auth/login')
    limited = await post_login('203.0.113.10', 'admin@example.com')
    different_email = await post_login('203.0.113.10', 'other@example.com')
    different_ip = await post_login('203.0.113.11', 'admin@example.com')

    assert first.status_code == 401
    assert second.status_code == 401
    assert limited.status_code == 429
    assert limited.headers['retry-after']
    assert different_email.status_code == 401
    assert different_ip.status_code == 401


@pytest.mark.asyncio
async def test_login_rate_limit_ignores_spoofed_forwarded_for_by_default(auth_db, monkeypatch):
    monkeypatch.setattr('auth_rate_limit.AUTH_RATE_LIMIT_MAX_REQUESTS', 2)
    monkeypatch.setattr('auth_rate_limit.AUTH_RATE_LIMIT_IP_MAX_REQUESTS', 10)
    monkeypatch.setattr('auth_rate_limit.AUTH_RATE_LIMIT_WINDOW_SECONDS', 60.0)

    async def override_db():
        yield auth_db

    app.dependency_overrides[api.get_async_db] = override_db
    transport = ASGITransport(app=app, client=('198.51.100.10', 12345))
    async with AsyncClient(transport=transport, base_url='http://test') as client:
        first = await client.post(
            '/auth/login',
            json={'email': 'admin@example.com', 'password': 'wrong'},
            headers={'X-Forwarded-For': '203.0.113.10'},
        )
        second = await client.post(
            '/auth/login',
            json={'email': 'admin@example.com', 'password': 'wrong'},
            headers={'X-Forwarded-For': '203.0.113.11'},
        )
        limited = await client.post(
            '/auth/login',
            json={'email': 'admin@example.com', 'password': 'wrong'},
            headers={'X-Forwarded-For': '203.0.113.12'},
        )

    assert first.status_code == 401
    assert second.status_code == 401
    assert limited.status_code == 429


@pytest.mark.asyncio
async def test_login_rate_limit_has_route_ip_aggregate_bucket(auth_db, monkeypatch):
    monkeypatch.setattr('auth_rate_limit.AUTH_RATE_LIMIT_MAX_REQUESTS', 100)
    monkeypatch.setattr('auth_rate_limit.AUTH_RATE_LIMIT_IP_MAX_REQUESTS', 2)
    monkeypatch.setattr('auth_rate_limit.AUTH_RATE_LIMIT_WINDOW_SECONDS', 60.0)

    async def override_db():
        yield auth_db

    app.dependency_overrides[api.get_async_db] = override_db
    transport = ASGITransport(app=app, client=('203.0.113.30', 12345))
    async with AsyncClient(transport=transport, base_url='http://test') as client:
        first = await client.post('/auth/login', json={'email': 'one@example.com', 'password': 'wrong'})
        second = await client.post('/auth/login', json={'email': 'two@example.com', 'password': 'wrong'})
        limited = await client.post('/auth/login', json={'email': 'three@example.com', 'password': 'wrong'})

    other_transport = ASGITransport(app=app, client=('203.0.113.31', 12345))
    async with AsyncClient(transport=other_transport, base_url='http://test') as client:
        other_ip = await client.post('/auth/login', json={'email': 'three@example.com', 'password': 'wrong'})

    assert first.status_code == 401
    assert second.status_code == 401
    assert limited.status_code == 429
    assert other_ip.status_code == 401


@pytest.mark.asyncio
async def test_forgot_password_rate_limit_preserves_email_cooldown_flow(auth_db, monkeypatch, client):
    monkeypatch.setattr('auth_rate_limit.AUTH_RATE_LIMIT_MAX_REQUESTS', 5)
    monkeypatch.setattr('auth_rate_limit.AUTH_RATE_LIMIT_IP_MAX_REQUESTS', 10)
    monkeypatch.setattr('auth_rate_limit.AUTH_RATE_LIMIT_WINDOW_SECONDS', 60.0)

    first = await client.post('/auth/forgot-password', json={'email': 'admin@example.com'})
    second = await client.post('/auth/forgot-password', json={'email': 'admin@example.com'})

    assert first.status_code == 200
    assert second.status_code == 200
    reset_tokens = await auth_db.scalar(
        select(func.count())
        .select_from(PortalEmailToken)
        .where(PortalEmailToken.user_id == 1, PortalEmailToken.purpose == TOKEN_PURPOSE_RESET)
    )
    assert reset_tokens == 1


@pytest.mark.asyncio
async def test_reset_password_rate_limit_does_not_consume_valid_token(auth_db, monkeypatch):
    monkeypatch.setattr('auth_rate_limit.AUTH_RATE_LIMIT_MAX_REQUESTS', 1)
    monkeypatch.setattr('auth_rate_limit.AUTH_RATE_LIMIT_IP_MAX_REQUESTS', 1)
    monkeypatch.setattr('auth_rate_limit.AUTH_RATE_LIMIT_WINDOW_SECONDS', 60.0)
    raw_token = await create_email_token(auth_db, 1, TOKEN_PURPOSE_RESET)

    async def override_db():
        yield auth_db

    app.dependency_overrides[api.get_async_db] = override_db
    transport = ASGITransport(app=app, client=('203.0.113.20', 12345))
    async with AsyncClient(transport=transport, base_url='http://test') as client:
        invalid = await client.post(
            '/auth/reset-password',
            json={'token': 'invalid-reset-token', 'password': 'Changed12345!'},
        )
        limited = await client.post(
            '/auth/reset-password',
            json={'token': raw_token, 'password': 'Changed12345!'},
        )

    other_transport = ASGITransport(app=app, client=('203.0.113.21', 12345))
    async with AsyncClient(transport=other_transport, base_url='http://test') as client:
        usable = await client.post(
            '/auth/reset-password',
            json={'token': raw_token, 'password': 'Changed12345!'},
        )

    assert invalid.status_code == 400
    assert limited.status_code == 429
    assert usable.status_code == 200


@pytest.mark.asyncio
async def test_demo_login_rate_limited_after_window_cap(auth_db, monkeypatch, client):
    await _seed_demo_owner(auth_db)
    auth_rate_limit._demo_login_hits.clear()
    monkeypatch.setattr(auth_rate_limit, '_DEMO_LOGIN_MAX_PER_WINDOW', 3)

    codes = [(await client.post('/auth/demo-login')).status_code for _ in range(4)]

    assert codes == [200, 200, 200, 429]


# ---------- AUTH-6/21: logging of failures ----------

@pytest.mark.asyncio
async def test_failed_login_and_rate_limit_are_logged_without_the_email(auth_db, monkeypatch, caplog):
    monkeypatch.setattr('auth_rate_limit.AUTH_RATE_LIMIT_MAX_REQUESTS', 1)
    monkeypatch.setattr('auth_rate_limit.AUTH_RATE_LIMIT_IP_MAX_REQUESTS', 50)
    monkeypatch.setattr('auth_rate_limit.AUTH_RATE_LIMIT_WINDOW_SECONDS', 60.0)
    auth_rate_limit._auth_rate_limit_hits.clear()
    # The `yclients` logger does not propagate to root (see api.py), so attach the capture handler directly.
    auth_logger = logging.getLogger('yclients.auth')
    auth_logger.addHandler(caplog.handler)
    try:
        with caplog.at_level('WARNING', logger='yclients.auth'):
            async with _Api(auth_db) as client:
                first = await client.post('/auth/login', json={'email': 'admin@example.com', 'password': 'Wrong12345!'})
                logged_after_first = len(caplog.records)
                second = await client.post(
                    '/auth/login', json={'email': 'admin@example.com', 'password': 'Wrong12345!'}
                )
    finally:
        auth_logger.removeHandler(caplog.handler)
        auth_rate_limit._auth_rate_limit_hits.clear()

    assert (first.status_code, second.status_code) == (401, 429)
    assert logged_after_first == 1
    records = [record for record in caplog.records if record.name == 'yclients.auth']
    # One warning for the failed login, one more for the rate limit hit.
    assert [record.levelno for record in records] == [logging.WARNING, logging.WARNING]
    assert 'admin@example.com' not in caplog.text and 'Wrong12345!' not in caplog.text


@pytest.mark.asyncio
async def test_change_password_is_rate_limited(auth_db, monkeypatch):
    monkeypatch.setattr('auth_rate_limit.AUTH_RATE_LIMIT_MAX_REQUESTS', 2)
    monkeypatch.setattr('auth_rate_limit.AUTH_RATE_LIMIT_IP_MAX_REQUESTS', 10)
    monkeypatch.setattr('auth_rate_limit.AUTH_RATE_LIMIT_WINDOW_SECONDS', 60.0)
    auth_rate_limit._auth_rate_limit_hits.clear()
    headers = await _bearer(auth_db, 1, 'owner')

    async def override_db():
        yield auth_db

    app.dependency_overrides[api.get_async_db] = override_db

    async def attempt(ip: str):
        transport = ASGITransport(app=app, client=(ip, 12345))
        async with AsyncClient(transport=transport, base_url='http://test') as client:
            return await client.post(
                '/auth/change-password',
                headers=headers,
                json={'current_password': 'not-the-password', 'new_password': 'Changed12345!'},
            )

    first = await attempt('203.0.113.20')
    second = await attempt('203.0.113.20')
    limited = await attempt('203.0.113.20')
    other_ip = await attempt('203.0.113.21')
    auth_rate_limit._auth_rate_limit_hits.clear()

    assert first.status_code == 400
    assert second.status_code == 400
    assert limited.status_code == 429
    assert limited.headers['retry-after']
    assert other_ip.status_code == 400


# Trusted client IP and rate-limit bookkeeping

PROXY_SECRET = 'p' * 40


def test_client_ip_ignores_forwarded_for_without_the_proxy_secret(monkeypatch):
    monkeypatch.setattr(auth_sessions, 'PROXY_SHARED_SECRET', '')
    assert auth_sessions.client_ip(_request({'x-forwarded-for': '203.0.113.9'})) == '198.51.100.10'
    # A secret presented while none is configured must not unlock the header either.
    assert auth_sessions.client_ip(
        _request({'x-forwarded-for': '203.0.113.9', 'x-proxy-secret': PROXY_SECRET})
    ) == '198.51.100.10'

    monkeypatch.setattr(auth_sessions, 'PROXY_SHARED_SECRET', PROXY_SECRET)
    assert auth_sessions.client_ip(_request({'x-forwarded-for': '203.0.113.9'})) == '198.51.100.10'


def test_client_ip_honours_forwarded_for_with_the_proxy_secret(monkeypatch):
    monkeypatch.setattr(auth_sessions, 'PROXY_SHARED_SECRET', PROXY_SECRET)
    request = _request({'x-forwarded-for': '203.0.113.9, 10.0.0.1', 'x-proxy-secret': PROXY_SECRET})
    assert auth_sessions.client_ip(request) == '203.0.113.9'
    # Secret right but nothing forwarded: fall back to the peer.
    assert auth_sessions.client_ip(_request({'x-proxy-secret': PROXY_SECRET})) == '198.51.100.10'


def test_client_ip_ignores_forwarded_for_with_a_wrong_or_non_ascii_secret(monkeypatch):
    monkeypatch.setattr(auth_sessions, 'PROXY_SHARED_SECRET', PROXY_SECRET)
    for wrong in ('q' * 40, PROXY_SECRET[:-1], 'é' * 40):
        request = _request({'x-forwarded-for': '203.0.113.9', 'x-proxy-secret': wrong})
        assert auth_sessions.client_ip(request) == '198.51.100.10'


@pytest.mark.asyncio
async def test_session_ip_hash_follows_the_trusted_client_ip(auth_db, monkeypatch):
    monkeypatch.setattr(auth_sessions, 'PROXY_SHARED_SECRET', PROXY_SECRET)
    user = await auth_db.get(PortalUser, 1)
    forged = _request({'x-forwarded-for': '203.0.113.9', 'x-proxy-secret': 'wrong'})
    trusted = _request({'x-forwarded-for': '203.0.113.9', 'x-proxy-secret': PROXY_SECRET})
    for request in (_request(), forged, trusted):
        await auth_sessions.issue_session(auth_db, user, request, access_token_fn=lambda *_: 'a')
    peer, spoofed, via_proxy = (await auth_db.scalars(
        select(PortalRefreshToken.ip_hash).order_by(PortalRefreshToken.id)
    )).all()
    assert spoofed == peer
    assert via_proxy != peer


@pytest.mark.asyncio
async def test_login_rate_limit_buckets_visitors_behind_the_trusted_proxy_separately(auth_db, monkeypatch):
    monkeypatch.setattr(auth_sessions, 'PROXY_SHARED_SECRET', PROXY_SECRET)
    monkeypatch.setattr('auth_rate_limit.AUTH_RATE_LIMIT_MAX_REQUESTS', 100)
    monkeypatch.setattr('auth_rate_limit.AUTH_RATE_LIMIT_IP_MAX_REQUESTS', 2)
    monkeypatch.setattr('auth_rate_limit.AUTH_RATE_LIMIT_WINDOW_SECONDS', 60.0)

    async def override_db():
        yield auth_db

    app.dependency_overrides[api.get_async_db] = override_db
    transport = ASGITransport(app=app, client=('198.51.100.10', 12345))

    async def login(visitor: str, secret: str = PROXY_SECRET):
        return await client.post(
            '/auth/login',
            json={'email': 'nobody@example.com', 'password': 'wrong'},
            headers={'X-Forwarded-For': visitor, 'X-Proxy-Secret': secret},
        )

    async with AsyncClient(transport=transport, base_url='http://test') as client:
        noisy = [(await login('203.0.113.1')).status_code for _ in range(3)]
        other_visitor = await login('203.0.113.2')
        # A wrong secret falls back to the socket peer, whatever X-Forwarded-For claims.
        forged = [(await login(f'203.0.113.{n}', 'wrong')).status_code for n in range(10, 13)]

    assert noisy == [401, 401, 429]
    assert other_visitor.status_code == 401
    assert forged == [401, 401, 429]


def test_rate_limit_sweep_drops_idle_keys_of_both_limiters_periodically(monkeypatch):
    auth_rate_limit._auth_rate_limit_hits.clear()
    auth_rate_limit._demo_login_hits.clear()
    monkeypatch.setattr('auth_rate_limit.AUTH_RATE_LIMIT_WINDOW_SECONDS', 60.0)
    monkeypatch.setattr(auth_rate_limit, '_last_rate_limit_sweep', 0.0)
    auth_rate_limit._auth_rate_limit_hits[('ip', 'login', 'old', '')] = [100.0]
    auth_rate_limit._auth_rate_limit_hits[('ip', 'login', 'fresh', '')] = [990.0]
    auth_rate_limit._demo_login_hits['old'] = [100.0]
    auth_rate_limit._demo_login_hits['fresh'] = [995.0]

    auth_rate_limit._sweep_idle_rate_limit_keys(1000.0)

    assert list(auth_rate_limit._auth_rate_limit_hits) == [('ip', 'login', 'fresh', '')]
    assert list(auth_rate_limit._demo_login_hits) == ['fresh']
    # A second call inside the interval does no work (a key added now survives untouched).
    auth_rate_limit._demo_login_hits['stale-again'] = [1.0]
    auth_rate_limit._sweep_idle_rate_limit_keys(1001.0)
    assert 'stale-again' in auth_rate_limit._demo_login_hits
